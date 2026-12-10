"""Section-aware, token-bounded chunking with overlap.

Invariants:
- a chunk never crosses a (section, subsection) boundary
- token_count(contextualized_text) <= max_tokens, where contextualized_text =
  "[B-NUMBER | OUTCOME | Agency | Section > Subsection]\\n" + body + optional "\\nFootnotes:\\n[n] ..."
- a unit is admitted only if prefix + body + its FULL footnotes fit; footnotes are truncated (inside
  contextualized_text only) solely when a single unit cannot fit otherwise. The `footnotes` field always
  holds full {"n", "text"} objects.
- packing is paragraph-first; a paragraph that does not fit (alone, or after the overlap) is split into
  sentences, and an oversized sentence into word windows. Pieces of one paragraph re-join with spaces.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field

from .structure import Paragraph, ParsedDecision
from .tokens import Tokenizer

_ABBREV = re.compile(
    r"(?:\b(?:Inc|Corp|Co|Ltd|LLC|Id|id|No|Nos|v|vs|Esq|al|e\.g|i\.e|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|"
    r"Nov|Dec|Supp|Fed|Cl|Cir|Mr|Ms|Mrs|Dr|amend|Tab|Exh|Ex|Att|para|pp|p|Vol|seq|Cong|Sess|Pub|Stat|"
    r"U\.S|U\.S\.C|C\.F\.R|F\.A\.R|Comp|Gen|App|Ct)|\b[A-Z])\.$"
)
_SPLIT = re.compile(r"(?<=[.!?])[\"”’)]?\s+(?=[\"“(\[]?[A-Z0-9])")
_REF = re.compile(r"\[(\d{1,3})\]")


def split_sentences(text: str) -> list[str]:
    out: list[str] = []
    for p in _SPLIT.split(text):
        # A footnote marker after the period belongs to the preceding sentence: 'fees. [7] We also ...'
        m = re.match(r"^((?:\[\d{1,3}\]\s*)+)(.*)$", p)
        if out and m:
            out[-1] = f"{out[-1]}{m.group(1).strip()}"
            p = m.group(2)
            if not p:
                continue
        if out and _ABBREV.search(out[-1]):
            out[-1] = f"{out[-1]} {p}"
        else:
            out.append(p)
    return [s for s in out if s.strip()]


def _refs_in(text: str) -> list[int]:
    return [int(n) for n in _REF.findall(text)]


@dataclass
class Unit:
    text: str
    refs: list[int]
    pid: int  # source paragraph id; consecutive units of one paragraph join with a space
    page_start: int | None = None
    page_end: int | None = None
    splittable: bool = True


@dataclass
class Chunker:
    tokenizer: Tokenizer
    max_tokens: int = 700
    overlap_tokens: int = 80
    footnotes: dict[int, str] = field(default_factory=dict)

    # ---- rendering -----------------------------------------------------------
    @staticmethod
    def prefix(b_number: str, outcome: str | None, agency: str | None, section: str, sub: str | None) -> str:
        label = section + (f" > {sub}" if sub else "")
        return f"[{b_number} | {outcome or 'UNKNOWN'} | {agency or 'Unknown agency'} | {label}]"

    @staticmethod
    def body(units: list[Unit]) -> str:
        out = ""
        for i, u in enumerate(units):
            sep = "" if i == 0 else (" " if units[i - 1].pid == u.pid else "\n\n")
            out += sep + u.text
        return out

    def _refs(self, units: list[Unit]) -> list[int]:
        seen: list[int] = []
        for u in units:
            for r in u.refs:
                if r in self.footnotes and r not in seen:
                    seen.append(r)
        return seen

    def render(self, prefix: str, units: list[Unit], truncate: bool = False) -> str:
        head = f"{prefix}\n{self.body(units)}"
        refs = self._refs(units)
        if not refs:
            return head
        notes = [f"[{n}] {self.footnotes[n]}" for n in refs]
        full = head + "\nFootnotes:\n" + "\n".join(notes)
        if not truncate or self.tokenizer.count(full) <= self.max_tokens:
            return full
        # Shrink footnote text (contextualized_text only) to what is left of the budget.
        out = head + "\nFootnotes:"
        if self.tokenizer.count(out) > self.max_tokens:
            return head
        for note in notes:
            cand = f"{out}\n{note}"
            if self.tokenizer.count(cand) <= self.max_tokens:
                out = cand
                continue
            words = note.split()
            lo, hi = 0, len(words)
            while lo < hi:  # largest prefix of the note that fits with an ellipsis
                mid = (lo + hi + 1) // 2
                if self.tokenizer.count(f"{out}\n{' '.join(words[:mid])} …") <= self.max_tokens:
                    lo = mid
                else:
                    hi = mid - 1
            if lo > 1:
                out = f"{out}\n{' '.join(words[:lo])} …"
            break
        return out

    def fits(self, prefix: str, units: list[Unit]) -> bool:
        return self.tokenizer.count(self.render(prefix, units)) <= self.max_tokens

    def _body_fits(self, prefix: str, text: str) -> bool:
        return self.tokenizer.count(f"{prefix}\n{text}") <= self.max_tokens

    # ---- unit preparation ----------------------------------------------------
    def _split(self, u: Unit, prefix: str) -> list[Unit]:
        """Paragraph -> sentences; oversized sentence -> word windows. Returns [] if u is atomic."""
        if not u.splittable:
            return []
        sentences = split_sentences(u.text)
        if len(sentences) > 1:
            return [Unit(s, _refs_in(s), u.pid, u.page_start, u.page_end) for s in sentences]
        if self._body_fits(prefix, u.text):
            return []  # a single sentence that fits on its own is atomic
        words, out, start = u.text.split(), [], 0
        while start < len(words):
            lo, hi = start + 1, len(words)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if self._body_fits(prefix, " ".join(words[start:mid])):
                    lo = mid
                else:
                    hi = mid - 1
            piece = " ".join(words[start:lo])
            out.append(Unit(piece, _refs_in(piece), u.pid, u.page_start, u.page_end, splittable=False))
            start = lo
        return out

    def _overlap_tail(self, units: list[Unit]) -> list[Unit]:
        if self.overlap_tokens <= 0 or not units:
            return []
        sentences = [Unit(s, _refs_in(s), u.pid, u.page_start, u.page_end, splittable=False)
                     for u in units for s in split_sentences(u.text)]
        tail: list[Unit] = []
        total = 0
        for s in reversed(sentences):
            n = self.tokenizer.count(s.text)
            if total + n > self.overlap_tokens:
                break
            tail.insert(0, s)
            total += n
        if not tail and sentences:  # last sentence alone is longer than the overlap: take its word tail
            last = sentences[-1]
            words = last.text.split()
            k = len(words)
            while k > 0 and self.tokenizer.count(" ".join(words[k - 1:])) <= self.overlap_tokens:
                k -= 1
            piece = " ".join(words[k:])
            if piece:
                tail = [Unit(piece, _refs_in(piece), last.pid, last.page_start, last.page_end, splittable=False)]
        return tail

    # ---- main ----------------------------------------------------------------
    def chunk(self, parsed: ParsedDecision, b_number: str, outcome: str | None, agency: str | None) -> list[dict]:
        self.footnotes = parsed.footnotes
        groups: list[tuple[str, str | None, list[tuple[int, Paragraph]]]] = []
        for pid, p in enumerate(parsed.paragraphs):
            if groups and groups[-1][0] == p.section and groups[-1][1] == p.subsection:
                groups[-1][2].append((pid, p))
            else:
                groups.append((p.section, p.subsection, [(pid, p)]))

        chunks: list[dict] = []
        for section, sub, paras in groups:
            prefix = self.prefix(b_number, outcome, agency, section, sub)
            current: list[Unit] = []
            fresh = 0  # units in `current` that are not overlap carried from the previous chunk

            def emit() -> None:
                nonlocal current, fresh
                if fresh == 0:
                    return
                ctx = self.render(prefix, current, truncate=True)
                pages_s = [u.page_start for u in current if u.page_start]
                pages_e = [u.page_end for u in current if u.page_end]
                chunks.append({
                    "section": section,
                    "subsection_title": sub,
                    "chunk_index": len(chunks),
                    "page_start": min(pages_s) if pages_s else None,
                    "page_end": max(pages_e) if pages_e else None,
                    "text": self.body(current),
                    "contextualized_text": ctx,
                    "footnotes": [{"n": n, "text": self.footnotes[n]} for n in self._refs(current)],
                    "token_count": self.tokenizer.count(ctx),
                })
                current, fresh = self._overlap_tail(current), 0

            queue: deque[Unit] = deque(
                Unit(p.text, p.footnote_refs or _refs_in(p.text), pid, p.page_start, p.page_end) for pid, p in paras
            )
            while queue:
                u = queue.popleft()
                if self.fits(prefix, current + [u]):
                    current.append(u)
                    fresh += 1
                elif fresh > 0:
                    emit()  # current becomes the overlap tail; retry u against it
                    queue.appendleft(u)
                elif parts := self._split(u, prefix):
                    queue.extendleft(reversed(parts))
                elif current:
                    current = []  # an atomic unit does not fit after the overlap: drop the overlap
                    queue.appendleft(u)
                else:
                    current, fresh = [u], 1  # atomic unit alone; its footnotes get truncated on render
            emit()
        return chunks
