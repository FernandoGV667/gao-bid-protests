"""Runtime configuration. Every value can be overridden by a GAO_* environment variable."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_URL = "https://www.gao.gov"
ALLOWED_HOST = "www.gao.gov"
RECENT_PATH = "/legal/bid-protests/recent"
ROBOTS_PATH = "/robots.txt"


def _env(name: str, default: str) -> str:
    return os.environ.get(f"GAO_{name}", default)


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "data")).resolve())
    db_url: str | None = field(default_factory=lambda: os.environ.get("GAO_DB_URL"))
    # Contact is optional and blank by default; fill it in via GAO_CONTACT.
    contact: str = field(default_factory=lambda: _env("CONTACT", ""))
    # Floor applied even if robots.txt has no Crawl-delay. robots Crawl-delay wins when larger.
    min_delay_s: float = field(default_factory=lambda: float(_env("MIN_DELAY_S", "5.5")))
    jitter_min_s: float = field(default_factory=lambda: float(_env("JITTER_MIN_S", "5")))
    jitter_max_s: float = field(default_factory=lambda: float(_env("JITTER_MAX_S", "15")))
    robots_cache_hours: float = 24.0
    recheck_days: int = 30
    recheck_limit: int = 5
    max_attempts: int = 3
    max_429_retries: int = 2
    backoff_base_s: float = 900.0  # 15 min, doubles per retry
    timeout_s: float = 60.0
    chunk_max_tokens: int = 700
    chunk_overlap_tokens: int = 80

    @property
    def user_agent(self) -> str:
        from . import __version__

        contact = f"; contact: {self.contact}" if self.contact else ""
        return f"gao-protest-rag/{__version__} (+local research tool; single worker; honors robots.txt{contact})"

    @property
    def database_url(self) -> str:
        return self.db_url or f"sqlite:///{self.data_dir / 'gao.db'}"

    @property
    def html_dir(self) -> Path:
        return self.data_dir / "html"

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "pdfs"

    @property
    def chunks_dir(self) -> Path:
        return self.data_dir / "chunks"

    @property
    def robots_cache(self) -> Path:
        return self.data_dir / "robots.txt"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.html_dir, self.pdf_dir, self.chunks_dir):
            d.mkdir(parents=True, exist_ok=True)
