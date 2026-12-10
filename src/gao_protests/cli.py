"""CLI: gao-protests {setup, incremental, parse, status, import-bulk}."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

import typer

from . import pipeline
from .config import Settings
from .db import Repo
from .http import Fetcher, ScrapeStop
from .politeness import ComplianceError
from .tokens import load_tokenizer, tiktoken_cache_dir

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Polite, incremental GAO bid protest scraper + section-aware RAG chunker.")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _ctx() -> tuple[Settings, Repo]:
    s = Settings()
    s.ensure_dirs()
    return s, Repo(s.database_url)


def _print(obj) -> None:
    typer.echo(json.dumps(obj, indent=2, default=str))


@app.command()
def setup(verbose: bool = False) -> None:
    """Create data dirs + DB and download the tiktoken encoding (the only non-gao.gov download)."""
    _setup_logging(verbose)
    s, _ = _ctx()
    cache = tiktoken_cache_dir(s.data_dir)
    cache.mkdir(parents=True, exist_ok=True)
    from .tokens import TiktokenTokenizer

    TiktokenTokenizer(cache, allow_download=True).count("warm-up")
    typer.echo(f"Ready: db={s.database_url} tokenizer cache={cache}")


@app.command()
def incremental(
    limit: Optional[int] = typer.Option(None, help="Max NEW decisions to process this run."),
    recheck_pdfs: bool = typer.Option(False, help="Also conditionally re-download PDFs released in the last 30 days."),
    verbose: bool = False,
) -> None:
    """Fetch new releases from /legal/bid-protests/recent (+30-day redaction re-polls). Network, paced by robots."""
    _setup_logging(verbose)
    s, repo = _ctx()
    f = Fetcher(s, repo)
    try:
        report = pipeline.incremental(s, repo, f, limit=limit, recheck_pdfs=recheck_pdfs)
        _print(report.__dict__)
    except ScrapeStop as e:
        typer.echo(f"STOPPED: {e}", err=True)
        raise typer.Exit(e.exit_code)
    except ComplianceError as e:
        typer.echo(f"REFUSED: {e}", err=True)
        raise typer.Exit(5)
    finally:
        f.close()


@app.command()
def parse(limit: Optional[int] = typer.Option(None), verbose: bool = False) -> None:
    """Parse downloaded decisions into section-aware chunks. Offline (network is blocked)."""
    _setup_logging(verbose)
    s, repo = _ctx()
    tok = load_tokenizer(s.data_dir)
    _print(pipeline.parse(s, repo, tok, limit=limit))


@app.command()
def status() -> None:
    """Counts by status/outcome, checkpoints, next allowed request time, disk usage."""
    s, repo = _ctx()
    _print(pipeline.status(s, repo))


@app.command("import-bulk")
def import_bulk(
    path: Path = typer.Argument(..., exists=True, help="File or directory of .html/.pdf/.jsonl"),
    fmt: str = typer.Option("auto", "--format", help="auto|html|pdf|jsonl"),
    label: str = typer.Option("bulk", help="Stored as source='import:<label>'"),
    overwrite: bool = typer.Option(False, help="Overwrite existing rows (default: only fill empty fields)"),
    and_parse: bool = typer.Option(False, "--parse", help="Run parse afterwards"),
    verbose: bool = False,
) -> None:
    """Ingest local HTML/PDF/JSONL decisions from external archives. Offline; never touches the checkpoint."""
    _setup_logging(verbose)
    s, repo = _ctx()
    rep = pipeline.import_bulk(s, repo, path, fmt=fmt, label=label, overwrite=overwrite)
    _print(rep.__dict__)
    if and_parse:
        _print(pipeline.parse(s, repo, load_tokenizer(s.data_dir)))


if __name__ == "__main__":  # pragma: no cover
    app()
