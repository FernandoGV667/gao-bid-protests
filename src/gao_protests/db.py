"""SQLAlchemy Core schema + small repository layer.

Conventions (keep these so a PostgreSQL move is a URL change):
- Core only, no ORM; portable column types; JSON columns use JsonType (JSONB on Postgres).
- Dates are sa.Date, timestamps are naive UTC sa.DateTime.
- Upserts are select-then-insert/update inside one transaction (no dialect-specific ON CONFLICT).
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Iterable

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

JsonType = sa.JSON().with_variant(JSONB(), "postgresql")

STATUSES = ("DISCOVERED", "PDF_DOWNLOADED", "PARSED", "FAILED")
CHECKPOINT_ID = "default"

metadata = sa.MetaData()

scrape_checkpoints = sa.Table(
    "scrape_checkpoints",
    metadata,
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("forward_high_water_date", sa.Date),
    sa.Column("forward_seen_b_numbers", JsonType),  # b_numbers already seen ON the high-water date
    # Reserved: gao.gov exposes no robots-allowed backward listing (see CLAUDE.md).
    sa.Column("backward_low_water_date", sa.Date),
    sa.Column("backward_page_offset", sa.Integer),
    sa.Column("last_run_mode", sa.String(32)),
    sa.Column("last_run_at", sa.DateTime),
    sa.Column("last_request_at", sa.DateTime),
)

gao_decisions = sa.Table(
    "gao_decisions",
    metadata,
    sa.Column("b_number", sa.String(64), primary_key=True),
    sa.Column("file_numbers", JsonType),
    sa.Column("case_title", sa.Text),
    sa.Column("protester", sa.Text),
    sa.Column("agency", sa.Text),
    sa.Column("solicitation_number", sa.String(128)),
    sa.Column("far_cfr_citations", JsonType),
    sa.Column("decision_type", sa.String(32)),
    sa.Column("decision_date", sa.Date),
    sa.Column("public_release_date", sa.Date),
    sa.Column("outcome", sa.String(48)),
    sa.Column("outcome_raw", sa.Text),
    sa.Column("highlights_summary", sa.Text),
    sa.Column("detail_url", sa.Text),
    sa.Column("pdf_url", sa.Text),
    sa.Column("local_html_path", sa.Text),
    sa.Column("local_pdf_path", sa.Text),
    sa.Column("pdf_sha256", sa.String(64)),
    sa.Column("pdf_etag", sa.Text),
    sa.Column("pdf_last_modified", sa.Text),
    sa.Column("ingest_status", sa.String(16), nullable=False, server_default="DISCOVERED"),
    sa.Column("needs_reparse", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("retry_count", sa.Integer, nullable=False, server_default="0"),
    sa.Column("error_message", sa.Text),
    sa.Column("source", sa.String(64), nullable=False, server_default="gao.gov"),
    sa.Column("discovered_at", sa.DateTime, nullable=False),
    sa.Column("updated_at", sa.DateTime, nullable=False),
    sa.Column("parsed_at", sa.DateTime),
    sa.CheckConstraint(
        "ingest_status IN ('DISCOVERED','PDF_DOWNLOADED','PARSED','FAILED')", name="ck_ingest_status"
    ),
)
sa.Index("ix_decisions_status", gao_decisions.c.ingest_status)
sa.Index("ix_decisions_release", gao_decisions.c.public_release_date)

decision_chunks = sa.Table(
    "decision_chunks",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("b_number", sa.String(64), sa.ForeignKey("gao_decisions.b_number", ondelete="CASCADE"), nullable=False),
    sa.Column("section", sa.String(32), nullable=False),
    sa.Column("subsection_title", sa.Text),
    sa.Column("chunk_index", sa.Integer, nullable=False),
    sa.Column("page_start", sa.Integer),
    sa.Column("page_end", sa.Integer),
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("contextualized_text", sa.Text, nullable=False),
    sa.Column("footnotes", JsonType),
    sa.Column("token_count", sa.Integer, nullable=False),
    sa.UniqueConstraint("b_number", "chunk_index", name="uq_chunk_order"),
)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


class Repo:
    def __init__(self, url: str):
        self.engine = sa.create_engine(url, future=True)
        if self.engine.dialect.name == "sqlite":

            @sa.event.listens_for(self.engine, "connect")
            def _fk_on(dbapi_conn, _):  # pragma: no cover - trivial
                dbapi_conn.execute("PRAGMA foreign_keys=ON")

        metadata.create_all(self.engine)

    # ---- checkpoints -------------------------------------------------------
    def checkpoint(self) -> dict[str, Any]:
        with self.engine.begin() as c:
            row = c.execute(sa.select(scrape_checkpoints).where(scrape_checkpoints.c.id == CHECKPOINT_ID)).mappings().first()
            if row is None:
                c.execute(scrape_checkpoints.insert().values(id=CHECKPOINT_ID, forward_seen_b_numbers=[]))
                row = c.execute(sa.select(scrape_checkpoints).where(scrape_checkpoints.c.id == CHECKPOINT_ID)).mappings().first()
            return dict(row)

    def update_checkpoint(self, **fields: Any) -> None:
        self.checkpoint()
        with self.engine.begin() as c:
            c.execute(scrape_checkpoints.update().where(scrape_checkpoints.c.id == CHECKPOINT_ID).values(**fields))

    def advance_forward(self, release_date: dt.date, b_number: str) -> None:
        """Move the forward high-water mark; remember b_numbers seen on the HWM day (same-day ties)."""
        cp = self.checkpoint()
        hwm = cp["forward_high_water_date"]
        seen = list(cp["forward_seen_b_numbers"] or [])
        if hwm is None or release_date > hwm:
            self.update_checkpoint(forward_high_water_date=release_date, forward_seen_b_numbers=[b_number])
        elif release_date == hwm and b_number not in seen:
            self.update_checkpoint(forward_seen_b_numbers=seen + [b_number])

    # ---- decisions ---------------------------------------------------------
    def get(self, b_number: str) -> dict[str, Any] | None:
        with self.engine.begin() as c:
            row = c.execute(sa.select(gao_decisions).where(gao_decisions.c.b_number == b_number)).mappings().first()
            return dict(row) if row else None

    def upsert(self, b_number: str, overwrite: bool = True, **fields: Any) -> bool:
        """Insert or update. With overwrite=False only NULL columns are filled. Returns True if inserted."""
        now = utcnow()
        with self.engine.begin() as c:
            row = c.execute(sa.select(gao_decisions).where(gao_decisions.c.b_number == b_number)).mappings().first()
            if row is None:
                c.execute(gao_decisions.insert().values(b_number=b_number, discovered_at=now, updated_at=now, **fields))
                return True
            if not overwrite:
                fields = {k: v for k, v in fields.items() if row.get(k) is None}
            if fields:
                c.execute(
                    gao_decisions.update().where(gao_decisions.c.b_number == b_number).values(updated_at=now, **fields)
                )
            return False

    def update(self, b_number: str, **fields: Any) -> None:
        with self.engine.begin() as c:
            c.execute(
                gao_decisions.update().where(gao_decisions.c.b_number == b_number).values(updated_at=utcnow(), **fields)
            )

    def record_failure(self, b_number: str, error: str, max_attempts: int) -> str:
        row = self.get(b_number)
        retries = (row["retry_count"] if row else 0) + 1
        status = "FAILED" if retries >= max_attempts else (row["ingest_status"] if row else "DISCOVERED")
        if status == "PARSED":
            status = "FAILED"
        self.update(b_number, retry_count=retries, error_message=error[:2000], ingest_status=status)
        return status

    def for_parse(self, limit: int | None) -> list[dict[str, Any]]:
        d = gao_decisions.c
        q = (
            sa.select(gao_decisions)
            .where(sa.or_(d.ingest_status == "PDF_DOWNLOADED", d.needs_reparse == sa.true()))
            .where(sa.or_(d.local_html_path.is_not(None), d.local_pdf_path.is_not(None)))
            .order_by(d.public_release_date.desc().nulls_last(), d.b_number)
        )
        if limit:
            q = q.limit(limit)
        with self.engine.begin() as c:
            return [dict(r) for r in c.execute(q).mappings()]

    def for_recheck(self, today: dt.date, days: int, limit: int) -> list[dict[str, Any]]:
        """DISCOVERED/FAILED rows inside the redaction window that still lack a PDF."""
        d = gao_decisions.c
        cutoff = today - dt.timedelta(days=days)
        cutoff_ts = dt.datetime.combine(cutoff, dt.time())
        q = (
            sa.select(gao_decisions)
            .where(d.ingest_status.in_(("DISCOVERED", "FAILED")))
            .where(d.local_pdf_path.is_(None))
            .where(d.source == "gao.gov")
            .where(
                sa.or_(
                    d.public_release_date >= cutoff,
                    sa.and_(d.public_release_date.is_(None), d.discovered_at >= cutoff_ts),
                )
            )
            .order_by(d.public_release_date.desc().nulls_last())
            .limit(limit)
        )
        with self.engine.begin() as c:
            return [dict(r) for r in c.execute(q).mappings()]

    # ---- chunks ------------------------------------------------------------
    def replace_chunks(self, b_number: str, chunks: Iterable[dict[str, Any]]) -> int:
        rows = [dict(ch, b_number=b_number) for ch in chunks]
        with self.engine.begin() as c:
            c.execute(decision_chunks.delete().where(decision_chunks.c.b_number == b_number))
            if rows:
                c.execute(decision_chunks.insert(), rows)
        return len(rows)

    def chunks(self, b_number: str) -> list[dict[str, Any]]:
        with self.engine.begin() as c:
            q = sa.select(decision_chunks).where(decision_chunks.c.b_number == b_number).order_by(decision_chunks.c.chunk_index)
            return [dict(r) for r in c.execute(q).mappings()]

    # ---- status ------------------------------------------------------------
    def counts_by(self, column: str) -> dict[str, int]:
        col = gao_decisions.c[column]
        with self.engine.begin() as c:
            return {str(k): v for k, v in c.execute(sa.select(col, sa.func.count()).group_by(col).order_by(col))}

    def chunk_count(self) -> int:
        with self.engine.begin() as c:
            return c.execute(sa.select(sa.func.count()).select_from(decision_chunks)).scalar_one()
