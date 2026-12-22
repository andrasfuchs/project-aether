"""Download the shared patent list and Gemini scores onto a fresh server.

Reviewer grades live in the database and are never part of this download.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from project_aether.core.config import get_config

logger = logging.getLogger("ProjectAether.CacheSeed")

SHARED_FOLDER_ID = "1_zq0XgHc6s7zfMlyJFw_0qHBNAkzeudt"
_SCORING_FILE_ID = "1VfsKuPKuUrT-mbjCd-6FYblv3qRz5DSd"
_SEARCH_FILE_ID = "16CJm6EFQepnxFiB1nqzjwaiXIHk-lAT6"


@dataclass(frozen=True)
class DriveEntry:
    """One file or subfolder inside a public Google Drive folder."""

    file_id: str
    name: str
    is_folder: bool
    modified_date: str = ""


@dataclass(frozen=True)
class CacheSeed:
    """One shared cache file."""

    file_id: str
    relative_path: str
    label: str
    min_bytes: int
    modified_date: str = ""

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


def _parse_drive_modified_date(raw: str, *, today: datetime | None = None) -> str:
    """Normalize Google Drive's `embeddedfolderview` date label to `YYYY-MM-DD`."""
    text = html.unescape(raw).strip()
    if not text:
        return ""
    now = today or datetime.now(UTC)
    if re.match(r"^\d{1,2}:\d{2}\s*(AM|PM)?$", text, re.IGNORECASE):
        return now.strftime("%Y-%m-%d")
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    for fmt in ("%b %d", "%B %d"):
        try:
            parsed = datetime.strptime(f"{text} {now.year}", f"{fmt} %Y").replace(tzinfo=UTC)
            if parsed.date() > now.date():
                parsed = parsed.replace(year=now.year - 1)
            return parsed.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return text


def list_drive_folder(
    folder_id: str,
    *,
    client: httpx.Client | None = None,
) -> list[DriveEntry]:
    """List files and subfolders in a publicly shared Google Drive folder."""
    url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
    own_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=30.0)
    try:
        response = http.get(url)
        response.raise_for_status()
        body = response.text
    finally:
        if own_client:
            http.close()

    entries: list[DriveEntry] = []
    for match in re.finditer(r'id="entry-([^"]+)"(.*?)(?=id="entry-|</body>)', body, re.DOTALL):
        file_id = match.group(1)
        block = match.group(2)
        title_m = re.search(r'class="flip-entry-title">([^<]+)<', block)
        date_m = re.search(r'class="flip-entry-last-modified">\s*<div>([^<]*)</div>', block)
        href_m = re.search(r'href="([^"]+)"', block)
        if not title_m:
            continue
        name = html.unescape(title_m.group(1)).strip()
        href = href_m.group(1) if href_m else ""
        is_folder = "/folders/" in href
        modified_date = _parse_drive_modified_date(date_m.group(1)) if date_m else ""
        entries.append(
            DriveEntry(
                file_id=file_id,
                name=name,
                is_folder=is_folder,
                modified_date=modified_date,
            )
        )
    return entries


def discover_all_drive_seeds(
    *,
    folder_id: str = SHARED_FOLDER_ID,
    client: httpx.Client | None = None,
) -> dict[str, list[CacheSeed]]:
    """Discover all shared cache groups from the public Google Drive folder in one pass."""
    own_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=30.0)
    try:
        root_entries = list_drive_folder(folder_id, client=http)
        data_folder = next(
            (e for e in root_entries if e.is_folder and e.name.lower() == "data"),
            None,
        )
        if data_folder is None:
            raise RuntimeError(
                "Could not find the 'data' folder inside the shared Google Drive folder."
            )
        data_entries = list_drive_folder(data_folder.file_id, client=http)

        groups: dict[str, list[CacheSeed]] = {
            "search": [],
            "scoring": [],
            "translation": [],
            "reviews": [],
            "pdfs": [],
        }

        search_folder = next(
            (e for e in data_entries if e.is_folder and e.name.lower() == "search_cache"),
            None,
        )
        if search_folder is not None:
            search_entries = list_drive_folder(search_folder.file_id, client=http)
            groups["search"] = sorted(
                (
                    CacheSeed(
                        file_id=entry.file_id,
                        relative_path=f"search_cache/{entry.name}",
                        label=entry.name,
                        min_bytes=1,
                        modified_date=entry.modified_date,
                    )
                    for entry in search_entries
                    if not entry.is_folder and entry.name.lower().endswith(".json")
                ),
                key=lambda s: s.relative_path,
            )

        pdf_folder = next(
            (e for e in data_entries if e.is_folder and e.name.lower() == "patent_pdfs"),
            None,
        )
        if pdf_folder is not None:
            pdf_entries = list_drive_folder(pdf_folder.file_id, client=http)
            groups["pdfs"] = sorted(
                (
                    CacheSeed(
                        file_id=entry.file_id,
                        relative_path=f"patent_pdfs/{entry.name}",
                        label=entry.name,
                        min_bytes=1,
                        modified_date=entry.modified_date,
                    )
                    for entry in pdf_entries
                    if not entry.is_folder and entry.name.lower().endswith(".pdf")
                ),
                key=lambda s: s.relative_path,
            )

        for kind, filename, label in (
            ("scoring", "scoring_cache.jsonl", "Gemini scores"),
            ("translation", "translation_cache.jsonl", "Translations"),
            ("reviews", "aether_reviews.json", "Reviews"),
        ):
            match = next(
                (e for e in data_entries if not e.is_folder and e.name == filename),
                None,
            )
            if match is not None:
                groups[kind] = [
                    CacheSeed(
                        file_id=match.file_id,
                        relative_path=filename,
                        label=label,
                        min_bytes=1,
                        modified_date=match.modified_date,
                    )
                ]
        return groups
    finally:
        if own_client:
            http.close()


