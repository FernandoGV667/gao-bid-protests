import json

import pytest

from gao_protests import pipeline
from gao_protests.chunker import Chunker, split_sentences
from gao_protests.detail import parse_detail
from gao_protests.metadata import extract_agency, extract_citations, extract_protester, extract_solicitation
from gao_protests.parse_html import parse_html_body
from gao_protests.parse_pdf import PageMapper, parse_pdf
from gao_protests.tokens import RegexTokenizer


@pytest.fixture
def csi(fixtures):
    page = parse_detail((fixtures / "product_csi.html").read_text())
    return page, parse_html_body(page.body_html)


def test_detail_page_fields(csi):
    page, _ = csi
    assert page.title == "CSI Aviation, Inc."
    assert page.file_numbers == ["B-424763", "B-424763.2"]
    assert str(page.decision_date) == "2026-11-25"
    assert page.pdf_url == "https://www.gao.gov/assets/900/892173.pdf"
    assert page.highlights.endswith("We sustain the protest.")


def test_html_sections_subsections_and_footnotes(csi):
    _, p = csi
    sections = [x.section for x in p.paragraphs]
    assert sections[0] == "HEADER_METADATA"
    order = list(dict.fromkeys(sections))
    assert order == ["HEADER_METADATA", "DIGEST", "BACKGROUND", "DISCUSSION", "DECISION"]
    subs = [x.subsection for x in p.paragraphs if x.section == "DISCUSSION" and x.subsection]
    assert list(dict.fromkeys(subs)) == ["Sole-Source Justification", "Price Evaluation", "Technical Evaluation",
                                         "Prejudice"]
    # footnotes removed from the body, kept whole (multi-paragraph note 3 joined)
    assert sorted(p.footnotes) == [1, 2, 3, 4, 5, 6, 7]
    assert "subpart 6.3" in p.footnotes[3] and "21.5(f)" in p.footnotes[3]
    assert not any("did not cover the full scope" in x.text for x in p.paragraphs)
    assert [x.footnote_refs for x in p.paragraphs if 4 in x.footnote_refs] == [[4, 5]]
    assert p.matter_of == "CSI Aviation, Inc." and p.file_numbers == ["B-424763", "B-424763.2"]
    assert p.paragraphs[-2].text == "The protest is sustained."


def test_metadata_extraction(csi):
    page, p = csi
    assert extract_agency(p) == "Department of Homeland Security"
    assert extract_protester(p, page.title) == "CSI Aviation, Inc."
    assert extract_solicitation(p) == "70CDCR26R00000022"
    cites = extract_citations(p.full_text())
    for c in ["FAR 6.101", "FAR 6.302-2(a)(2)", "FAR 6.302-2(c)(2)", "FAR 6.303-1", "FAR 15.404-1(b)(2)",
              "DFARS 215.404-1", "DFARS 252.215-7008", "4 C.F.R. § 21.8(d)(1)", "4 C.F.R. § 21.8(f)(1)",
              "4 C.F.R. § 21.1(c)(4)", "4 C.F.R. § 21.5(f)"]:
        assert c in cites, c
    assert cites == sorted(set(cites))


def test_citation_normalization_variants():
    t = ("FAR § 15.306(d); FAR section 9.104-1; Federal Acquisition Regulation 52.212-1; 48 C.F.R. § 15.305; "
         "48 C.F.R. § 252.204-7012; DFARS § 225.872; FAR part 15; FAR subpart 8.4; 4 C.F.R. §§ 21.2(a)(1), 21.2(a)(2)")
    assert extract_citations(t) == sorted({
        "FAR 15.306(d)", "FAR 9.104-1", "FAR 52.212-1", "FAR 15.305", "DFARS 252.204-7012", "DFARS 225.872",
        "FAR part 15", "FAR subpart 8.4", "4 C.F.R. § 21.2(a)(1)", "4 C.F.R. § 21.2(a)(2)"})


def test_agency_fallback_issued_by():
    from gao_protests.structure import Block, assign_sections

    p = assign_sections([Block("DECISION", hint="heading"),
                         Block("Acme protests the award under RFP No. N00024-25-R-1234, issued by the Department of "
                               "the Navy, Naval Sea Systems Command, for ship repair.")])
    assert extract_agency(p) == "Department of the Navy"
    assert extract_solicitation(p) == "N00024-25-R-1234"


