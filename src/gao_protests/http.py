"""Single-worker HTTP client: allowlist + robots check, crawl-delay pacing persisted in the DB,
streamed downloads with sha256, and clean stops on 403/429."""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from .config import BASE_URL, ROBOTS_PATH, Settings
from .db import Repo, utcnow
from .politeness import ComplianceError, Robots, check_host

log = logging.getLogger(__name__)


class ScrapeStop(RuntimeError):
    exit_code = 2


class Blocked(ScrapeStop):
    """403 from the edge (Akamai). Retrying only prolongs the block, so stop immediately."""

    exit_code = 3


class RateLimited(ScrapeStop):
    exit_code = 4


@dataclass
class Download:
    status: int
    sha256: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    bytes: int = 0
    location: str | None = None
    retry_after: str | None = None


class Fetcher:
    def __init__(
        self,
        settings: Settings,
        repo: Repo,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = utcnow,
        rng: random.Random | None = None,
    ):
        self.s = settings
        self.repo = repo
        self.sleep = sleep
        self.now = now
        self.rng = rng or random.Random()
        self.requests_made = 0
        self.client = httpx.Client(
            transport=transport,
            headers={"User-Agent": settings.user_agent, "Accept-Language": "en-US,en;q=0.8"},
            timeout=settings.timeout_s,
            follow_redirects=False,
        )
        self.robots: Robots | None = None

    def close(self) -> None:
        self.client.close()

    # ---- robots + pacing -----------------------------------------------------
    def load_robots(self) -> Robots:
        cache = self.s.robots_cache
        fresh = cache.exists() and (time.time() - cache.stat().st_mtime) < self.s.robots_cache_hours * 3600
        if fresh:
            text = cache.read_text()
        else:
            resp = self._request("GET", BASE_URL + ROBOTS_PATH, check_robots=False)
            if resp.status_code != 200:
                raise ScrapeStop(f"robots.txt returned HTTP {resp.status_code}; refusing to crawl blind")
            text = resp.text
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(text)
        self.robots = Robots(text)
        log.info("robots.txt loaded; crawl-delay=%s", self.robots.crawl_delay)
        return self.robots

    def delay_seconds(self) -> float:
        base = max(self.s.min_delay_s, (self.robots.crawl_delay if self.robots else None) or 0.0)
        return base + self.rng.uniform(self.s.jitter_min_s, self.s.jitter_max_s)

    def next_allowed_at(self) -> dt.datetime | None:
        last = self.repo.checkpoint()["last_request_at"]
        if last is None:
            return None
        base = max(self.s.min_delay_s, (self.robots.crawl_delay if self.robots else None) or 0.0)
        return last + dt.timedelta(seconds=base)

    def _pace(self) -> None:
        last = self.repo.checkpoint()["last_request_at"]
        if last is not None:
            wait = self.delay_seconds() - (self.now() - last).total_seconds()
            if wait > 0:
                log.info("pacing: sleeping %.0fs before next request", wait)
                self.sleep(wait)
        # Record before sending so a crash mid-request still counts toward the delay.
        self.repo.update_checkpoint(last_request_at=self.now())

    # ---- requests ------------------------------------------------------------
    def _guard(self, url: str, check_robots: bool) -> None:
        check_host(url)
        if check_robots:
            if self.robots is None:
                self.load_robots()
            assert self.robots is not None
            if not self.robots.allowed(url):
                raise ComplianceError(f"robots.txt disallows {url}")

    def _request(self, method: str, url: str, check_robots: bool = True, headers: dict | None = None,
                 stream_to: Path | None = None) -> httpx.Response | Download:
        self._guard(url, check_robots)
        retries_429 = retries_5xx = redirects = 0
        while True:
            self._pace()
            self.requests_made += 1
            log.info("%s %s", method, url)
            if stream_to is not None:
                result = self._stream(url, headers or {}, stream_to)
                status, resp = result.status, None
                location, retry_hdr = result.location, result.retry_after
            else:
                resp = self.client.request(method, url, headers=headers)
                status = resp.status_code
                location, retry_hdr = resp.headers.get("Location"), resp.headers.get("Retry-After")
            if status == 403:
                raise Blocked(f"HTTP 403 for {url} - stopping; the edge is blocking us, do not retry soon")
            if status == 429:
                if retries_429 >= self.s.max_429_retries:
                    raise RateLimited(f"HTTP 429 persisted for {url}")
                retry_after = (retry_hdr or "").strip()
                wait = float(retry_after) if retry_after.isdigit() else self.s.backoff_base_s * 2**retries_429
                log.warning("429 - backing off %.0fs", wait)
                self.sleep(wait)
                retries_429 += 1
                continue
            if 500 <= status < 600 and retries_5xx < 2:
                wait = 60.0 * 2**retries_5xx
                log.warning("HTTP %s - retrying in %.0fs", status, wait)
                self.sleep(wait)
                retries_5xx += 1
                continue
            if 300 <= status < 400 and status != 304:
                redirects += 1
                if not location or redirects > 5:
                    raise ScrapeStop(f"Bad redirect chain at {url}")
                # Follow only same-host redirects, re-checked against the allowlist and robots.
                url = str(httpx.URL(url).join(location))
                self._guard(url, check_robots)
                continue
            return resp if resp is not None else result

    def get(self, url: str, headers: dict | None = None) -> httpx.Response:
        resp = self._request("GET", url, headers=headers)
        assert isinstance(resp, httpx.Response)
        return resp

    def download(self, url: str, dest: Path, etag: str | None = None, last_modified: str | None = None) -> Download:
        headers = {"Accept": "application/pdf"}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        result = self._request("GET", url, headers=headers, stream_to=dest)
        assert isinstance(result, Download)
        return result

    def _stream(self, url: str, headers: dict, dest: Path) -> Download:
        with self.client.stream("GET", url, headers=headers) as resp:
            if resp.status_code != 200:
                resp.read()
                return Download(
                    status=resp.status_code,
                    location=resp.headers.get("Location"),
                    retry_after=resp.headers.get("Retry-After"),
                )
            ctype = resp.headers.get("content-type", "")
            if "pdf" not in ctype and "octet-stream" not in ctype:
                resp.read()
                raise ScrapeStop(f"Expected a PDF from {url}, got content-type {ctype!r}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_suffix(dest.suffix + ".part")
            h = hashlib.sha256()
            size = 0
            with part.open("wb") as fh:
                for block in resp.iter_bytes(64 * 1024):
                    fh.write(block)
                    h.update(block)
                    size += len(block)
            os.replace(part, dest)
            return Download(200, h.hexdigest(), resp.headers.get("ETag"), resp.headers.get("Last-Modified"), size)
