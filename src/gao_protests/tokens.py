"""Token counting. Default: tiktoken cl100k_base, loaded from a local cache only (parse is offline).
Run `gao-protests setup` once to download the encoding file into data/.tiktoken."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Protocol


class Tokenizer(Protocol):
    name: str

    def count(self, text: str) -> int: ...


class TiktokenTokenizer:
    name = "tiktoken:cl100k_base"

    def __init__(self, cache_dir: Path, allow_download: bool = False):
        os.environ["TIKTOKEN_CACHE_DIR"] = str(cache_dir)
        import tiktoken

        if allow_download:  # only `gao-protests setup`
            self._enc = tiktoken.get_encoding("cl100k_base")
            return
        from .politeness import ComplianceError, no_network

        try:
            with no_network():
                self._enc = tiktoken.get_encoding("cl100k_base")
        except ComplianceError as e:
            raise RuntimeError(f"tiktoken encoding not cached in {cache_dir}; run `gao-protests setup`") from e

    def count(self, text: str) -> int:
        return len(self._enc.encode(text, disallowed_special=()))


class RegexTokenizer:
    """Deterministic offline approximation (words + punctuation). Used in tests or via GAO_TOKENIZER=regex."""

    name = "regex"
    _rx = re.compile(r"\w+|[^\w\s]")

    def count(self, text: str) -> int:
        return len(self._rx.findall(text))


def tiktoken_cache_dir(data_dir: Path) -> Path:
    return data_dir / ".tiktoken"


def load_tokenizer(data_dir: Path) -> Tokenizer:
    if os.environ.get("GAO_TOKENIZER", "tiktoken") == "regex":
        return RegexTokenizer()
    cache = tiktoken_cache_dir(data_dir)
    if not cache.exists() or not any(cache.iterdir()):
        raise RuntimeError(
            f"tiktoken cache missing at {cache}. Run `gao-protests setup` once (downloads the cl100k_base "
            "encoding), or set GAO_TOKENIZER=regex."
        )
    return TiktokenTokenizer(cache)