def discover_cache_seeds(
    kind: str,
    *,
    folder_id: str = SHARED_FOLDER_ID,
    client: httpx.Client | None = None,
) -> list[CacheSeed]:
    """Discover shared cache files from the public Google Drive folder.

    Expected layout: `<root>/data/scoring_cache.jsonl`, `<root>/data/translation_cache.jsonl`,
    `<root>/data/aether_reviews.json`, and `<root>/data/search_cache/*.json`.
    """
    groups = discover_all_drive_seeds(folder_id=folder_id, client=client)
    seeds = groups.get(kind, [])
    if kind in ("reviews", "pdfs"):
        return seeds
    if not seeds:
        expected = {
            "search": "data/search_cache/*.json",
            "scoring": "data/scoring_cache.jsonl",
            "translation": "data/translation_cache.jsonl",
        }.get(kind, kind)
        raise RuntimeError(f"Could not find '{expected}' in the shared Google Drive folder.")
    return seeds


def _load_service_account_info(raw: str) -> dict | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        return json.loads(text)
    path = Path(text)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def upload_file_to_drive(
    filename: str,
    content_bytes: bytes,
    *,
    subfolder: str | None = None,
    mime_type: str = "application/octet-stream",
    folder_id: str = SHARED_FOLDER_ID,
    client: httpx.Client | None = None,
) -> bool:
    """Upload or update a file inside `<SHARED_FOLDER_ID>/data/[subfolder]/`.

    Requires `GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON`. Returns False cleanly when unconfigured.
    """
    raw_sa = get_config().google_drive_service_account_json
    if not raw_sa:
        return False
    sa_info = _load_service_account_info(raw_sa)
    if not sa_info:
        return False

    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_info(
        sa_info,
        scopes=["https://www.googleapis.com/auth/drive"],
    )
    creds.refresh(Request())
    headers = {"Authorization": f"Bearer {creds.token}"}

    def _find_folder(http_client: httpx.Client, parent_id: str, name: str) -> str | None:
        resp = http_client.get(
            "https://www.googleapis.com/drive/v3/files",
            headers=headers,
            params={
                "q": (
                    f"'{parent_id}' in parents and name = '{name}' "
                    "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
                ),
                "fields": "files(id,name)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        resp.raise_for_status()
        files = resp.json().get("files") or []
        return files[0]["id"] if files else None

    def _create_folder(http_client: httpx.Client, parent_id: str, name: str) -> str:
        resp = http_client.post(
            "https://www.googleapis.com/drive/v3/files",
            headers={**headers, "Content-Type": "application/json"},
            params={"supportsAllDrives": "true"},
            content=json.dumps(
                {
                    "name": name,
                    "parents": [parent_id],
                    "mimeType": "application/vnd.google-apps.folder",
                }
            ),
        )
        resp.raise_for_status()
        return resp.json()["id"]

    own_client = client is None
    http = client or httpx.Client(follow_redirects=True, timeout=60.0)
    try:
        data_folder_id = _find_folder(http, folder_id, "data")
        if not data_folder_id:
            logger.warning("Drive upload skipped: 'data' folder not found under %s", folder_id)
            return False
        target_parent_id = data_folder_id
        if subfolder:
            target_parent_id = _find_folder(http, data_folder_id, subfolder) or _create_folder(
                http, data_folder_id, subfolder
            )

        existing_resp = http.get(
            "https://www.googleapis.com/drive/v3/files",
            headers=headers,
            params={
                "q": (
                    f"'{target_parent_id}' in parents and name = '{filename}' "
                    "and trashed = false"
                ),
                "fields": "files(id,name)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        existing_resp.raise_for_status()
        existing = existing_resp.json().get("files") or []

        if existing:
            file_id = existing[0]["id"]
            resp = http.patch(
                f"https://www.googleapis.com/upload/drive/v3/files/{file_id}",
                headers={**headers, "Content-Type": mime_type},
                params={"uploadType": "media", "supportsAllDrives": "true"},
                content=content_bytes,
            )
            resp.raise_for_status()
        else:
            boundary = "aether_drive_upload_boundary"
            meta = json.dumps(
                {
                    "name": filename,
                    "parents": [target_parent_id],
                    "mimeType": mime_type,
                }
            ).encode()
            body = (
                f"--{boundary}\r\n"
                "Content-Type: application/json; charset=UTF-8\r\n\r\n"
            ).encode() + meta + (
                f"\r\n--{boundary}\r\n"
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode() + content_bytes + f"\r\n--{boundary}--\r\n".encode()
            resp = http.post(
                "https://www.googleapis.com/upload/drive/v3/files",
                headers={
                    **headers,
                    "Content-Type": f"multipart/related; boundary={boundary}",
                },
                params={"uploadType": "multipart", "supportsAllDrives": "true"},
                content=body,
            )
            resp.raise_for_status()
        logger.info("Uploaded %s (%d bytes) to Google Drive", filename, len(content_bytes))
        return True
    except Exception as exc:
        logger.warning("Could not upload %s to Google Drive: %s", filename, exc)
        return False
    finally:
        if own_client:
            http.close()


def schedule_drive_upload(
    filename: str,
    content_bytes: bytes,
    *,
    subfolder: str | None = None,
    mime_type: str = "application/octet-stream",
) -> None:
    """Fire-and-forget Drive upload when service account credentials are configured."""
    if not get_config().google_drive_service_account_json:
        return
    import threading

    def _run() -> None:
        upload_file_to_drive(
            filename,
            content_bytes,
            subfolder=subfolder,
            mime_type=mime_type,
        )

    threading.Thread(target=_run, name=f"aether-upload-{filename}", daemon=True).start()


def upload_reviews_to_drive(
    reviews_json: str,
    *,
    folder_id: str = SHARED_FOLDER_ID,
    client: httpx.Client | None = None,
) -> bool:
    """Upload `aether_reviews.json` into `<SHARED_FOLDER_ID>/data/` using a service account."""
    return upload_file_to_drive(
        "aether_reviews.json",
        reviews_json.encode(),
        mime_type="application/json",
        folder_id=folder_id,
        client=client,
    )


def latest_modified_date(seeds: list[CacheSeed]) -> str | None:
    """Return the newest YYYY-MM-DD date across a list of seeds, if known."""
    dates = [s.modified_date for s in seeds if re.match(r"^\d{4}-\d{2}-\d{2}$", s.modified_date)]
    return max(dates) if dates else None


def local_cache_summary(kind: str, *, data_dir: Path | None = None) -> tuple[int, str | None]:
    """Return `(file_count, latest_yyyy_mm_dd)` for the local cache files."""
    root = data_dir if data_dir is not None else get_config().database_path.parent
    if kind == "search":
        search_dir = root / "search_cache"
        if not search_dir.exists():
            return 0, None
        files = [
            p
            for p in search_dir.glob("*.json")
            if p.is_file()
            and ".partial." not in p.name
            and p.name != "active_search.json"
        ]
    elif kind == "translation":
        target = root / "translation_cache.jsonl"
        files = [target] if target.is_file() else []
    elif kind == "pdfs":
        pdf_dir = root / "patent_pdfs"
        files = [p for p in pdf_dir.glob("*.pdf") if p.is_file()] if pdf_dir.is_dir() else []
    else:
        target = root / "scoring_cache.jsonl"
        files = [target] if target.is_file() else []
    if not files:
        return 0, None
    latest_mtime = max(p.stat().st_mtime for p in files)
    latest_date = datetime.fromtimestamp(latest_mtime).strftime("%Y-%m-%d")
    return len(files), latest_date


def format_bootstrap_button_label(base: str, count: int, latest_date: str | None) -> str:
    """Format a bootstrap button label with file count and YYYY-MM-DD modified date on a new line."""
    unit = "file" if count == 1 else "files"
    if latest_date:
        return f"{base}\n({count} {unit}, {latest_date})"
    return f"{base}\n({count} {unit})"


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
