"""HTML front-end: the decision body in .field--name-field-html-block (Word-exported HTML).

Observed markup (2026-12): p.protectionTitle, p.redacted, p.matterOf, p.file, p.date:, counsel block
with <br>; DIGEST/DECISION in <strong>; other section headings are plain all-caps <p>; footnote refs
<a href="#_ftnN">[N]</a>; footnote bodies <div id="ftnN"> after <hr width="33%">.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, NavigableString, Tag

from .structure import Block, ParsedDecision, assign_sections, looks_like_heading, looks_like_subheading
from .util import clean_text

_FTN_ID_RE = re.compile(r"^_?ftn(\d+)$")
_REF_HREF_RE = re.compile(r"#_?ftn(\d+)$")
_BLOCK_TAGS = ("p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "td")
_EMPH_TAGS = ("strong", "b", "em", "i", "u")


def _extract_footnotes(soup: BeautifulSoup) -> dict[int, str]:
    notes: dict[int, str] = {}
    for div in soup.find_all(id=_FTN_ID_RE):
        if div.name == "a":  # <a name="_ftn1"> inside a <p>: the paragraph is the note
            continue
        n = int(_FTN_ID_RE.match(div["id"]).group(1))
        notes[n] = _note_text(div, n)
        div.decompose()
    # Fallback: notes as <p><a name="_ftnN" href="#_ftnrefN">[N]</a> text</p>
    for a in soup.find_all("a", attrs={"name": _FTN_ID_RE}):
        n = int(_FTN_ID_RE.match(a["name"]).group(1))
        holder = a.find_parent(_BLOCK_TAGS) or a.parent
        if n not in notes and holder is not None:
            notes[n] = _note_text(holder, n)
            holder.decompose()
    for hr in soup.find_all("hr"):
        hr.decompose()
    return notes


def _note_text(el: Tag, n: int) -> str:
    text = clean_text(el.get_text(" "))
    return re.sub(rf"^\[?{n}\]?\s*", "", text)


def _is_emphasized_only(p: Tag) -> bool:
    """True if every non-blank text node sits inside <strong>/<em>/<u> (a formatted subheading)."""
    style = (p.get("style") or "").replace(" ", "").lower()
    if "text-decoration:underline" in style or "font-style:italic" in style:
        return True
    texts = [t for t in p.find_all(string=True) if clean_text(str(t))]
    return bool(texts) and all(t.find_parent(_EMPH_TAGS) is not None and t.find_parent(_EMPH_TAGS) in p.descendants
                               for t in texts)


def _top_blocks(root: Tag) -> list[Tag]:
    found = []
    for el in root.find_all(_BLOCK_TAGS):
        parent = el.find_parent(_BLOCK_TAGS)
        if parent is None or parent not in root.descendants:
            found.append(el)
    return found


def html_to_blocks(body_html: str) -> tuple[list[Block], dict[int, str]]:
    soup = BeautifulSoup(body_html, "lxml")
    root = soup.body or soup
    notes = _extract_footnotes(soup)
    blocks: list[Block] = []
    for el in _top_blocks(root):
        refs = []
        for a in el.find_all("a", href=_REF_HREF_RE):
            refs.append(int(_REF_HREF_RE.search(a["href"]).group(1)))
            a.replace_with(NavigableString(f"[{refs[-1]}]"))
        classes = " ".join(el.get("class") or [])
        # Counsel block / multi-line header paragraphs: split on <br>.
        if el.find("br") and ("for the" in el.get_text() or "General Counsel" in el.get_text()):
            parts = [clean_text(s) for s in el.get_text("\n").split("\n")]
            lines = [s for s in parts if s]
            # Re-join the signature ('Name' + 'General Counsel') into one line.
            if any("General Counsel" in s for s in lines) and not any("for the" in s for s in lines):
                blocks.append(Block(" ".join(lines), footnote_refs=refs))
            else:
                blocks.extend(Block(s, hint="header") for s in lines)
            continue
        text = clean_text(el.get_text(" "))
        if not text:
            continue
        hint = None
        if any(c in classes for c in ("protectionTitle", "redacted", "matterOf", "file", "date")):
            hint = "header"
        elif looks_like_heading(text):
            hint = "heading"
        elif _is_emphasized_only(el) and looks_like_subheading(text) and text != "Decision":
            hint = "subheading"
        blocks.append(Block(text, hint=hint, footnote_refs=refs))
    return blocks, notes


def parse_html_body(body_html: str) -> ParsedDecision:
    blocks, notes = html_to_blocks(body_html)
    return assign_sections(blocks, notes)
