-- PostgreSQL + pgvector schema for gao-protests (mirrors src/gao_protests/db.py; JSON -> JSONB).
-- Usage: psql "$DATABASE_URL" -f sql/postgres_pgvector.sql
-- Then point the tool at it: GAO_DB_URL=postgresql+psycopg://user@host/db (install psycopg).
-- EMBEDDING DIMENSION: 1536 below is a placeholder - set it to your embedding model's output size.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS scrape_checkpoints (
    id                        VARCHAR(32) PRIMARY KEY,
    forward_high_water_date   DATE,
    forward_seen_b_numbers    JSONB,
    backward_low_water_date   DATE,      -- reserved: no robots-allowed backward listing on gao.gov
    backward_page_offset      INTEGER,   -- reserved
    last_run_mode             VARCHAR(32),
    last_run_at               TIMESTAMP,
    last_request_at           TIMESTAMP
);

CREATE TABLE IF NOT EXISTS gao_decisions (
    b_number             VARCHAR(64) PRIMARY KEY,
    file_numbers         JSONB,
    case_title           TEXT,
    protester            TEXT,
    agency               TEXT,
    solicitation_number  VARCHAR(128),
    far_cfr_citations    JSONB,
    decision_type        VARCHAR(32),
    decision_date        DATE,
    public_release_date  DATE,
    outcome              VARCHAR(48),
    outcome_raw          TEXT,
    highlights_summary   TEXT,
    detail_url           TEXT,
    pdf_url              TEXT,
    local_html_path      TEXT,
    local_pdf_path       TEXT,
    pdf_sha256           VARCHAR(64),
    pdf_etag             TEXT,
    pdf_last_modified    TEXT,
    ingest_status        VARCHAR(16) NOT NULL DEFAULT 'DISCOVERED'
                         CONSTRAINT ck_ingest_status
                         CHECK (ingest_status IN ('DISCOVERED','PDF_DOWNLOADED','PARSED','FAILED')),
    needs_reparse        BOOLEAN NOT NULL DEFAULT false,
    retry_count          INTEGER NOT NULL DEFAULT 0,
    error_message        TEXT,
    source               VARCHAR(64) NOT NULL DEFAULT 'gao.gov',
    discovered_at        TIMESTAMP NOT NULL,
    updated_at           TIMESTAMP NOT NULL,
    parsed_at            TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_decisions_status   ON gao_decisions (ingest_status);
CREATE INDEX IF NOT EXISTS ix_decisions_release  ON gao_decisions (public_release_date);
CREATE INDEX IF NOT EXISTS ix_decisions_outcome  ON gao_decisions (outcome, decision_date);
CREATE INDEX IF NOT EXISTS ix_decisions_cites    ON gao_decisions USING GIN (far_cfr_citations jsonb_path_ops);

CREATE TABLE IF NOT EXISTS decision_chunks (
    id                   SERIAL PRIMARY KEY,
    b_number             VARCHAR(64) NOT NULL REFERENCES gao_decisions (b_number) ON DELETE CASCADE,
    section              VARCHAR(32) NOT NULL,
    subsection_title     TEXT,
    chunk_index          INTEGER NOT NULL,
    page_start           INTEGER,
    page_end             INTEGER,
    text                 TEXT NOT NULL,
    contextualized_text  TEXT NOT NULL,
    footnotes            JSONB,
    token_count          INTEGER NOT NULL,
    -- Postgres-only columns (not in the SQLite schema):
    embedding            vector(1536),
    search_tsv           tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(contextualized_text, ''))) STORED,
    CONSTRAINT uq_chunk_order UNIQUE (b_number, chunk_index)
);
CREATE INDEX IF NOT EXISTS ix_chunks_b_number  ON decision_chunks (b_number);
CREATE INDEX IF NOT EXISTS ix_chunks_tsv       ON decision_chunks USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS ix_chunks_embedding ON decision_chunks USING hnsw (embedding vector_cosine_ops);

-- Example hybrid search (reciprocal rank fusion of vector + full-text), filtered to sustained protests:
--
-- WITH q AS (SELECT $1::vector AS emb, websearch_to_tsquery('english', $2) AS tsq),
-- vec AS (
--   SELECT c.id, row_number() OVER (ORDER BY c.embedding <=> q.emb) AS r
--   FROM decision_chunks c JOIN gao_decisions d USING (b_number), q
--   WHERE d.outcome IN ('SUSTAINED','SUSTAINED_IN_PART')
--   ORDER BY c.embedding <=> q.emb LIMIT 50),
-- fts AS (
--   SELECT c.id, row_number() OVER (ORDER BY ts_rank_cd(c.search_tsv, q.tsq) DESC) AS r
--   FROM decision_chunks c JOIN gao_decisions d USING (b_number), q
--   WHERE c.search_tsv @@ q.tsq AND d.outcome IN ('SUSTAINED','SUSTAINED_IN_PART')
--   ORDER BY ts_rank_cd(c.search_tsv, q.tsq) DESC LIMIT 50)
-- SELECT c.b_number, c.section, c.subsection_title, c.page_start, c.text,
--        coalesce(1.0/(60+vec.r),0) + coalesce(1.0/(60+fts.r),0) AS score
-- FROM decision_chunks c LEFT JOIN vec ON vec.id = c.id LEFT JOIN fts ON fts.id = c.id
-- WHERE vec.id IS NOT NULL OR fts.id IS NOT NULL
-- ORDER BY score DESC LIMIT 10;
