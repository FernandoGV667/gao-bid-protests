"""Regression tests on real public GAO decisions downloaded by the 2026-12-10 smoke test
(public U.S. government works). Real PDFs differ from the synthetic one in ways that matter:
footnotes use the same 12pt font as the body, Word emits a page as one text block with blank-line
paragraph breaks, tables draw short border rules, and long notes carry '(continued)' notices."""

import re
from pathlib import Path

import pytest

from gao_protests.detail import parse_detail
from gao_protests.metadata import extract_agency, extract_solicitation
from gao_protests.parse_html import parse_html_body
from gao_protests.parse_pdf import PageMapper, parse_pdf

REAL = Path(__file__).parent / "fixtures" / "real"
CASES = {
    # b_number: (agency, solicitation, outcome sentence)
    "B-424710": ("United States Special Operations Command", "H92254-25-RE-001", "The protest is denied."),
    "B-424527.2": ("General Services Administration", None, "The protest is denied."),
}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


@pytest.fixture(params=sorted(CASES), scope="module")
def case(request):
    b = request.param
    page = parse_detail((REAL / f"{b}.html").read_text())
    html = parse_html_body(page.body_html)
    pdf, pages = parse_pdf(REAL / f"{b}.pdf")
    return b, html, pdf, pages


def test_pdf_footnotes_match_html_exactly(case):
    _, html, pdf, _ = case
    assert html.footnotes and sorted(pdf.footnotes) == sorted(html.footnotes)
    for n, text in html.footnotes.items():
        assert _norm(pdf.footnotes[n]) == _norm(text), n
        assert "continued" not in _norm(pdf.footnotes[n]).split()[-1:]


def test_pdf_body_has_no_footnote_text(case):
    _, html, pdf, _ = case
    body = _norm(" ".join(p.text for p in pdf.paragraphs))
    for n, text in html.footnotes.items():
        if len(_norm(text)) > 60:
            assert _norm(text)[:60] not in body, n


def test_sections_and_metadata_from_both_sources(case):
    b, html, pdf, _ = case
    agency, sol, closing = CASES[b]
    for parsed in (html, pdf):
        assert list(dict.fromkeys(p.section for p in parsed.paragraphs)) == [
            "HEADER_METADATA", "DIGEST", "BACKGROUND", "DISCUSSION", "DECISION"]
        assert extract_agency(parsed) == agency
        assert extract_solicitation(parsed) == sol
        assert closing in parsed.closing
        assert b in parsed.file_numbers
    assert not any(p.text.startswith("Page ") for p in pdf.paragraphs)


def test_table_rules_are_not_the_footnote_separator():
    pdf, _ = parse_pdf(REAL / "B-424710.pdf")
    # The ratings table on page 6 sits above the separator; its cells must stay out of footnote 8.
    assert "outstanding" not in _norm(pdf.footnotes[8])
    assert "Task Order Management" in " ".join(p.text for p in pdf.paragraphs)


def test_html_chunks_map_to_pdf_pages(case):
    _, html, _, pages = case
    m = PageMapper(pages)
    cursor, found = 0, 0
    for p in html.paragraphs:
        if len(p.text.split()) < 12:
            continue
        ps, pe, cursor = m.locate(p.text, cursor)
        found += ps is not None
        if ps is not None:
            assert 1 <= ps <= pe <= len(pages)
    assert found >= 0.9 * sum(1 for p in html.paragraphs if len(p.text.split()) >= 12)
