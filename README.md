# gao-bid-protests

A local Python CLI that politely collects **public U.S. GAO bid protest decisions** from
[www.gao.gov](https://www.gao.gov/legal/bid-protests/recent) and turns them into structured,
section-aware chunks ready for a retrieval-augmented generation (RAG) pipeline.

> **Status: working prototype with one major gap.** It downloads *new* decisions as GAO
> publishes them and parses them well. It **cannot backfill the historical archive** from gao.gov
> (see [Limitations](#limitations)), so on its own it doesn't yet produce a corpus large enough
> for most RAG use cases.

## What it does

1. **Incremental download (`incremental`)**: reads GAO's *Recent Bid Protest Decisions* page,
   fetches each new decision page and its PDF, and records them in SQLite. It re-checks
   protective-order "stub" decisions for 30 days, because the redacted public version often appears
   2–3 weeks later. It can also detect replaced PDFs (sha256) and flag them for re-parsing.
2. **Offline parsing (`parse`)**: no network access (enforced). It reads the full decision text from
   the saved HTML, with the PDF as a fallback, and:
   - splits it into sections: `HEADER_METADATA`, `DIGEST`, `BACKGROUND`, `DISCUSSION` (with
     subsection titles), `DECISION`
   - separates footnotes from the body, including multi-paragraph notes and notes that continue
     onto the next page
   - extracts **outcome** (sustained / denied / dismissed / …), **agency**, **protester**,
     **solicitation number**, and normalized **FAR / DFARS / 4 C.F.R.** citations
   - produces chunks of at most 700 tokens with an 80-token overlap. Each chunk also has a
     `contextualized_text` version with a case prefix, such as
     `[B-424763 | SUSTAINED | Department of Homeland Security | DISCUSSION > Price Evaluation]`,
     so embeddings keep their case context
   - maps every chunk to its PDF page range
3. **Bulk import (`import-bulk`)**: loads decisions you already have (HTML, PDF or JSONL) into the
   same pipeline without touching the network.
4. **Status (`status`)**: counts by pipeline state and outcome, checkpoints, the next allowed
   request time, and disk usage.

Output goes to SQLite (`data/gao.db`) and to one JSONL file per decision
(`data/chunks/<B-number>.jsonl`). Each JSONL record already includes the decision-level metadata,
so downstream ingestion needs no join. `sql/postgres_pgvector.sql` defines an equivalent PostgreSQL
schema with a `pgvector` embedding column and a `tsvector` column for hybrid search.

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/FernandoGV667/gao-bid-protests.git
cd gao-bid-protests
uv sync
uv run gao-protests setup                  # create data/ + DB, download the tiktoken encoding once
uv run gao-protests incremental --limit 3  # ~7 minutes between requests (robots.txt Crawl-delay)
uv run gao-protests parse
uv run gao-protests status
uv run pytest                              # offline test suite
```

Optionally identify yourself to GAO in the User-Agent: `export GAO_CONTACT="you@example.com"`.
Other settings (`GAO_DATA_DIR`, `GAO_DB_URL`, …) are documented in [CLAUDE.md](CLAUDE.md).

## Scraping rules (on purpose, please keep them)

- Only `https://www.gao.gov`. Requests to `epds.gao.gov` or any other host are refused before
  they're sent.
- robots.txt is honored, including its wildcard rules and its `Crawl-delay: 420` (7 minutes). The
  delay holds across separate runs because the last request time is stored in the database.
- Single worker, plain HTTP, honest User-Agent. **No headless browsers, user-agent spoofing or
  cookie lifting** to get around GAO's bot protection (Akamai). An HTTP 403 stops the run
  immediately.

At this pace the tool makes about 200 requests a day, which is enough for daily new releases.

## Limitations

- **No historical backfill from gao.gov.** robots.txt disallows every paginated listing
  (`/search?…`, `/legal/bid-protests/search?…`). The recent page shows only the 8 newest
  decisions, and there's no legal-decisions RSS feed or XML sitemap. Older decisions can only come
  from `import-bulk`.
- **The 8-item window is short.** It covers about 3–5 days of releases, so `incremental` has to run
  daily or decisions get missed. The tool warns when a gap is likely.
- **Coverage is GAO's published decisions only.** GAO doesn't publish most dismissals, such as
  those after corrective action.

## What needs to be done to improve it

Roughly in priority order:

1. **Get historical data.** This is the main blocker for a useful RAG corpus. Options:
   - Ask GAO (ProtestFinder@gao.gov / Office of General Counsel) for a bulk export, or for
     permission to page through search slowly.
   - Add a `backfill --from-list FILE` command that fetches a supplied list of decision URLs or
     B-numbers newest-first, with a resumable cursor. Individual `/products/…` pages are allowed by
     robots.txt; only the listings are blocked.
   - Find an existing public archive or dataset and load it with `import-bulk`.
   - Add an HTML-only mode that skips PDFs, which doubles throughput (the HTML has the full text).
2. **Embeddings and retrieval.** The pipeline stops at chunks. Add an `embed` step for a chosen
   model, load into Postgres + pgvector, and provide a hybrid-search query or API. Make the token
   counter match the embedding model's tokenizer; `cl100k_base` is only an approximation.
3. **Test the Postgres path for real.** The DDL is only checked statically against the SQLAlchemy
   schema. Add `psycopg`, run the suite against a live Postgres (for example in CI), and add
   migrations (Alembic) before the schema changes.
4. **Scheduling and monitoring.** Ship a launchd/cron/systemd example for the daily run, and alert
   on gap warnings, 403 stops and repeated failures.
5. **Parser robustness.** The PDF fallback has been checked against only 3 real decisions (all
   2026, Word → Acrobat PDFMaker). Older decisions likely use other layouts. Specific gaps:
   - tables are flattened to text
   - subheading detection is heuristic
   - the sentence splitter can mis-split unusual legal abbreviations
   - with several agencies in the counsel block, `agency` takes the last one
   - outcome normalization should be checked on more cases (corrective action, withdrawals,
     modified recommendations, cost claims)
6. **Continuous integration.** Add GitHub Actions running `uv run pytest` on pull requests.
7. **License.** None is chosen yet, so by default others may not reuse the code. Add one (for
   example MIT or Apache-2.0). The GAO decisions in `tests/fixtures/real/` are U.S. government works
   and in the public domain.

## Project layout

```
src/gao_protests/
  cli.py           # typer CLI: setup, incremental, parse, status, import-bulk
  pipeline.py      # orchestration for each command
  http.py          # paced single-worker client, streamed PDF downloads, 403/429 handling
  politeness.py    # host allowlist, wildcard-aware robots.txt, no-network guard
  listing.py       # /legal/bid-protests/recent parser
  detail.py        # decision page parser (metadata, highlights, PDF link, HTML body)
  parse_html.py    # HTML decision body -> blocks + footnotes
  parse_pdf.py     # PDF layout parser (fallback) + chunk-to-page mapping
  structure.py     # section/subsection assignment shared by all sources
  metadata.py      # agency, protester, solicitation, citations
  outcome.py       # outcome normalization and fallback chain
  chunker.py       # token-bounded, section-aware chunking with overlap
  db.py            # SQLAlchemy Core schema (SQLite now, Postgres-ready)
sql/postgres_pgvector.sql
tests/             # offline tests; fixtures include real GAO decisions
```

Developer notes (schema conventions, observed site markup, PDF layout facts) are in
[CLAUDE.md](CLAUDE.md).
