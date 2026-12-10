import datetime as dt
from pathlib import Path

import pytest

from gao_protests import pipeline
from gao_protests.listing import parse_recent
from gao_protests.util import parse_month_day

TODAY = dt.date(2026, 12, 10)
PDF_BYTES = b"%PDF-1.4\n% fake pdf for tests\n%%EOF\n"


def _serve_all(site, fixtures: Path, pdf: bytes = PDF_BYTES):
    site.set("/legal/bid-protests/recent", (fixtures / "recent.html").read_text())
    csi = (fixtures / "product_csi.html").read_text()
    for it in parse_recent((fixtures / "recent.html").read_text(), TODAY):
        path = it.detail_url.replace("https://www.gao.gov", "")
        site.set(path, csi.replace("/assets/900/892173.pdf", f"/assets/900/{it.b_number}.pdf"))
        site.set(f"/assets/900/{it.b_number}.pdf", pdf, ctype="application/pdf", headers={"ETag": '"v1"'})


def test_listing_parse(fixtures):
    items = parse_recent((fixtures / "recent.html").read_text(), TODAY)
    assert len(items) == 8
    first = items[0]
    assert first.b_number == "B-424705.2"
    assert first.file_numbers == ["B-424705.2", "B-424705.3", "B-424705.4"]
    assert first.release_date == dt.date(2026, 12, 9)
    assert first.status_text == "We deny the protest."
    assert first.detail_url == "https://www.gao.gov/products/b-424705.2%2Cb-424705.3%2Cb-424705.4"


def test_year_rollover():
    assert parse_month_day("Dec 30", dt.date(2027, 1, 3)) == dt.date(2026, 12, 30)
    assert parse_month_day("Jan 02", dt.date(2027, 1, 3)) == dt.date(2027, 1, 2)
    assert parse_month_day("Feb 29", dt.date(2028, 3, 1)) == dt.date(2028, 2, 29)


def test_checkpoint_advances_and_dedup_is_idempotent(settings, repo, make_fetcher, site, fixtures):
    _serve_all(site, fixtures)
    r1 = pipeline.incremental(settings, repo, make_fetcher(), limit=3, today=TODAY)
    # oldest-first processing: the three Dec 03 items
    assert sorted(r1.new) == ["B-424527.2", "B-424710", "B-424786"]
    cp = repo.checkpoint()
    assert cp["forward_high_water_date"] == dt.date(2026, 12, 3)
    assert sorted(cp["forward_seen_b_numbers"]) == ["B-424527.2", "B-424710", "B-424786"]
    row = repo.get("B-424786")
    assert row["ingest_status"] == "PDF_DOWNLOADED"
    assert row["outcome"] == "DISMISSED" and row["outcome_raw"] == "We dismiss the protest."
    assert row["decision_date"] == dt.date(2026, 11, 25)
    assert row["public_release_date"] == dt.date(2026, 12, 3)
    assert (settings.data_dir / row["local_pdf_path"]).read_bytes() == PDF_BYTES
    assert len(row["pdf_sha256"]) == 64

    r2 = pipeline.incremental(settings, repo, make_fetcher(), today=TODAY)
    assert len(r2.new) == 5 and r2.skipped_known == 3
    assert repo.checkpoint()["forward_high_water_date"] == dt.date(2026, 12, 9)
    assert repo.get("B-423607.7")["decision_type"] == "COSTS"
    assert repo.get("B-424714.2")["decision_type"] == "PROTEST_AND_RECONSIDERATION"

    calls_before = len(site.calls)
    r3 = pipeline.incremental(settings, repo, make_fetcher(), today=TODAY)
    assert r3.new == [] and r3.skipped_known == 8
    assert site.calls[calls_before:] == ["/legal/bid-protests/recent"]  # robots cached; nothing else fetched
    assert sum(repo.counts_by("ingest_status").values()) == 8


def test_gap_warning(settings, repo, make_fetcher, site, fixtures):
    _serve_all(site, fixtures)
    repo.update_checkpoint(forward_high_water_date=dt.date(2026, 11, 1), forward_seen_b_numbers=[])
    r = pipeline.incremental(settings, repo, make_fetcher(), limit=1, today=TODAY)
    assert r.gap_warning and "may have been missed" in r.gap_warning


