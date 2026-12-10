"""Compliance guardrails: host allowlist, robots.txt (wildcard-aware), crawl-delay pacing, no-network guard."""

from __future__ import annotations

import contextlib
import re
import socket
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .config import ALLOWED_HOST

UA_TOKEN = "gao-protest-rag"


class ComplianceError(RuntimeError):
    """A request was refused before it was sent (wrong host, robots-disallowed, network forbidden)."""


def check_host(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if "epds" in host:
        raise ComplianceError(f"Requests to EPDS are forbidden: {url}")
    if parts.scheme != "https" or host != ALLOWED_HOST:
        raise ComplianceError(f"Only https://{ALLOWED_HOST} is allowed, got: {url}")


@dataclass
class _Rule:
    allow: bool
    pattern: str
    regex: re.Pattern = field(repr=False)


def _compile(pattern: str) -> re.Pattern:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    return re.compile(rx + ("$" if anchored else ""))


class Robots:
    """robots.txt parser with Google-style `*`/`$` wildcards and longest-match precedence.

    The stdlib urllib.robotparser only does literal prefix matching, which mis-handles rules like
    `Disallow: /legal/bid-protests/search?*`.
    """

    def __init__(self, text: str, agent: str = UA_TOKEN):
        groups: list[tuple[list[str], list[_Rule], float | None]] = []
        agents: list[str] = []
        rules: list[_Rule] = []
        delay: float | None = None
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, value = (s.strip() for s in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if not last_was_agent and agents:
                    groups.append((agents, rules, delay))
                    agents, rules, delay = [], [], None
                agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if key in ("allow", "disallow") and value:
                rules.append(_Rule(key == "allow", value, _compile(value)))
            elif key == "crawl-delay":
                with contextlib.suppress(ValueError):
                    delay = float(value)
        if agents:
            groups.append((agents, rules, delay))

        agent = agent.lower()
        chosen = next((g for g in groups if any(a != "*" and a in agent for a in g[0])), None)
        chosen = chosen or next((g for g in groups if "*" in g[0]), None)
        self.rules: list[_Rule] = chosen[1] if chosen else []
        self.crawl_delay: float | None = chosen[2] if chosen else None

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        best: _Rule | None = None
        for rule in self.rules:
            if rule.regex.match(path):
                if best is None or len(rule.pattern) > len(best.pattern) or (
                    len(rule.pattern) == len(best.pattern) and rule.allow
                ):
                    best = rule
        return True if best is None else best.allow


@contextlib.contextmanager
def no_network():
    """Fail loudly if anything inside the block tries to open a socket (parse / import-bulk)."""

    def _refuse(*_a, **_k):
        raise ComplianceError("Network access is forbidden in this mode")

    orig_connect, orig_create = socket.socket.connect, socket.create_connection
    socket.socket.connect = _refuse  # type: ignore[assignment]
    socket.create_connection = _refuse  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect = orig_connect  # type: ignore[assignment]
        socket.create_connection = orig_create  # type: ignore[assignment]
