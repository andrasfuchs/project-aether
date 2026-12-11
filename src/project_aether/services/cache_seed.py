"""Download the shared patent list and Gemini scores onto a fresh server.

Reviewer grades live in the database and are never part of this download.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from project_aether.core.config import get_config

_SCORING_FILE_ID = "1VfsKuPKuUrT-mbjCd-6FYblv3qRz5DSd"
_SEARCH_FILE_ID = "16CJm6EFQepnxFiB1nqzjwaiXIHk-lAT6"


@dataclass(frozen=True)
class CacheSeed:
    """One shared cache file."""

    file_id: str
    relative_path: str
    label: str
    min_bytes: int

    def path(self, data_dir: Path | None = None) -> Path:
        root = data_dir if data_dir is not None else get_config().database_path.parent
        return root / self.relative_path

    def is_present(self, data_dir: Path | None = None) -> bool:
        target = self.path(data_dir)
        return target.is_file() and target.stat().st_size >= self.min_bytes


CACHE_SEEDS: tuple[CacheSeed, ...] = (
    CacheSeed(
        file_id=_SCORING_FILE_ID,
        relative_path="scoring_cache.jsonl",
        label="Gemini scores",
        # The shared file is 45,352,783 bytes. A few megabytes is an older partial cache.
        min_bytes=45_000_000,
    ),
    CacheSeed(
        file_id=_SEARCH_FILE_ID,
        relative_path="search_cache/lens_EN_c12eac173b388568.json",
        label="Saved patent list",
        min_bytes=300_000_000,
    ),
)


def drive_download_url(file_id: str) -> str:
    """Public Google Drive download that skips the large-file confirmation page."""
    return (
        "https://drive.usercontent.google.com/download"
        f"?id={file_id}&export=download&confirm=t"
    )


def seeds_to_fetch(*, overwrite: bool, data_dir: Path | None = None) -> list[CacheSeed]:
    """Files this run should write. Existing files are included only when replacing them."""
    if overwrite:
        return list(CACHE_SEEDS)
    return [seed for seed in CACHE_SEEDS if not seed.is_present(data_dir)]


def download_cache_seeds(
    seeds: list[CacheSeed],
    *,
    data_dir: Path | None = None,
    client: httpx.Client | None = None,
    on_progress: Callable[[str, int, int | None], None] | None = None,
) -> list[Path]:
    """Stream each seed to disk. A partial file is removed when the download fails."""
    own_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=300.0))
    written: list[Path] = []
    try:
        for seed in seeds:
            written.append(
                _download_one(http, seed, data_dir=data_dir, on_progress=on_progress)
            )
    finally:
        if own_client:
            http.close()
    return written


def _download_one(
    client: httpx.Client,
    seed: CacheSeed,
    *,
    data_dir: Path | None,
    on_progress: Callable[[str, int, int | None], None] | None,
) -> Path:
    target = seed.path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    try:
        with client.stream("GET", drive_download_url(seed.file_id)) as response:
            response.raise_for_status()
            total_header = response.headers.get("content-length")
            total = int(total_header) if total_header and total_header.isdigit() else None
            received = 0
            checked_header = False
            with partial.open("wb") as handle:
                for chunk in response.iter_bytes(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    if not checked_header:
                        _reject_html(chunk)
                        checked_header = True
                    handle.write(chunk)
                    received += len(chunk)
                    if on_progress is not None:
                        on_progress(seed.label, received, total)
        if total is not None and received != total:
            raise RuntimeError(
                f"{seed.label} stopped at {received:,} of {total:,} bytes. "
                "The shared file did not come through."
            )
        if received < seed.min_bytes:
            raise RuntimeError(
                f"{seed.label} download was only {received:,} bytes. "
                "The shared file did not come through."
            )
        os.replace(partial, target)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    return target


def _reject_html(chunk: bytes) -> None:
    head = chunk.lstrip()[:32].lower()
    if head.startswith((b"<!doctype", b"<html")):
        raise RuntimeError(
            "Google Drive returned a web page instead of the cache file. "
            "Check that the shared link is still public."
        )
