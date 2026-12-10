import json
import re
from pathlib import Path

from gao_protests import pipeline
from gao_protests.db import metadata


def test_import_bulk_html_pdf_jsonl(settings, repo, fixtures, decision_pdf, tmp_path, tokenizer):
    src = tmp_path / "archive"
    src.mkdir()
    (src / "csi.html").write_text((fixtures / "product_csi.html").read_text())
    (src / "unnamed-decision.pdf").write_bytes(decision_pdf.read_bytes())  # B-number from 'File:' line
    (src / "extra.pdf").write_bytes(decision_pdf.read_bytes())
    (src / "records.jsonl").write_text("\n".join([
        json.dumps({"b_number": "b-410001.2", "title": "Text Only Co.--Reconsideration",
                    "decision_date": "2018-05-01", "outcome": "We deny the request.",
                    "text": "Matter of: Text Only Co.\n\nDECISION\n\nText Only Co. requests reconsideration.\n\n"
                            "DISCUSSION\n\nThe request does not show errors of fact or law. FAR 33.104.\n\n"
                            "The request for reconsideration is denied."}),
        json.dumps({"b_number": "B-410002", "pdf_path": "extra.pdf", "outcome": "DENIED",
                    "detail_url": "https://www.gao.gov/products/b-410002"}),
        json.dumps({"title": "missing number"}),
    ]))
    cp_before = repo.checkpoint()
    rep = pipeline.import_bulk(settings, repo, src, label="archive1")
    assert sorted(rep.imported) == ["B-410001.2", "B-410002", "B-424763", "B-999002"]
    assert any("records.jsonl:3" in s for s in rep.skipped)
    assert repo.checkpoint()["forward_high_water_date"] == cp_before["forward_high_water_date"]

    row = repo.get("B-410001.2")
    assert row["source"] == "import:archive1" and row["decision_type"] == "RECONSIDERATION"
    assert row["outcome"] == "DENIED" and row["local_html_path"].endswith(".txt")
    assert repo.get("B-999002")["local_pdf_path"].startswith("pdfs/2026/")

    out = pipeline.parse(settings, repo, tokenizer)
    assert out["failed"] == [] and len(out["parsed"]) == 4
    txt_chunks = repo.chunks("B-410001.2")
    assert {c["section"] for c in txt_chunks} == {"HEADER_METADATA", "BACKGROUND", "DISCUSSION", "DECISION"}
    assert repo.get("B-410001.2")["far_cfr_citations"] == ["FAR 33.104"]

    # Idempotent re-import: nothing new, parsed rows untouched.
    rep2 = pipeline.import_bulk(settings, repo, src, label="archive1")
    assert rep2.imported == [] and repo.get("B-424763")["ingest_status"] == "PARSED"


def test_import_does_not_overwrite_gao_rows_unless_asked(settings, repo, fixtures, tmp_path):
    repo.upsert("B-424763", source="gao.gov", ingest_status="DISCOVERED", case_title="From gao.gov",
                outcome="SUSTAINED")
    f = tmp_path / "csi.html"
    f.write_text((fixtures / "product_csi.html").read_text())
    pipeline.import_bulk(settings, repo, f, label="x")
    row = repo.get("B-424763")
    assert row["source"] == "gao.gov" and row["case_title"] == "From gao.gov"
    assert row["local_html_path"] and row["ingest_status"] == "PDF_DOWNLOADED"  # gained a parseable source
    pipeline.import_bulk(settings, repo, f, label="x", overwrite=True)
    row = repo.get("B-424763")
    assert row["source"] == "import:x" and row["case_title"] == "CSI Aviation, Inc." and row["needs_reparse"]


def test_postgres_ddl_matches_core_metadata():
    sql = (Path(__file__).parents[1] / "sql" / "postgres_pgvector.sql").read_text()
    sql = re.sub(r"--[^\n]*", "", sql)
    pg_only = {"decision_chunks": {"embedding", "search_tsv"}}
    for table in metadata.sorted_tables:
        m = re.search(rf"CREATE TABLE IF NOT EXISTS {table.name} \((.*?)\n\);", sql, re.S)
        assert m, table.name
        cols = set()
        for line in m.group(1).splitlines():
            tok = line.strip().split()
            if tok and tok[0].upper() not in ("CONSTRAINT", "CHECK") and not tok[0].startswith("("):
                cols.add(tok[0].rstrip(","))
        assert cols - pg_only.get(table.name, set()) == {c.name for c in table.columns}, table.name
    assert "vector(" in sql and "tsvector GENERATED ALWAYS" in sql and "USING hnsw" in sql
    for table in metadata.sorted_tables:
        for c in table.columns:
            if c.type.__class__.__name__ == "JSON":
                assert re.search(rf"\b{c.name}\s+JSONB", sql), c.name


def test_json_columns_use_jsonb_variant():
    from sqlalchemy.dialects import postgresql

    from gao_protests.db import gao_decisions

    compiled = gao_decisions.c.far_cfr_citations.type.dialect_impl(postgresql.dialect())
    assert isinstance(compiled, postgresql.JSONB)


def test_status_report(settings, repo):
    repo.upsert("B-1", ingest_status="DISCOVERED", source="gao.gov", outcome="DENIED")
    st = pipeline.status(settings, repo)
    assert st["by_status"] == {"DISCOVERED": 1} and st["by_outcome"] == {"DENIED": 1}
    assert "total" in st["disk_bytes"]