def test_sentence_split_keeps_citations_and_markers():
    s = split_sentences("See AT&T Corp., B-414886 et al., Oct. 5, 2017, at 8. Next sentence here. "
                        "Costs are due. [7] We also recommend fees.")
    assert s[0] == "See AT&T Corp., B-414886 et al., Oct. 5, 2017, at 8."
    assert s[2] == "Costs are due.[7]" and s[3] == "We also recommend fees."


@pytest.mark.parametrize("max_tokens,overlap", [(700, 80), (160, 30), (90, 20)])
def test_chunk_budget_sections_and_footnotes(csi, max_tokens, overlap):
    _, p = csi
    tok = RegexTokenizer()
    chunks = Chunker(tok, max_tokens, overlap).chunk(p, "B-424763", "SUSTAINED", "Department of Homeland Security")
    assert chunks and [c["chunk_index"] for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert tok.count(c["contextualized_text"]) <= max_tokens
        assert c["token_count"] == tok.count(c["contextualized_text"])
        label = c["section"] + (f" > {c['subsection_title']}" if c["subsection_title"] else "")
        assert c["contextualized_text"].startswith(f"[B-424763 | SUSTAINED | Department of Homeland Security | {label}]\n")
        assert "Footnotes:" not in c["text"]
        for fn in c["footnotes"]:  # full objects always kept
            assert fn["text"] == p.footnotes[fn["n"]]
            assert f"[{fn['n']}]" in c["text"]
    # no chunk mixes sections: every chunk's paragraphs come from one (section, subsection)
    by_text = {x.text: (x.section, x.subsection) for x in p.paragraphs}
    for c in chunks:
        for para in c["text"].split("\n\n"):
            if para in by_text:
                assert by_text[para] == (c["section"], c["subsection_title"])


def test_overlap_between_consecutive_chunks():
    from gao_protests.structure import Block, assign_sections

    paras = [" ".join(f"Sentence {p}-{i} explains one more point about the evaluation record." for i in range(6))
             for p in range(3)]
    parsed = assign_sections([Block("DISCUSSION", hint="heading")] + [Block(t) for t in paras])
    chunks = Chunker(RegexTokenizer(), 60, 15).chunk(parsed, "B-1", "DENIED", "Army")
    assert len(chunks) > 3
    pairs = list(zip(chunks, chunks[1:]))
    for a, b in pairs:
        aw, bw = a["text"].split(), b["text"].split()
        k = max((k for k in range(1, min(len(aw), len(bw)) + 1) if bw[:k] == aw[-k:]), default=0)
        assert k >= 1, (a["text"][-80:], b["text"][:80])  # b opens with the tail of a
        assert len(" ".join(bw[:k]).split()) <= 30  # ~overlap budget (30 regex tokens)


def test_long_footnote_truncated_only_in_contextualized_text(tokenizer):
    from gao_protests.structure import Block, assign_sections

    long_note = " ".join(["word"] * 400)
    p = assign_sections([Block("DISCUSSION", hint="heading"),
                         Block("The agency's evaluation was reasonable.[1]", footnote_refs=[1])], {1: long_note})
    [c] = Chunker(tokenizer, 120, 20).chunk(p, "B-1", "DENIED", "Army")
    assert tokenizer.count(c["contextualized_text"]) <= 120
    assert c["contextualized_text"].rstrip().endswith("…")
    assert c["footnotes"] == [{"n": 1, "text": long_note}]


def test_pdf_layout_footnotes_headers_and_page_breaks(decision_pdf):
    from conftest import LONG_NOTE

    parsed, pages = parse_pdf(decision_pdf)
    texts = [x.text for x in parsed.paragraphs]
    # running header/footer and page numbers stripped
    assert not any(t.startswith("Page ") or t == "B-999002" for t in texts)
    # footnotes isolated, multi-line note 2 continues across pages and is rejoined
    assert parsed.footnotes[2] == LONG_NOTE
    assert parsed.footnotes[1].startswith("The closing date was extended")
    assert not any("debriefing" in t for t in texts)
    # body sentence that straddles the page break (and the footnote block) stays intact
    straddle = [x for x in parsed.paragraphs if "inconsistent with the stated evaluation criteria" in x.text]
    assert len(straddle) == 1 and (straddle[0].page_start, straddle[0].page_end) == (1, 2)
    assert straddle[0].footnote_refs == [1, 2]
    assert "closing date.[1] The evaluation" in straddle[0].text
    assert [x.section for x in parsed.paragraphs][-2:] == ["DECISION", "DECISION"]
    assert parsed.matter_of == "Example Protester, LLC" and str(parsed.decision_date) == "2026-10-01"
    assert extract_solicitation(parsed) == "W912DY-26-Q-0042"
    assert len(pages) == 2


def test_page_mapper(decision_pdf):
    _, pages = parse_pdf(decision_pdf)
    m = PageMapper(pages)
    assert m.locate("The protester argues that the agency unreasonably evaluated its technical quotation.")[:2] == (2, 2)
    ps, pe, _ = m.locate("received four quotations by the closing date. The evaluation considered technical approach, "
                         "past performance ... with the terms of the solicitation.")
    assert (ps, pe) == (1, 2)
    assert m.locate("text that does not exist anywhere in this decision at all")[:2] == (None, None)


def _seed_row(settings, repo, b, html=None, pdf=None, **fields):
    from gao_protests.pipeline import _rel

    paths = {}
    if html:
        dest = settings.html_dir / "2026" / f"{b}.html"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(html)
        paths["local_html_path"] = _rel(settings, dest)
    if pdf:
        paths["local_pdf_path"] = _rel(settings, pdf)
    repo.upsert(b, ingest_status="PDF_DOWNLOADED", **paths, **fields)


def test_parse_mode_end_to_end_html_plus_pdf_pages(settings, repo, fixtures, decision_pdf, tokenizer):
    _seed_row(settings, repo, "B-424763", html=(fixtures / "product_csi.html").read_text(),
              case_title="CSI Aviation, Inc.", detail_url="https://www.gao.gov/products/b-424763%2Cb-424763.2",
              pdf_url="https://www.gao.gov/assets/900/892173.pdf")  # outcome intentionally empty
    _seed_row(settings, repo, "B-999002", pdf=decision_pdf)
    out = pipeline.parse(settings, repo, tokenizer, limit=None)
    assert sorted(out["parsed"]) == ["B-424763", "B-999002"] and out["failed"] == []

    row = repo.get("B-424763")
    assert row["ingest_status"] == "PARSED" and row["outcome"] == "SUSTAINED"
    assert row["agency"] == "Department of Homeland Security" and row["solicitation_number"] == "70CDCR26R00000022"
    assert "FAR 6.101" in row["far_cfr_citations"]

    pdf_row = repo.get("B-999002")
    assert pdf_row["outcome"] == "DENIED" and pdf_row["agency"] == "Department of the Army"
    pdf_chunks = repo.chunks("B-999002")
    assert all(c["page_start"] in (1, 2) for c in pdf_chunks)
    assert {c["section"] for c in pdf_chunks} >= {"HEADER_METADATA", "DIGEST", "BACKGROUND", "DISCUSSION", "DECISION"}

    lines = (settings.chunks_dir / "B-424763.jsonl").read_text().splitlines()
    rec = json.loads(lines[0])
    for k in ("outcome", "decision_date", "public_release_date", "agency", "solicitation_number",
              "far_cfr_citations", "detail_url", "pdf_url", "contextualized_text", "subsection_title", "footnotes"):
        assert k in rec
    assert rec["outcome"] == "SUSTAINED" and rec["pdf_url"].endswith("892173.pdf")
    assert len(lines) == len(repo.chunks("B-424763"))

    # Re-parse is idempotent (chunks replaced, not duplicated).
    repo.update("B-424763", needs_reparse=True)
    pipeline.parse(settings, repo, tokenizer)
    assert len(repo.chunks("B-424763")) == len(lines)


def test_parse_is_offline(settings, repo, fixtures, tokenizer, monkeypatch):
    import socket

    _seed_row(settings, repo, "B-424763", html=(fixtures / "product_csi.html").read_text())
    attempts = []
    real = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: attempts.append(a) or real(*a, **k))
    pipeline.parse(settings, repo, tokenizer)
    assert attempts == []  # guard replaced connect for the duration of parse


def test_tiktoken_budget_if_available(csi):
    from pathlib import Path

    from gao_protests import tokens

    cache = Path(__file__).parents[1] / "data" / ".tiktoken"  # populated by `gao-protests setup`
    try:
        tok = tokens.TiktokenTokenizer(cache)
        tok.count("x")
    except Exception:
        pytest.skip("tiktoken encoding not cached (run `gao-protests setup`)")
    _, p = csi
    for c in Chunker(tok, 700, 80).chunk(p, "B-424763", "SUSTAINED", "Department of Homeland Security"):
        assert tok.count(c["contextualized_text"]) <= 700
