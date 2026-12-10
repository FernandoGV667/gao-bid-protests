# gao-protests

Local CLI that incrementally collects **public** GAO bid protest decisions from www.gao.gov and turns
them into section-aware, token-bounded chunks for RAG. Python 3.12+, managed with `uv`.

## Commands
```bash
uv sync                                   # install
uv run gao-protests setup                 # create data/ + DB, download tiktoken cl100k_base (one time)
uv run gao-protests incremental --limit 3 # network: new releases + 30-day redaction re-polls
uv run gao-protests incremental --recheck-pdfs   # also conditional re-download of recent PDFs (sha256 diff -> re-parse)
uv run gao-protests parse --limit 3       # offline: HTML/PDF -> chunks (DB + data/chunks/<B>.jsonl)
uv run gao-protests status                # counts, checkpoints, next allowed request time, disk usage
uv run gao-protests import-bulk PATH [--format auto|html|pdf|jsonl] [--label NAME] [--overwrite] [--parse]
uv run pytest                             # offline test suite
```
Exit codes: 0 ok, 2 stop (bad listing/robots), 3 HTTP 403 (edge block), 4 persistent 429, 5 refused by guardrail.
Env: `GAO_DATA_DIR` (default `data`), `GAO_DB_URL` (default SQLite `data/gao.db`), `GAO_CONTACT` (appended to
User-Agent; blank by default), `GAO_MIN_DELAY_S`, `GAO_JITTER_MIN_S`/`GAO_JITTER_MAX_S`, `GAO_TOKENIZER=regex`.

## Scraping guardrails (do not weaken)
- Only `https://www.gao.gov`; any `epds.gao.gov` / other host raises `ComplianceError` before sending.
- robots.txt is fetched each run (24h cache in `data/robots.txt`) and checked for every URL with a
  wildcard-aware matcher (`politeness.Robots`; stdlib robotparser mis-handles `search?*`).
- Pacing: `max(robots Crawl-delay, GAO_MIN_DELAY_S) + 5–15s jitter` between ALL requests. gao.gov
  publishes `Crawl-delay: 420`. `last_request_at` is persisted, so separate CLI runs honor it too.
- Single worker, plain `httpx`, descriptive User-Agent. **No Playwright, no browser impersonation, no
  cookie lifting, no UA spoofing.** gao.gov's Akamai edge blocks by request rate (403 "Access Denied");
  on 403 we stop immediately (exit 3). 429: honor Retry-After / backoff 15→30 min, max 2 retries.
- `parse` and `import-bulk` run inside `politeness.no_network()` — sockets raise.

## Site facts (verified 2026-12-10)
- `/legal/bid-protests/recent` = fixed 8 newest releases; `?page=N` is ignored; no RSS, no XML sitemap.
- All paginated listings (`/search?…`, `/legal/bid-protests/search?…`) are robots-disallowed ⇒ **no
  backward backfill from gao.gov**. Older decisions come only via `import-bulk`. Run incremental daily;
  a gap warning prints if the listing window no longer reaches the high-water mark.
- Listing item: `.product-teaser-home-date` ("Dec 04", release date, no year), `h3 a` → `/products/b-…`,
  `.product-teaser-home-status` ("We sustain the protest."), `.product-teaser-home-product-number`.
- Product page: header has file numbers + **decision date**; `.field--name-product-highlights-custom`;
  PDF at `.field--name-field-full-reports a[href^="/assets/"]`; **full decision HTML** in
  `.field--name-field-html-block .field__item` (`p.matterOf`, `p.file`, `p.date:`, counsel `<br>` block,
  `<strong>DIGEST/DECISION</strong>`, plain all-caps headings, refs `<a href="#_ftnN">[N]</a>`, notes
  `<div id="ftnN">` after `<hr>`).
- Outcome is never a structured field: listing status → Highlights tail → closing lines → digest.

## Data model (SQLAlchemy Core, `src/gao_protests/db.py`)
- Portable types only; every JSON column is `JsonType = JSON().with_variant(JSONB(), "postgresql")`.
  Dates are `Date`, timestamps naive UTC. Upserts are select-then-write in one transaction (no ON CONFLICT).
- `scrape_checkpoints` (single row `id='default'`): `forward_high_water_date` is a **public release
  date** (redacted decisions release weeks after their decision date), `forward_seen_b_numbers` for
  same-day ties, `last_request_at` for pacing. `backward_*` columns are reserved/unused.
- `gao_decisions` PK `b_number` = first file number incl. suffix (`B-424705.2`); all numbers in
  `file_numbers`. `ingest_status`: DISCOVERED → PDF_DOWNLOADED (source doc(s) on disk, ready to parse;
  also set for HTML-only/imported rows) → PARSED; FAILED after 3 attempts (`retry_count`). `needs_reparse`
  set when a re-downloaded PDF's sha256 changes or an import overwrites. `source` = `gao.gov` | `import:<label>`.
- `decision_chunks`: unique (`b_number`, `chunk_index`); re-parse deletes + reinserts per decision.
- Files: `data/html/<YYYY>/<B>.html` (raw product page, or `.txt` for text imports),
  `data/pdfs/<YYYY>/<B>.pdf` (streamed to `.part`, sha256 while streaming, atomic rename),
  `data/chunks/<B>.jsonl` (chunk fields + denormalized parent metadata).
- Postgres: `sql/postgres_pgvector.sql` (JSONB, `vector(1536)` placeholder dim, generated `tsvector`,
  HNSW + GIN indexes, hybrid-search example). Keep it in sync with `db.py` (a test checks column names).

## Parsing / chunking
- Front-ends produce `structure.Block`s: `parse_html` (primary), `parse_pdf` (fallback + page mapping),
  `structure.text_to_blocks` (JSONL text). `structure.assign_sections` → HEADER_METADATA, DIGEST,
  BACKGROUND (DECISION intro + BACKGROUND), DISCUSSION (+ `subsection_title`), DECISION
  (RECOMMENDATION/CONCLUSION, closing line, signature).
- PDF layout (real GAO PDFs = Word → Acrobat PDFMaker, verified 2026-12-10 on 3 decisions, see
  `tests/test_real_gao.py`): footnotes use the SAME 12pt Arial as the body, so the separator decides —
  the lowest ~144pt rule starting at the left text margin (table cell borders are short rules too, but
  start elsewhere). Without a rule: trailing small-font run. Note numbers are 8pt at line start; body refs
  are 8pt superscripts → `[N]`. Word's "(continued)" notices are dropped. A page is ONE text block;
  paragraphs = vertical gaps (blank lines); bold all-caps lines (DIGEST/DECISION) are their own paragraph.
  Running footer "Page N   B-xxxxxx" is stripped.
- Chunks: ≤700 tokens (tiktoken cl100k) with 80-token overlap, measured on the whole
  `contextualized_text` = `[B | OUTCOME | Agency | Section > Subsection]` + body + `Footnotes:`. Footnotes
  are truncated only inside `contextualized_text`; the `footnotes` column keeps full `{"n","text"}`.
- Metadata (`metadata.py`): agency (counsel "for the agency" line, else "issued by"), protester,
  solicitation number, citations normalized to `FAR x`, `DFARS x`, `4 C.F.R. § x` (48 C.F.R. mapped by part).

## Conventions
- Tests are offline; fixtures in `tests/fixtures/`, synthetic PDFs built in `tests/conftest.py`.
- Never commit `data/`. Don't add network calls to `parse`/`import-bulk`.
