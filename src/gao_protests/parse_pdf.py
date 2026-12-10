"""PDF front-end (fallback when the HTML body is missing) and PDF page mapping for chunks.

Layout cues (PyMuPDF get_text("dict")):
- body font size = most common span size weighted by characters
- running headers/footers = lines in the top/bottom margin band that repeat on most pages (digits
  masked) or look like page numbers ('Page 3', '3', 'Page 3 B-424763') -> dropped
- footnotes = lines below the short horizontal separator rule (page.get_drawings()) with a smaller
  font; without a rule, the trailing run of small-font lines at the page bottom. A line starting with
  a number begins a new note; other lines continue the previous note (also across pages).
- superscript numerals in body text become '[N]' markers and are recorded as footnote refs.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from .structure import Block, ParsedDecision, assign_sections, looks_like_heading, looks_like_subheading
from .util import clean_text

_PAGE_NO_RE = re.compile(r"^(?:page\s+)?\d{1,3}(?:\s+of\s+\d{1,3})?(?:\s+B-\d{6}(?:[.,;\s]+.*)?)?$", re.I)
_NOTE_START_RE = re.compile(r"^(\d{1,3})\s+(\S.*)$")
_CONTINUED_RE = re.compile(r"^[(\[]?\s*(?:\.{3}|…)?\s*continued\s*(?:\.{3}|…)?\s*[)\]]?\.?$", re.I)
SUPERSCRIPT_FLAG = 1
BOLD_FLAG = 16


@dataclass
class Line:
    page: int  # 1-based
    y0: float
    y1: float
    x0: float
    text: str
    size: float
    bold: bool
    block_id: int
    refs: list[int]
    starts_note: int | None = None  # footnote number if the line opens with a superscript/number


def _read_lines(doc: pymupdf.Document) -> tuple[list[Line], list[float], dict[int, float | None]]:
    lines: list[Line] = []
    heights: list[float] = []
    rules: dict[int, float | None] = {}
    cands: dict[int, list[tuple[float, float, float]]] = {}
    for pno, page in enumerate(doc, start=1):
        h, w = page.rect.height, page.rect.width
        heights.append(h)
        cands[pno] = [
            (d["rect"].x0, d["rect"].y0, d["rect"].width)
            for d in page.get_drawings()
            if d.get("rect") is not None and d["rect"].height <= 2.5 and 100 <= d["rect"].width <= 220
            and d["rect"].y0 > h * 0.35
        ]
        data = page.get_text("dict")
        for bid, blk in enumerate(data["blocks"]):
            if blk.get("type") != 0:
                continue
            for ln in blk["lines"]:
                spans = [s for s in ln["spans"] if s["text"].strip()]
                if not spans:
                    continue
                body_sizes = [s["size"] for s in spans if not (s["flags"] & SUPERSCRIPT_FLAG)]
                size = max(body_sizes) if body_sizes else max(s["size"] for s in spans)
                parts: list[str] = []
                refs: list[int] = []
                starts_note = None
                for k, s in enumerate(spans):
                    t = s["text"]
                    is_sup = bool(s["flags"] & SUPERSCRIPT_FLAG) or (s["size"] < size - 2 and t.strip().isdigit())
                    if is_sup and t.strip().isdigit():
                        n = int(t.strip())
                        if k == 0:
                            starts_note = n
                            parts.append(f"{n} ")
                        else:
                            refs.append(n)
                            parts.append(f"[{n}]")
                    else:
                        # Word sometimes omits the space glyph between differently styled spans.
                        if parts and k > 0 and not parts[-1].endswith(" ") and not t.startswith(" ") \
                                and s["bbox"][0] - spans[k - 1]["bbox"][2] > 1.0:
                            parts.append(" ")
                        parts.append(t)
                text = clean_text("".join(parts))
                if not text:
                    continue
                lines.append(Line(pno, ln["bbox"][1], ln["bbox"][3], ln["bbox"][0], text, round(size, 1),
                                  all(s["flags"] & BOLD_FLAG for s in spans), bid, refs, starts_note))
    # Word's footnote separator is a short (~144pt) rule starting at the left text margin; it is the
    # LOWEST such rule on the page. Table cell borders are short rules too, but start elsewhere.
    xs = Counter(round(ln.x0) for ln in lines if len(ln.text) > 20)
    margin = xs.most_common(1)[0][0] if xs else 72
    for pno, rects in cands.items():
        at_margin = [y for x, y, _ in rects if abs(x - margin) <= 6]
        rules[pno] = max(at_margin) if at_margin else None
    return lines, heights, rules


def _body_size(lines: list[Line]) -> float:
    c: Counter[float] = Counter()
    for ln in lines:
        c[ln.size] += len(ln.text)
    return c.most_common(1)[0][0] if c else 12.0


def _strip_headers_footers(lines: list[Line], heights: list[float]) -> list[Line]:
    n_pages = len(heights)
    def band(ln: Line) -> bool:
        h = heights[ln.page - 1]
        return ln.y1 <= h * 0.09 or ln.y0 >= h * 0.91
    mask = lambda t: re.sub(r"\d+", "#", t.lower())
    counts = Counter(mask(ln.text) for ln in lines if band(ln))
    keep = []
    for ln in lines:
        if band(ln) and (_PAGE_NO_RE.match(ln.text) or (n_pages >= 2 and counts[mask(ln.text)] >= max(2, n_pages // 2))):
            continue
        keep.append(ln)
    return keep


def _split_footnotes(lines: list[Line], heights: list[float], rules: dict[int, float | None],
                     body: float) -> tuple[list[Line], dict[int, str]]:
    notes: dict[int, str] = {}
    body_lines: list[Line] = []
    last_note: int | None = None
    by_page: dict[int, list[Line]] = {}
    for ln in lines:
        by_page.setdefault(ln.page, []).append(ln)
    for pno in sorted(by_page):
        page_lines = sorted(by_page[pno], key=lambda l: (l.y0, l.x0))
        rule = rules.get(pno)
        if rule is not None:
            # Real GAO PDFs (Word -> Acrobat PDFMaker) set footnotes in the SAME 12pt font as the body,
            # so the separator rule alone decides. Headers/footers were already stripped.
            is_note = [ln.y0 >= rule - 1 for ln in page_lines]
        else:  # trailing run of small-font lines in the bottom half
            is_note = [False] * len(page_lines)
            for k in range(len(page_lines) - 1, -1, -1):
                ln = page_lines[k]
                if ln.size < body - 0.9 and ln.y0 > heights[pno - 1] * 0.5:
                    is_note[k] = True
                else:
                    break
        for ln, note in zip(page_lines, is_note):
            if not note:
                body_lines.append(ln)
                continue
            if _CONTINUED_RE.match(ln.text):
                continue
            m = _NOTE_START_RE.match(ln.text)
            num = ln.starts_note or (int(m.group(1)) if m else None)
            if num is not None and (last_note is None or num == last_note + 1 or num not in notes):
                text = m.group(2) if m else ln.text
                notes[num] = text
                last_note = num
            elif last_note is not None:
                prev = notes[last_note]
                notes[last_note] = (prev[:-1] + ln.text) if prev.endswith("-") else f"{prev} {ln.text}"
    return body_lines, {k: clean_text(v) for k, v in notes.items()}


def _paragraphs(lines: list[Line]) -> list[Block]:
    blocks: list[Block] = []
    cur: list[Line] = []

    def flush():
        if not cur:
            return
        text = ""
        for ln in cur:
            text = (text[:-1] + ln.text) if text.endswith("-") and ln.text[:1].islower() else f"{text} {ln.text}"
        text = clean_text(text)
        refs = [r for ln in cur for r in ln.refs]
        hint = None
        if len(cur) == 1 and looks_like_heading(text):
            hint = "heading"
        elif len(cur) == 1 and cur[0].bold and looks_like_subheading(text):
            hint = "subheading"
        blocks.append(Block(text, hint, refs, cur[0].page, cur[-1].page))
        cur.clear()

    for ln in lines:
        if cur:
            prev = cur[-1]
            same_line = ln.page == prev.page and abs(ln.y0 - prev.y0) < 2  # 'Matter of:' + value spans
            same_block = ln.page == prev.page and ln.block_id == prev.block_id
            gap = ln.y0 - prev.y1
            # Word exports a whole page as one text block; paragraphs are separated by (dropped) blank
            # lines, i.e. a vertical gap of roughly one line. Normal line-to-line gaps are ~0 or negative.
            page_carry = ln.page != prev.page and not re.search(r"[.:;?!”\"]$", prev.text) and ln.text[:1].islower()
            heading_edge = (ln.bold and looks_like_heading(ln.text)) or (prev.bold and looks_like_heading(prev.text))
            if heading_edge and not same_line:
                flush()
            elif not same_line and not (same_block and gap < (prev.y1 - prev.y0) * 0.4) and not page_carry:
                flush()
        cur.append(ln)
    flush()
    return blocks


def pdf_to_blocks(path: Path) -> tuple[list[Block], dict[int, str], list[str]]:
    """Returns body blocks, footnotes, and per-page body text (for page mapping)."""
    with pymupdf.open(path) as doc:
        lines, heights, rules = _read_lines(doc)
    if not lines:
        return [], {}, []
    body = _body_size(lines)
    lines = _strip_headers_footers(lines, heights)
    body_lines, notes = _split_footnotes(lines, heights, rules, body)
    pages = [""] * len(heights)
    for ln in lines:  # page text for mapping includes footnotes (chunks may carry them)
        pages[ln.page - 1] += " " + ln.text
    return _paragraphs(body_lines), notes, [clean_text(p) for p in pages]


def parse_pdf(path: Path) -> tuple[ParsedDecision, list[str]]:
    blocks, notes, pages = pdf_to_blocks(path)
    return assign_sections(blocks, notes), pages


def pdf_page_texts(path: Path) -> list[str]:
    return pdf_to_blocks(path)[2]


# ---- page mapping ----------------------------------------------------------
def _tokens(s: str) -> list[str]:
    s = re.sub(r"\[\d+\]", " ", s.lower())
    return re.findall(r"[a-z0-9]+", s)


class PageMapper:
    """Locate a chunk's first/last words in the PDF's page texts with 6-gram anchors."""

    N = 6

    def __init__(self, pages: list[str]):
        self.tok_page: list[int] = []
        toks: list[str] = []
        for i, p in enumerate(pages, start=1):
            t = _tokens(p)
            toks.extend(t)
            self.tok_page.extend([i] * len(t))
        self.index: dict[tuple[str, ...], list[int]] = {}
        for i in range(len(toks) - self.N + 1):
            self.index.setdefault(tuple(toks[i:i + self.N]), []).append(i)

    def _find(self, grams: list[tuple[str, ...]], after: int) -> int | None:
        for g in grams:
            for pos in self.index.get(g, []):
                if pos >= after:
                    return pos
        return None

    def locate(self, text: str, after_token: int = 0) -> tuple[int | None, int | None, int]:
        t = _tokens(text)
        if len(t) < self.N or not self.index:
            return None, None, after_token
        starts = [tuple(t[i:i + self.N]) for i in range(0, min(12, len(t) - self.N + 1))]
        ends = [tuple(t[i:i + self.N]) for i in range(len(t) - self.N, max(-1, len(t) - self.N - 12), -1)]
        s = self._find(starts, after_token)
        if s is None:
            s = self._find(starts, 0)
        e = self._find(ends, s if s is not None else 0)
        ps = self.tok_page[s] if s is not None else None
        pe = self.tok_page[e + self.N - 1] if e is not None else ps
        return ps, pe, (s if s is not None else after_token)
