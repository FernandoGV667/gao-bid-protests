from __future__ import annotations

import datetime as dt
from pathlib import Path

import httpx
import pymupdf
import pytest

from gao_protests.config import Settings
from gao_protests.db import Repo
from gao_protests.http import Fetcher
from gao_protests.tokens import RegexTokenizer

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixtures() -> Path:
    return FIX


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings(data_dir=tmp_path / "data", db_url=None, contact="")
    s.min_delay_s, s.jitter_min_s, s.jitter_max_s = 5.5, 5.0, 15.0
    s.ensure_dirs()
    return s


@pytest.fixture
def repo(settings: Settings) -> Repo:
    return Repo(settings.database_url)


@pytest.fixture
def tokenizer() -> RegexTokenizer:
    return RegexTokenizer()


class FakeClock:
    def __init__(self, start: dt.datetime):
        self.t = start
        self.sleeps: list[float] = []

    def now(self) -> dt.datetime:
        return self.t

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.t += dt.timedelta(seconds=secs)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(dt.datetime(2026, 12, 10, 12, 0, 0))


class FakeSite:
    """In-memory www.gao.gov: path -> (status, body, headers). Records every request."""

    def __init__(self):
        self.routes: dict[str, tuple[int, bytes, dict]] = {}
        self.calls: list[str] = []

    def set(self, path: str, body: str | bytes, status: int = 200, headers: dict | None = None,
            ctype: str = "text/html; charset=utf-8") -> None:
        data = body.encode() if isinstance(body, str) else body
        self.routes[path] = (status, data, {"content-type": ctype, **(headers or {})})

    def handler(self, request: httpx.Request) -> httpx.Response:
        key = request.url.raw_path.decode()
        self.calls.append(key)
        status, body, headers = self.routes.get(key, (404, b"not found", {"content-type": "text/html"}))
        inm = request.headers.get("If-None-Match")
        if inm and headers.get("ETag") == inm:
            return httpx.Response(304, headers=headers)
        return httpx.Response(status, content=body, headers=headers)


@pytest.fixture
def site(fixtures: Path) -> FakeSite:
    s = FakeSite()
    s.set("/robots.txt", (fixtures / "robots.txt").read_text(), ctype="text/plain")
    return s


@pytest.fixture
def make_fetcher(settings, repo, clock, site):
    def _make(**kw) -> Fetcher:
        return Fetcher(settings, repo, transport=httpx.MockTransport(site.handler), sleep=clock.sleep,
                       now=clock.now, **kw)
    return _make


# ---------------------------------------------------------------------------
# Synthetic decision PDF (Word-like layout): 12pt body, running header/footer,
# 9pt footnotes under a short separator rule, superscript refs, a multi-line footnote
# that continues onto the next page, and a body sentence that straddles the page break.
# ---------------------------------------------------------------------------
BODY_CSS = "* {font-family: serif; font-size: 12pt; line-height: 1.25;} p {margin: 0 0 10pt 0;}"
NOTE_CSS = "* {font-family: serif; font-size: 9pt; line-height: 1.15;} p {margin: 0 0 3pt 0;}"

LONG_NOTE = (
    "See Inserso Corp., B-414209, Mar. 24, 2017, at 6; 4 C.F.R. § 21.2(a)(2); FAR 33.103(f)(3). The "
    "agency argues that this ground is untimely because the protester knew its basis when it received the "
    "debriefing, but the debriefing did not disclose the evaluated prices of the awardee, so the protester "
    "could not have known of this basis earlier. We therefore consider the ground on its merits, and we "
    "note that the agency has not identified any authority holding otherwise in the context of a "
    "required debriefing under FAR 15.506(d)."
)


_SPLIT_AT = LONG_NOTE.rfind(" ", 0, 260)
NOTE2_HEAD, NOTE2_TAIL = LONG_NOTE[:_SPLIT_AT], LONG_NOTE[_SPLIT_AT + 1:]


def _page(doc, header: str, footer: str, body_html: str, notes_html: str | None, note_top: float = 600):
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 40), header, fontsize=9, fontname="helv")
    page.insert_text((280, 760), footer, fontsize=9, fontname="helv")
    page.insert_htmlbox(pymupdf.Rect(72, 72, 540, note_top - 12), body_html, css=BODY_CSS)
    if notes_html:
        page.draw_line((72, note_top - 4), (216, note_top - 4), width=0.5)
        page.insert_htmlbox(pymupdf.Rect(72, note_top, 540, 740), notes_html, css=NOTE_CSS)
    return page


def build_decision_pdf(path: Path) -> Path:
    doc = pymupdf.open()
    _page(
        doc, "B-999002", "Page 1                                B-999002",
        "<p><b>Decision</b></p><p>Matter of: Example Protester, LLC</p><p>File: B-999002</p>"
        "<p>Date: October 1, 2026</p><p>DIGEST</p>"
        "<p>Protest challenging the agency's evaluation is denied where the evaluation was reasonable.</p>"
        "<p>DECISION</p><p>Example Protester, LLC protests the award of a contract under request for "
        "quotations (RFQ) No. W912DY-26-Q-0042, issued by the Department of the Army.</p>"
        "<p>BACKGROUND</p><p>The agency issued the RFQ on March 3, 2026, under FAR subpart 8.4, and "
        "received four quotations by the closing date.<sup>1</sup> The evaluation considered technical "
        "approach, past performance, and price, and the agency documented each finding in a detailed "
        "consensus report that the contracting officer reviewed before making the source selection "
        "decision, which the record shows was issued on June 30 and explained the relative merits of "
        "each quotation in a manner that the protester now challenges as inconsistent with the stated</p>",
        "<p><sup>1</sup> The closing date was extended once, by amendment 0001, to allow vendors to address "
        "questions about the staffing table.</p>"
        "<p><sup>2</sup> " + NOTE2_HEAD + "</p>",
        note_top=560,
    )
    _page(
        doc, "B-999002", "Page 2                                B-999002",
        "<p>evaluation criteria and with the terms of the solicitation.<sup>2</sup></p><p>DISCUSSION</p>"
        "<p>The protester argues that the agency unreasonably evaluated its technical quotation. Our Office "
        "does not reevaluate quotations; rather, we review the record to determine whether the evaluation was "
        "reasonable and consistent with the solicitation's evaluation criteria. 4 C.F.R. § 21.5. Here, the "
        "record supports the agency's conclusions.<sup>3</sup></p>"
        "<p>The protest is denied.</p><p>Edda Emmanuelli Perez<br>General Counsel</p>",
        "<p>" + NOTE2_TAIL + "</p>"
        "<p><sup>3</sup> We have considered all of the protester's remaining arguments and find that none "
        "provides a basis to sustain the protest.</p>",
        note_top=560,
    )
    doc.save(path)
    doc.close()
    return path


@pytest.fixture
def decision_pdf(tmp_path: Path) -> Path:
    return build_decision_pdf(tmp_path / "B-999002.pdf")