def _stub_listing(site, fixtures):
    html = (fixtures / "recent.html").read_text()
    stub_item = html.replace("/products/b-424786", "/products/b-999001").replace(
        "B-424786</div>", "B-999001</div>").replace("Pioneer HUBZone Innovators, LLC", "Stub Protester, LLC")
    site.set("/legal/bid-protests/recent", stub_item)
    site.set("/products/b-999001", (fixtures / "product_stub.html").read_text())


def test_stub_retry_within_30_days_then_pdf_arrives(settings, repo, make_fetcher, site, fixtures):
    _serve_all(site, fixtures)
    _stub_listing(site, fixtures)
    pipeline.incremental(settings, repo, make_fetcher(), today=TODAY)
    stub = repo.get("B-999001")
    assert stub["ingest_status"] == "DISCOVERED" and stub["local_pdf_path"] is None
    assert stub["outcome"] == "DISMISSED"  # from the listing status line

    # 2.5 weeks later the redacted version is published.
    site.set("/products/b-999001", (fixtures / "product_csi.html").read_text()
             .replace("/assets/900/892173.pdf", "/assets/900/B-999001.pdf"))
    site.set("/assets/900/B-999001.pdf", PDF_BYTES, ctype="application/pdf")
    r = pipeline.incremental(settings, repo, make_fetcher(), today=TODAY + dt.timedelta(days=18))
    assert r.rechecked == ["B-999001"]
    assert repo.get("B-999001")["ingest_status"] == "PDF_DOWNLOADED"


def test_stub_ages_out_and_fails_after_max_attempts(settings, repo, make_fetcher, site, fixtures):
    _serve_all(site, fixtures)
    _stub_listing(site, fixtures)
    pipeline.incremental(settings, repo, make_fetcher(), today=TODAY)
    # Outside the window: not re-polled.
    r = pipeline.incremental(settings, repo, make_fetcher(), today=TODAY + dt.timedelta(days=40))
    assert r.rechecked == []
    # Inside the window, page now 404s three times -> FAILED.
    site.routes.pop("/products/b-999001")
    for day in (1, 2, 3):
        pipeline.incremental(settings, repo, make_fetcher(), today=TODAY + dt.timedelta(days=day))
    row = repo.get("B-999001")
    assert row["ingest_status"] == "FAILED" and row["retry_count"] == 3
    assert "404" in row["error_message"]


def test_changed_pdf_sha_flags_reparse(settings, repo, make_fetcher, site, fixtures):
    _serve_all(site, fixtures)
    pipeline.incremental(settings, repo, make_fetcher(), limit=1, today=TODAY)
    b = repo.checkpoint()["forward_seen_b_numbers"][0]
    old_sha = repo.get(b)["pdf_sha256"]
    repo.update(b, ingest_status="PARSED")
    # Unchanged (ETag matches -> 304): nothing flagged.
    r = pipeline.incremental(settings, repo, make_fetcher(), limit=0, today=TODAY, recheck_pdfs=True)
    assert b in r.rechecked and r.reparse_flagged == []
    # Amended PDF posted under the same URL.
    site.set(f"/assets/900/{b}.pdf", PDF_BYTES + b"% amended\n", ctype="application/pdf", headers={"ETag": '"v2"'})
    r = pipeline.incremental(settings, repo, make_fetcher(), limit=0, today=TODAY, recheck_pdfs=True)
    row = repo.get(b)
    assert b in r.reparse_flagged
    assert row["needs_reparse"] and row["pdf_sha256"] != old_sha and row["ingest_status"] == "PDF_DOWNLOADED"


def test_blocked_run_keeps_checkpoint(settings, repo, make_fetcher, site, fixtures):
    _serve_all(site, fixtures)
    items = parse_recent((fixtures / "recent.html").read_text(), TODAY)
    blocked = [i for i in items if i.b_number == "B-424710"][0]
    site.set(blocked.detail_url.replace("https://www.gao.gov", ""), "denied", status=403)
    from gao_protests.http import Blocked

    with pytest.raises(Blocked):
        pipeline.incremental(settings, repo, make_fetcher(), today=TODAY)
    # B-424527.2 sorts before B-424710 on Dec 03 and completed; its progress is persisted.
    assert repo.get("B-424527.2")["ingest_status"] == "PDF_DOWNLOADED"
    assert repo.checkpoint()["forward_high_water_date"] == dt.date(2026, 12, 3)
