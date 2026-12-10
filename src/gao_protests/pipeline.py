"""Orchestration for incremental / parse / status / import-bulk."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf

from . import outcome as oc
from .config import BASE_URL, RECENT_PATH, Settings
from .db import Repo, utcnow
from .detail import parse_detail
from .http import Fetcher, ScrapeStop
from .listing import ListingItem, parse_recent
from .metadata import extract_agency, extract_citations, extract_protester, extract_solicitation
from .parse_html import parse_html_body
from .parse_pdf import PageMapper, parse_pdf, pdf_page_texts
from .politeness import no_network
from .structure import ParsedDecision, assign_sections, text_to_blocks
from .tokens import Tokenizer
from .chunker import Chunker
from .util import b_numbers_in, canonical_b_number, clean_text, decision_type_from_title, parse_long_date

log = logging.getLogger(__name__)
DONE = ("PDF_DOWNLOADED", "PARSED")


@dataclass
class RunReport:
    listed: int = 0
    new: list[str] = field(default_factory=list)
    skipped_known: int = 0
    pdfs: list[str] = field(default_factory=list)
    rechecked: list[str] = field(default_factory=list)
    reparse_flagged: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    gap_warning: str | None = None
    requests: int = 0


def _year(*dates: dt.date | None) -> int:
    return next((d.year for d in dates if d), dt.date.today().year)


def html_path(s: Settings, b: str, year: int, suffix: str = ".html") -> Path:
    return s.html_dir / str(year) / f"{b}{suffix}"


def pdf_path(s: Settings, b: str, year: int) -> Path:
    return s.pdf_dir / str(year) / f"{b}.pdf"


def _rel(s: Settings, p: Path) -> str:
    try:
        return str(p.resolve().relative_to(s.data_dir))
    except ValueError:
        return str(p.resolve())


def _abs(s: Settings, p: str | None) -> Path | None:
    if not p:
        return None
    path = Path(p)
    return path if path.is_absolute() else s.data_dir / path


# ---------------------------------------------------------------------------
# incremental
# ---------------------------------------------------------------------------
def _fetch_detail(s: Settings, repo: Repo, f: Fetcher, b: str, report: RunReport, recheck_pdf: bool = False) -> None:
    row = repo.get(b)
    assert row is not None
    resp = f.get(row["detail_url"])
    if resp.status_code != 200:
        status = repo.record_failure(b, f"detail page HTTP {resp.status_code}", s.max_attempts)
        if status == "FAILED":
            report.failed.append(b)
        return
    page = parse_detail(resp.text)
    year = _year(page.decision_date, row["public_release_date"])
    hp = html_path(s, b, year)
    hp.parent.mkdir(parents=True, exist_ok=True)
    hp.write_text(resp.text, encoding="utf-8")
    fields: dict[str, Any] = {
        "local_html_path": _rel(s, hp),
        "decision_date": page.decision_date or row["decision_date"],
        "highlights_summary": page.highlights or row["highlights_summary"],
        "pdf_url": page.pdf_url or row["pdf_url"],
        "file_numbers": page.file_numbers or row["file_numbers"],
        "error_message": None,
    }
    if not row["case_title"] and page.title:
        fields["case_title"] = page.title
    if (row["outcome"] in (None, "UNKNOWN")) and page.highlights:
        fields["outcome"], fields["outcome_raw"] = oc.resolve(highlights=page.highlights)
    repo.update(b, **fields)

    if not fields["pdf_url"]:
        log.info("%s: no PDF linked yet (stub) - will re-poll within %d days", b, s.recheck_days)
        if page.body_html:  # HTML body alone is parseable
            repo.update(b, ingest_status="PDF_DOWNLOADED" if row["ingest_status"] != "PARSED" else "PARSED")
        return
    has_pdf = row["local_pdf_path"] and _abs(s, row["local_pdf_path"]).exists()
    if has_pdf and not recheck_pdf:
        return
    dest = pdf_path(s, b, year)
    dl = f.download(fields["pdf_url"], dest,
                    etag=row["pdf_etag"] if has_pdf else None,
                    last_modified=row["pdf_last_modified"] if has_pdf else None)
    if dl.status == 304:
        return
    if dl.status != 200:
        status = repo.record_failure(b, f"PDF HTTP {dl.status}", s.max_attempts)
        if status == "FAILED":
            report.failed.append(b)
        return
    upd: dict[str, Any] = {
        "local_pdf_path": _rel(s, dest), "pdf_sha256": dl.sha256, "pdf_etag": dl.etag,
        "pdf_last_modified": dl.last_modified, "retry_count": 0,
    }
    if row["pdf_sha256"] and row["pdf_sha256"] != dl.sha256:
        upd.update(needs_reparse=True, ingest_status="PDF_DOWNLOADED")
        report.reparse_flagged.append(b)
        log.warning("%s: PDF changed (sha256 differs) - flagged for re-parse", b)
    elif row["ingest_status"] != "PARSED":
        upd["ingest_status"] = "PDF_DOWNLOADED"
    repo.update(b, **upd)
    report.pdfs.append(b)


def _register(repo: Repo, it: ListingItem) -> None:
    o, raw = oc.resolve(listing_status=it.status_text)
    repo.upsert(
        it.b_number,
        overwrite=False,
        file_numbers=it.file_numbers,
        case_title=it.title,
        decision_type=decision_type_from_title(it.title),
        public_release_date=it.release_date,
        outcome=o if o != "UNKNOWN" else None,
        outcome_raw=raw,
        detail_url=it.detail_url,
        source="gao.gov",
        ingest_status="DISCOVERED",
    )


def incremental(s: Settings, repo: Repo, f: Fetcher, limit: int | None = None, today: dt.date | None = None,
                recheck_pdfs: bool = False) -> RunReport:
    today = today or dt.date.today()
    report = RunReport()
    repo.update_checkpoint(last_run_mode="incremental", last_run_at=utcnow())
    try:
        f.load_robots()
        resp = f.get(BASE_URL + RECENT_PATH)
        if resp.status_code != 200:
            raise ScrapeStop(f"recent listing returned HTTP {resp.status_code}")
        items = parse_recent(resp.text, today)
        report.listed = len(items)
        cp = repo.checkpoint()
        hwm = cp["forward_high_water_date"]
        dated = [i.release_date for i in items if i.release_date]
        if hwm and len(items) >= 8 and dated and min(dated) > hwm:
            report.gap_warning = (
                f"Oldest listed release ({min(dated)}) is newer than the high-water mark ({hwm}); the recent page "
                "only shows 8 items, so releases in between may have been missed. Run incremental daily."
            )
            log.warning(report.gap_warning)

        todo: list[ListingItem] = []
        for it in sorted(items, key=lambda i: (i.release_date or today, i.b_number)):
            row = repo.get(it.b_number)
            if row is not None:
                report.skipped_known += 1
                if it.release_date and (row["ingest_status"] in DONE or row["local_html_path"]):
                    repo.advance_forward(it.release_date, it.b_number)
                continue
            todo.append(it)

        for it in (todo if limit is None else todo[:limit]):
            _register(repo, it)
            report.new.append(it.b_number)
            try:
                _fetch_detail(s, repo, f, it.b_number, report)
            except ScrapeStop:
                raise
            except Exception as e:  # parse/IO problems: record and move on
                log.exception("%s failed", it.b_number)
                if repo.record_failure(it.b_number, repr(e), s.max_attempts) == "FAILED":
                    report.failed.append(it.b_number)
            if it.release_date:
                repo.advance_forward(it.release_date, it.b_number)

        # 30-day redaction window: stubs without a PDF get their page re-fetched.
        handled = set(report.new)
        for row in repo.for_recheck(today, s.recheck_days, s.recheck_limit + len(handled)):
            if row["b_number"] in handled or len(report.rechecked) >= s.recheck_limit:
                continue
            report.rechecked.append(row["b_number"])
            try:
                _fetch_detail(s, repo, f, row["b_number"], report)
            except ScrapeStop:
                raise
            except Exception as e:
                if repo.record_failure(row["b_number"], repr(e), s.max_attempts) == "FAILED":
                    report.failed.append(row["b_number"])

        if recheck_pdfs:  # optional: conditional re-download of recent PDFs to catch replacements
            for row in _recent_downloaded(repo, today, s.recheck_days, s.recheck_limit):
                report.rechecked.append(row["b_number"])
                _fetch_detail(s, repo, f, row["b_number"], report, recheck_pdf=True)
    finally:
        report.requests = f.requests_made
    return report


def _recent_downloaded(repo: Repo, today: dt.date, days: int, limit: int) -> list[dict]:
    import sqlalchemy as sa

    from .db import gao_decisions as d

    cutoff = today - dt.timedelta(days=days)
    q = (sa.select(d).where(d.c.ingest_status.in_(DONE)).where(d.c.pdf_url.is_not(None))
         .where(d.c.source == "gao.gov").where(d.c.public_release_date >= cutoff)
         .order_by(d.c.public_release_date.desc()).limit(limit))
    with repo.engine.begin() as c:
        return [dict(r) for r in c.execute(q).mappings()]


# ---------------------------------------------------------------------------
# parse
# ---------------------------------------------------------------------------
def _parsed_from_sources(s: Settings, row: dict) -> tuple[ParsedDecision | None, list[str] | None]:
    parsed: ParsedDecision | None = None
    pages: list[str] | None = None
    hp = _abs(s, row["local_html_path"])
    if hp and hp.exists():
        raw = hp.read_text(encoding="utf-8", errors="replace")
        if hp.suffix == ".txt":
            parsed = assign_sections(text_to_blocks(raw))
        else:
            body = parse_detail(raw).body_html
            if body is None and ("Matter of" in raw or "DIGEST" in raw):
                body = raw  # a bare decision body (bulk import)
            if body:
                parsed = parse_html_body(body)
    pp = _abs(s, row["local_pdf_path"])
    if pp and pp.exists():
        if parsed is None or not parsed.paragraphs:
            parsed, pages = parse_pdf(pp)
        else:
            pages = pdf_page_texts(pp)
    return parsed, pages


def _jsonable(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v


def parse(s: Settings, repo: Repo, tokenizer: Tokenizer, limit: int | None = None) -> dict[str, list[str]]:
    done: list[str] = []
    failed: list[str] = []
    chunker = Chunker(tokenizer, s.chunk_max_tokens, s.chunk_overlap_tokens)
    with no_network():
        for row in repo.for_parse(limit):
            b = row["b_number"]
            try:
                parsed, pages = _parsed_from_sources(s, row)
                if parsed is None or not parsed.paragraphs:
                    raise ValueError("no parsable decision text in HTML or PDF")
                agency = extract_agency(parsed) or row["agency"]
                upd: dict[str, Any] = {
                    "agency": agency,
                    "protester": extract_protester(parsed, row["case_title"]) or row["protester"],
                    "solicitation_number": extract_solicitation(parsed) or row["solicitation_number"],
                    "far_cfr_citations": extract_citations(parsed.full_text()),
                    "decision_date": row["decision_date"] or parsed.decision_date,
                    "file_numbers": row["file_numbers"] or parsed.file_numbers or [b],
                }
                if not row["case_title"] and parsed.matter_of:
                    upd["case_title"] = parsed.matter_of
                    upd["decision_type"] = decision_type_from_title(parsed.matter_of)
                outcome, outcome_raw = row["outcome"], row["outcome_raw"]
                if outcome in (None, "UNKNOWN"):
                    outcome, outcome_raw = oc.resolve(None, row["highlights_summary"], parsed.closing, parsed.digest)
                    upd.update(outcome=outcome, outcome_raw=outcome_raw)

                chunks = chunker.chunk(parsed, b, outcome, agency)
                if pages:
                    mapper = PageMapper(pages)
                    cursor = 0
                    for ch in chunks:
                        if ch["page_start"] is None:
                            ps, pe, cursor = mapper.locate(ch["text"], cursor)
                            ch["page_start"], ch["page_end"] = ps, pe
                repo.replace_chunks(b, chunks)
                merged = {**row, **upd}
                _write_jsonl(s, merged, chunks)
                repo.update(b, ingest_status="PARSED", needs_reparse=False, parsed_at=utcnow(),
                            error_message=None, **upd)
                done.append(b)
            except Exception as e:
                log.exception("parse failed for %s", b)
                repo.record_failure(b, f"parse: {e!r}", s.max_attempts)
                failed.append(b)
    return {"parsed": done, "failed": failed}


JSONL_PARENT_FIELDS = (
    "case_title", "protester", "decision_type", "outcome", "decision_date", "public_release_date", "agency",
    "solicitation_number", "far_cfr_citations", "detail_url", "pdf_url",
)


def _write_jsonl(s: Settings, row: dict, chunks: list[dict]) -> Path:
    s.chunks_dir.mkdir(parents=True, exist_ok=True)
    out = s.chunks_dir / f"{row['b_number']}.jsonl"
    parent = {k: _jsonable(row.get(k)) for k in JSONL_PARENT_FIELDS}
    tmp = out.with_suffix(".jsonl.part")
    with tmp.open("w", encoding="utf-8") as fh:
        for ch in chunks:
            rec = {"b_number": row["b_number"], **{k: ch[k] for k in (
                "chunk_index", "section", "subsection_title", "page_start", "page_end", "text",
                "contextualized_text", "footnotes", "token_count")}, **parent}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    tmp.replace(out)
    return out


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def _du(p: Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def status(s: Settings, repo: Repo, today: dt.date | None = None) -> dict[str, Any]:
    from .politeness import Robots

    today = today or dt.date.today()
    cp = repo.checkpoint()
    delay = None
    if s.robots_cache.exists():
        delay = Robots(s.robots_cache.read_text()).crawl_delay
    base = max(s.min_delay_s, delay or 0)
    nxt = cp["last_request_at"] + dt.timedelta(seconds=base) if cp["last_request_at"] else None
    db_file = s.data_dir / "gao.db"
    return {
        "by_status": repo.counts_by("ingest_status"),
        "by_outcome": repo.counts_by("outcome"),
        "by_source": repo.counts_by("source"),
        "chunks": repo.chunk_count(),
        "forward_high_water_date": _jsonable(cp["forward_high_water_date"]),
        "forward_seen_on_hwm": cp["forward_seen_b_numbers"],
        "last_run": f"{cp['last_run_mode']} @ {_jsonable(cp['last_run_at'])} UTC" if cp["last_run_at"] else None,
        "last_request_at_utc": _jsonable(cp["last_request_at"]),
        "crawl_delay_s": delay,
        "next_request_allowed_utc": _jsonable(nxt),
        "awaiting_pdf_in_redaction_window": len(repo.for_recheck(today, s.recheck_days, 10_000)),
        "disk_bytes": {
            "html": _du(s.html_dir), "pdfs": _du(s.pdf_dir), "chunks": _du(s.chunks_dir), "db": _du(db_file),
            "total": _du(s.data_dir),
        },
    }


# ---------------------------------------------------------------------------
# import-bulk (offline)
# ---------------------------------------------------------------------------
@dataclass
class ImportReport:
    imported: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for block in iter(lambda: fh.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != dest.resolve():
        shutil.copyfile(src, dest)


def _store_import(s: Settings, repo: Repo, rep: ImportReport, b: str, label: str, overwrite: bool,
                  fields: dict[str, Any]) -> None:
    existing = repo.get(b)
    fields = {k: v for k, v in fields.items() if v not in (None, "", [])}
    if existing is None:
        repo.upsert(b, source=f"import:{label}", ingest_status="PDF_DOWNLOADED", **fields)
        rep.imported.append(b)
        return
    if overwrite:
        repo.upsert(b, overwrite=True, source=f"import:{label}", ingest_status="PDF_DOWNLOADED",
                    needs_reparse=True, **fields)
        rep.updated.append(b)
        return
    before = dict(existing)
    repo.upsert(b, overwrite=False, **fields)
    after = repo.get(b)
    gained_source = (not before["local_html_path"] and after["local_html_path"]) or (
        not before["local_pdf_path"] and after["local_pdf_path"])
    if gained_source and before["ingest_status"] in ("DISCOVERED", "FAILED"):
        repo.update(b, ingest_status="PDF_DOWNLOADED")
    (rep.updated if gained_source else rep.skipped).append(b)


def _import_html(s: Settings, repo: Repo, rep: ImportReport, src: Path, label: str, overwrite: bool,
                 extra: dict[str, Any] | None = None, b_hint: str | None = None) -> None:
    raw = src.read_text(encoding="utf-8", errors="replace")
    page = parse_detail(raw)
    body = page.body_html or raw
    parsed = parse_html_body(body)
    b = b_hint or next(iter(page.file_numbers or parsed.file_numbers or b_numbers_in(src.name)), None)
    if not b:
        log.warning("skip %s: no B-number found", src)
        rep.skipped.append(str(src))
        return
    ddate = page.decision_date or parsed.decision_date
    dest = html_path(s, b, _year(ddate))
    _copy(src, dest)
    fields = {
        "local_html_path": _rel(s, dest), "case_title": page.title or parsed.matter_of,
        "file_numbers": page.file_numbers or parsed.file_numbers or [b], "decision_date": ddate,
        "highlights_summary": page.highlights or None, "pdf_url": page.pdf_url,
    }
    if fields["case_title"]:
        fields["decision_type"] = decision_type_from_title(fields["case_title"])
    fields.update(extra or {})
    _store_import(s, repo, rep, b, label, overwrite, fields)


def _first_page_text(p: Path) -> str:
    with pymupdf.open(p) as doc:
        return doc[0].get_text() if len(doc) else ""


def _import_pdf(s: Settings, repo: Repo, rep: ImportReport, src: Path, label: str, overwrite: bool,
                extra: dict[str, Any] | None = None, b_hint: str | None = None) -> None:
    first = _first_page_text(src)
    b = b_hint or next(iter(b_numbers_in(src.name)), None)
    if not b:
        m = re.search(r"File\s*:\s*(.+)", first)
        b = canonical_b_number(m.group(1)) if m else None
    if not b:
        log.warning("skip %s: no B-number in filename or 'File:' line", src)
        rep.skipped.append(str(src))
        return
    dm = re.search(r"Date\s*:\s*(.+)", first)
    ddate = parse_long_date(dm.group(1)) if dm else None
    mm = re.search(r"Matter of\s*:\s*(.+)", first)
    dest = pdf_path(s, b, _year(ddate))
    _copy(src, dest)
    fields = {"local_pdf_path": _rel(s, dest), "pdf_sha256": _sha256(dest), "decision_date": ddate,
              "case_title": clean_text(mm.group(1)) if mm else None}
    fields.update(extra or {})
    _store_import(s, repo, rep, b, label, overwrite, fields)


def _import_jsonl(s: Settings, repo: Repo, rep: ImportReport, src: Path, label: str, overwrite: bool) -> None:
    for lineno, line in enumerate(src.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        rec = json.loads(line)
        b = canonical_b_number(str(rec.get("b_number", "")))
        if not b:
            log.warning("%s:%d skipped: missing/invalid b_number", src, lineno)
            rep.skipped.append(f"{src}:{lineno}")
            continue
        def d(key: str) -> dt.date | None:
            v = rec.get(key)
            if not v:
                return None
            try:
                return dt.date.fromisoformat(str(v)[:10])
            except ValueError:
                return parse_long_date(str(v))
        extra = {
            "case_title": rec.get("title") or rec.get("case_title"),
            "decision_date": d("decision_date"), "public_release_date": d("public_release_date"),
            "detail_url": rec.get("detail_url"), "pdf_url": rec.get("pdf_url"),
            "file_numbers": b_numbers_in(" ".join(rec.get("file_numbers") or [])) or None,
        }
        if rec.get("outcome"):
            o = str(rec["outcome"]).upper().replace(" ", "_")
            extra["outcome"] = o if o in oc.OUTCOMES else (oc.classify(rec["outcome"]) or "UNKNOWN")
            extra["outcome_raw"] = rec["outcome"]
        if extra["case_title"]:
            extra["decision_type"] = decision_type_from_title(extra["case_title"])
        year = _year(extra["decision_date"], extra["public_release_date"])
        if rec.get("pdf_path"):
            pp = Path(rec["pdf_path"])
            pp = pp if pp.is_absolute() else src.parent / pp
            dest = pdf_path(s, b, year)
            _copy(pp, dest)
            extra.update(local_pdf_path=_rel(s, dest), pdf_sha256=_sha256(dest))
        if rec.get("html"):
            dest = html_path(s, b, year)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(rec["html"], encoding="utf-8")
            extra["local_html_path"] = _rel(s, dest)
        elif rec.get("text"):
            dest = html_path(s, b, year, ".txt")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(rec["text"], encoding="utf-8")
            extra["local_html_path"] = _rel(s, dest)
        if not extra.get("local_html_path") and not extra.get("local_pdf_path"):
            log.warning("%s:%d (%s) has no html/text/pdf_path; stored metadata only", src, lineno, b)
        _store_import(s, repo, rep, b, label, overwrite, extra)


def import_bulk(s: Settings, repo: Repo, path: Path, fmt: str = "auto", label: str = "bulk",
                overwrite: bool = False) -> ImportReport:
    rep = ImportReport()
    files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
    with no_network():
        for p in files:
            kind = fmt if fmt != "auto" else {".html": "html", ".htm": "html", ".pdf": "pdf",
                                              ".jsonl": "jsonl", ".ndjson": "jsonl"}.get(p.suffix.lower())
            if kind is None:
                continue
            try:
                if kind == "html":
                    _import_html(s, repo, rep, p, label, overwrite)
                elif kind == "pdf":
                    _import_pdf(s, repo, rep, p, label, overwrite)
                elif kind == "jsonl":
                    _import_jsonl(s, repo, rep, p, label, overwrite)
            except Exception as e:
                log.exception("import failed for %s", p)
                rep.skipped.append(f"{p}: {e!r}")
    return rep
