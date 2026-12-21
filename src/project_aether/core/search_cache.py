"""
Per-query JSON file cache utilities for patent search results.
Each cached query is stored as a standalone readable JSON file under `data/search_cache/`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from project_aether.core.config import get_config

CACHE_VERSION = 2
# Finished downloads and checkpoints stay until the user clears the cache.
# A different query (keywords, language, jurisdiction, or limit) is a new file.
CACHE_EXPIRATION_DAYS = None
SEARCH_SAVE_INTERVAL_SECONDS = 60

logger = logging.getLogger("ProjectAether.SearchCache")


def _utc_now() -> datetime:
    return datetime.now(UTC)


_LOCK_DEPTH = threading.local()


def _lock_file(handle) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        deadline = time.monotonic() + 60
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for the search cache lock") from None
                time.sleep(0.02)
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _unlock_file(handle) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _exclusive_file_lock(target: Path) -> Iterator[None]:
    """Hold an exclusive lock for one cache entry across threads and processes."""
    depths: dict[str, int] = getattr(_LOCK_DEPTH, "depths", {})
    _LOCK_DEPTH.depths = depths
    key = str(target)
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(f"{target}.lock")
    handle = lock_path.open("a+b")
    _lock_file(handle)
    depths[key] = 1
    try:
        yield
    finally:
        depths[key] = 0
        try:
            _unlock_file(handle)
        finally:
            handle.close()


def get_search_cache_dir() -> Path:
    """Return directory storing per-query search cache JSON files."""
    config = get_config()
    return config.database_path.parent / "search_cache"


def _legacy_search_cache_path(cache_dir: Path) -> Path:
    return cache_dir.parent / "search_cache.json"


def _migrate_legacy_search_cache(cache_dir: Path) -> None:
    """Split legacy monolithic `search_cache.json` into per-query JSON files once."""
    legacy_path = _legacy_search_cache_path(cache_dir)
    if not legacy_path.exists() or cache_dir.exists():
        return
    try:
        with legacy_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        entries = data.get("entries", {})
        if not isinstance(entries, dict) or not entries:
            return
        cache_dir.mkdir(parents=True, exist_ok=True)
        migrated = 0
        for entry in entries.values():
            if not isinstance(entry, dict):
                continue
            cached_at = entry.get("cached_at")
            if cached_at and _is_cache_entry_expired(cached_at):
                continue
            params = entry.get("parameters", {})
            key = _make_cache_key(
                provider=params.get("provider"),
                jurisdiction=params.get("jurisdiction"),
                start_date=params.get("start_date"),
                end_date=params.get("end_date"),
                positive_keywords=params.get("positive_keywords"),
                negative_keywords=params.get("negative_keywords"),
                patent_status_filter=params.get("patent_status_filter"),
                language=params.get("language") or "EN",
                limit=params.get("limit"),
            )
            file_path = _entry_file_path(
                cache_dir,
                provider=params.get("provider"),
                language=params.get("language") or "EN",
                cache_key=key,
            )
            with file_path.open("w", encoding="utf-8") as out:
                json.dump(entry, out, indent=2, ensure_ascii=False)
            migrated += 1
        logger.info("Migrated %d search cache entries to %s", migrated, cache_dir)
    except Exception as exc:
        logger.warning("Failed to migrate legacy search cache: %s", exc)


def _make_cache_key(
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
) -> str:
    """Generate a unique cache key from search parameters.

    When `start_date` is None (unbounded search), `end_date` is omitted from the
    key so repeated unbounded searches reuse cached results across days.
    """
    pos_kw_normalized: list[Any] = []
    if positive_keywords:
        for item in positive_keywords:
            if isinstance(item, list):
                pos_kw_normalized.append(tuple(sorted(str(t) for t in item)))
            else:
                pos_kw_normalized.append(str(item))
    pos_kw = tuple(sorted(pos_kw_normalized, key=lambda x: str(x)))

    neg_kw = tuple(sorted(negative_keywords)) if negative_keywords else ()
    status = tuple(sorted(patent_status_filter)) if patent_status_filter else ()

    effective_end_date = end_date if start_date is not None else None

    payload = json.dumps(
        {
            "provider": provider,
            "jurisdiction": jurisdiction,
            "start_date": start_date,
            "end_date": effective_end_date,
            "positive_keywords": pos_kw,
            "negative_keywords": neg_kw,
            "patent_status_filter": status,
            "language": language,
            "limit": limit,
            "text_scope": "title_abstract_claims_description",
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _entry_file_path(
    cache_dir: Path,
    *,
    provider: str | None,
    language: str,
    cache_key: str,
) -> Path:
    prov = (provider or "any").lower()
    lang = (language or "EN").upper()
    return cache_dir / f"{prov}_{lang}_{cache_key[:16]}.json"


def _partial_paths(entry_path: Path) -> tuple[Path, Path, Path]:
    """Return the checkpoint records, metadata, and fetched-id list."""
    stem = entry_path.with_suffix("")
    return (
        Path(f"{stem}.partial.jsonl"),
        Path(f"{stem}.partial.meta.json"),
        Path(f"{stem}.partial.ids"),
    )


def _query_paths(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
) -> tuple[Path, Path, Path, Path]:
    target_dir = Path(cache.get("dir") or get_search_cache_dir())
    cache_key = _make_cache_key(
        provider=provider,
        jurisdiction=jurisdiction,
        start_date=start_date,
        end_date=end_date,
        positive_keywords=positive_keywords,
        negative_keywords=negative_keywords,
        patent_status_filter=patent_status_filter,
        language=language,
        limit=limit,
    )
    entry_path = _entry_file_path(
        target_dir, provider=provider, language=language, cache_key=cache_key
    )
    jsonl_path, meta_path, ids_path = _partial_paths(entry_path)
    return entry_path, jsonl_path, meta_path, ids_path


_HEAVY_TEXT_FIELDS = ("claims", "claims_en", "description", "description_en")
_CLAIM_EXCERPT_CHARS = 1000
# idx path -> (mtime_ns, size, id-to-offset)
_INDEX_CACHE: dict[str, tuple[int, int, dict[str, int]]] = {}


def _full_paths(entry_path: Path) -> tuple[Path, Path]:
    """Full-text pages and the id-to-offset index for one cached query."""
    stem = entry_path.with_suffix("")
    return Path(f"{stem}.full.jsonl"), Path(f"{stem}.full.idx")


def _patent_record_id(record: dict[str, Any]) -> str:
    return str(record.get("record_id") or record.get("lens_id") or record.get("epo_id") or "")


def _first_claim_text(raw: Any) -> str:
    """First claim sentence, including Lens's nested lang/claims/claim_text shape."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return " ".join(raw.split())
    if isinstance(raw, dict):
        for key in ("claim_text", "text", "claims"):
            if key in raw:
                text = _first_claim_text(raw.get(key))
                if text:
                    return text
        return ""
    if isinstance(raw, list):
        for item in raw:
            text = _first_claim_text(item)
            if text:
                return text
    return ""


def _has_heavy_text(record: dict[str, Any]) -> bool:
    return any(record.get(field) not in (None, "", [], {}) for field in _HEAVY_TEXT_FIELDS)


def release_patent_full_text(record: dict[str, Any]) -> None:
    """Drop claims and description after they are safely stored.

    The first claim sentence stays on `claim_excerpt` for the anomalous-word check.
    """
    if not record.get("claim_excerpt"):
        excerpt = _first_claim_text(record.get("claims_en") or record.get("claims"))
        if excerpt:
            record["claim_excerpt"] = excerpt[:_CLAIM_EXCERPT_CHARS]
    for field in _HEAVY_TEXT_FIELDS:
        record.pop(field, None)


def _write_index(path: Path, index: dict[str, int]) -> None:
    _INDEX_CACHE.pop(str(path), None)
    temporary = Path(f"{path}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(index, handle, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def search_refresh_action(cached_total: int, fresh_total: int | None) -> str:
    """Return `use` when the saved download still matches Lens, otherwise `extend`."""
    if fresh_total is None or fresh_total <= max(0, int(cached_total)):
        return "use"
    return "extend"


def cached_search_frontier(records: list[dict[str, Any]]) -> tuple[str | None, set[str]]:
    """Latest publication date and saved ids, so a later run can fetch only newer patents."""
    latest: str | None = None
    saved_ids: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        record_id = _patent_record_id(record)
        if record_id:
            saved_ids.add(record_id)
        published = record.get("date_published")
        if isinstance(published, str) and published:
            day = published[:10]
            if latest is None or day > latest:
                latest = day
    return latest, saved_ids


def _preserve_partial_locked(entry_path: Path, jsonl_path: Path) -> list[dict[str, Any]] | None:
    """Append a checkpoint to the full-text store and return slim copies of its new patents."""
    if not jsonl_path.exists():
        return None
    full_path, idx_path = _full_paths(entry_path)
    base_offset = full_path.stat().st_size if full_path.exists() else 0
    slim: list[dict[str, Any]] = []
    index: dict[str, int] = _load_index(idx_path) if base_offset else {}
    seen: set[str] = set(index)
    with jsonl_path.open("rb") as source, full_path.open("ab") as target:
        while True:
            offset = source.tell()
            raw = source.readline()
            if not raw:
                break
            target.write(raw)
            if not raw.strip():
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for record in item.get("records") or []:
                if not isinstance(record, dict):
                    continue
                record_id = _patent_record_id(record)
                if record_id and record_id in seen:
                    continue
                if record_id:
                    seen.add(record_id)
                    index[record_id] = base_offset + offset
                release_patent_full_text(record)
                slim.append(record)
                if len(slim) % 50 == 0:
                    time.sleep(0)
        target.flush()
        os.fsync(target.fileno())
    _write_index(idx_path, index)
    jsonl_path.unlink(missing_ok=True)
    return slim


def _spill_records_locked(entry_path: Path, records: list[dict[str, Any]]) -> None:
    """Store one full record per line when the finished file still holds claims."""
    full_path, idx_path = _full_paths(entry_path)
    index: dict[str, int] = {}
    with full_path.open("wb") as handle:
        for record in records:
            record_id = _patent_record_id(record)
            offset = handle.tell()
            line = json.dumps(
                {"records": [record]},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8") + b"\n"
            handle.write(line)
            if record_id and record_id not in index:
                index[record_id] = offset
        handle.flush()
        os.fsync(handle.fileno())
    _write_index(idx_path, index)


def _slim_result_payload_locked(entry_path: Path, results: dict[str, Any]) -> bool:
    """Spill claims out of a finished payload, then drop them from the dict."""
    data = results.get("data")
    if not isinstance(data, list):
        return False
    heavy_rows = [row for row in data if isinstance(row, dict) and _has_heavy_text(row)]
    if not heavy_rows:
        return False
    full_path, _idx_path = _full_paths(entry_path)
    if not full_path.exists():
        _spill_records_locked(entry_path, heavy_rows)
    for record in data:
        if isinstance(record, dict):
            release_patent_full_text(record)
    return True


def _dump_json_file(file_path: Path, payload: Any) -> None:
    """Atomically write JSON, preferring orjson so large saves stay fast and non-blocking."""
    temporary = file_path.with_suffix(".json.tmp")
    try:
        import orjson
    except ImportError:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
    else:
        raw = orjson.dumps(payload)
        with temporary.open("wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(temporary, file_path)


def _rewrite_cache_entry(file_path: Path, entry: dict[str, Any]) -> None:
    _dump_json_file(file_path, entry)


def cached_search_filename(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
) -> str:
    """File name of the slim finished cache for these query parameters."""
    entry_path, _jsonl_path, _meta_path, _ids_path = _query_paths(
        cache,
        provider,
        jurisdiction,
        start_date,
        end_date,
        positive_keywords,
        negative_keywords,
        patent_status_filter,
        language,
        limit,
    )
    return entry_path.name


def preserve_checkpoint_full_text(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
) -> list[dict[str, Any]] | None:
    """Keep saved claims on disk and return the patents without that text."""
    entry_path, jsonl_path, _meta_path, _ids_path = _query_paths(
        cache,
        provider,
        jurisdiction,
        start_date,
        end_date,
        positive_keywords,
        negative_keywords,
        patent_status_filter,
        language,
        limit,
    )
    with _exclusive_file_lock(entry_path):
        return _preserve_partial_locked(entry_path, jsonl_path)


def _load_index(idx_path: Path) -> dict[str, int]:
    try:
        stat = idx_path.stat()
    except OSError:
        return {}
    cached = _INDEX_CACHE.get(str(idx_path))
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    try:
        payload = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    index = {str(key): int(value) for key, value in payload.items()}
    _INDEX_CACHE[str(idx_path)] = (stat.st_mtime_ns, stat.st_size, index)
    return index


def _read_full_record(full_path: Path, offset: int, record_id: str) -> dict[str, Any] | None:
    try:
        with full_path.open("rb") as handle:
            handle.seek(offset)
            raw = handle.readline()
        item = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
        return None
    for record in item.get("records") or []:
        if isinstance(record, dict) and _patent_record_id(record) == record_id:
            return record
    return None


def load_cached_patent(
    record_id: str,
    *,
    file_names: list[str] | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Load one patent, including claims, from the full-text cache."""
    if not record_id:
        return None
    target_dir = cache_dir or get_search_cache_dir()
    if not target_dir.exists():
        return None

    preferred: list[Path] = []
    for name in file_names or []:
        stem = (target_dir / Path(name).name).with_suffix("")
        preferred.append(Path(f"{stem}.full.idx"))
    seen_paths = {path.resolve() for path in preferred if path.exists()}
    idx_paths = [path for path in preferred if path.exists()]
    idx_paths.extend(
        path for path in target_dir.glob("*.full.idx") if path.resolve() not in seen_paths
    )

    for idx_path in idx_paths:
        offset = _load_index(idx_path).get(record_id)
        if offset is None:
            continue
        full_path = idx_path.with_suffix(".jsonl")
        entry_path = idx_path.with_name(idx_path.name.removesuffix(".full.idx") + ".json")
        with _exclusive_file_lock(entry_path):
            record = _read_full_record(full_path, offset, record_id)
        if record is not None:
            return record
    return _load_one_slim_patent(record_id, file_names=file_names, cache_dir=target_dir)


def _load_one_slim_patent(
    record_id: str,
    *,
    file_names: list[str] | None,
    cache_dir: Path,
) -> dict[str, Any] | None:
    names = [Path(name).name for name in file_names] if file_names else [
        path.name for path in cache_dir.glob("*.json") if ".partial." not in path.name and path.name != "active_search.json"
    ]
    for name in names:
        path = cache_dir / name
        if not path.exists() or ".partial." in path.name:
            continue
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        data = (entry.get("results") or {}).get("data") if isinstance(entry, dict) else None
        if not isinstance(data, list):
            continue
        for record in data:
            if isinstance(record, dict) and _patent_record_id(record) == record_id:
                return record
    return None


def load_slim_patents(
    file_names: list[str],
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Load finished search rows for re-scoring, without claims or description."""
    target_dir = cache_dir or get_search_cache_dir()
    patents: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in file_names:
        path = target_dir / Path(name).name
        with _exclusive_file_lock(path):
            if not path.exists():
                continue
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(entry, dict):
                continue
            results = entry.get("results")
            if not isinstance(results, dict):
                continue
            if _slim_result_payload_locked(path, results):
                _rewrite_cache_entry(path, entry)
            for record in results.get("data") or []:
                if not isinstance(record, dict):
                    continue
                record_id = _patent_record_id(record)
                if record_id and record_id in seen:
                    continue
                if record_id:
                    seen.add(record_id)
                patents.append(record)
    return patents


def _is_cache_entry_expired(cached_at: str) -> bool:
    if CACHE_EXPIRATION_DAYS is None:
        return False
    try:
        cached_time = datetime.fromisoformat(cached_at)
        if cached_time.tzinfo is None:
            cached_time = cached_time.replace(tzinfo=UTC)
        return (_utc_now() - cached_time) > timedelta(days=CACHE_EXPIRATION_DAYS)
    except (ValueError, TypeError):
        return True


def load_search_cache(cache_dir: Path | None = None) -> dict[str, Any]:
    """Return a lightweight handle for the per-query search cache directory."""
    target_dir = cache_dir or get_search_cache_dir()
    if cache_dir is None:
        _migrate_legacy_search_cache(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    return {"version": CACHE_VERSION, "dir": str(target_dir)}


def save_search_cache(cache: dict[str, Any], cache_dir: Path | None = None) -> None:
    """No-op compatibility helper; per-query files are written directly on set."""
    _ = cache, cache_dir


def _load_json_file(path: Path) -> Any:
    """Read a cache file. orjson parses large files without holding the UI as long."""
    raw = path.read_bytes()
    try:
        import orjson
    except ImportError:
        return json.loads(raw)
    return orjson.loads(raw)


_SLIM_BIBLIO_KEYS = ("invention_title", "classifications_ipcr", "classifications_cpc")
_SLIM_PARTY_KEYS = ("applicants", "inventors")


def _slim_cached_record(record: dict[str, Any]) -> dict[str, Any]:
    """Drop family trees and citation lists so a saved search fits in memory."""
    record.pop("families", None)
    biblio = record.get("biblio")
    if isinstance(biblio, dict):
        slim_biblio = {key: biblio[key] for key in _SLIM_BIBLIO_KEYS if key in biblio}
        parties = biblio.get("parties")
        if isinstance(parties, dict):
            slim_parties = {key: parties[key] for key in _SLIM_PARTY_KEYS if key in parties}
            if slim_parties:
                slim_biblio["parties"] = slim_parties
        record["biblio"] = slim_biblio
    release_patent_full_text(record)
    return record


def _read_slim_search_entry(
    path: Path,
    on_progress: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Read a saved search and keep only the fields scoring needs.

    Prefers `orjson.loads` (~10x faster than stdlib JSONDecoder.raw_decode) and
    falls back to streaming raw_decode if `orjson` is unavailable or hits MemoryError.
    """
    try:
        import orjson
    except ImportError:
        orjson = None

    if orjson is not None:
        try:
            entry = orjson.loads(path.read_bytes())
            results = entry.get("results")
            if isinstance(results, dict) and isinstance(results.get("data"), list):
                data = results["data"]
                slim_rows: list[Any] = []
                for idx, row in enumerate(data, start=1):
                    slim_rows.append(_slim_cached_record(row) if isinstance(row, dict) else row)
                    if on_progress is not None and idx % 1000 == 0:
                        on_progress(idx)
                    if idx % 500 == 0:
                        time.sleep(0)
                results["data"] = slim_rows
                if on_progress is not None:
                    on_progress(len(slim_rows))
            return entry
        except MemoryError:
            logger.warning("orjson hit MemoryError reading %s; falling back to streaming", path.name)

    decoder = json.JSONDecoder()
    with path.open("r", encoding="utf-8") as handle:
        window = ""
        marker = -1
        while marker < 0:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            window += chunk
            results_at = window.find('"results":')
            if results_at >= 0:
                marker = window.find('"data":[', results_at)
            if marker < 0 and len(window) > 8_000_000:
                break
        if marker < 0:
            entry = json.loads(window)
            results = entry.get("results")
            if isinstance(results, dict) and isinstance(results.get("data"), list):
                results["data"] = [
                    _slim_cached_record(row) if isinstance(row, dict) else row
                    for row in results["data"]
                ]
            return entry

        header_text = window[:marker].rstrip().removesuffix(",")
        entry = json.loads(header_text + "}}")
        window = window[marker + len('"data":') :].lstrip().removeprefix("[")
        records: list[Any] = []
        while True:
            window = window.lstrip()
            if not window:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                window += chunk
                continue
            if window[0] == "]":
                window = window[1:]
                break
            if window[0] == ",":
                window = window[1:]
                continue
            try:
                record, end = decoder.raw_decode(window)
            except json.JSONDecodeError:
                chunk = handle.read(1 << 20)
                if not chunk:
                    raise
                window += chunk
                continue
            if isinstance(record, dict):
                records.append(_slim_cached_record(record))
            window = window[end:]
            if on_progress is not None and len(records) % 500 == 0:
                on_progress(len(records))
            if len(records) % 50 == 0:
                time.sleep(0)
        tail = window + handle.read()

    results = entry.get("results")
    if not isinstance(results, dict):
        results = {}
        entry["results"] = results
    tail = tail.lstrip()
    if tail.startswith(","):
        extra, _end = decoder.raw_decode('{"_":null' + tail)
        for key, value in extra.items():
            if key != "_":
                results[key] = value
    results["data"] = records
    if on_progress is not None:
        on_progress(len(records))
    return entry


def get_cached_search_results(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
    *,
    slim: bool = False,
    on_progress: Callable[[int], None] | None = None,
) -> dict[str, Any] | None:
    """Retrieve cached search results for exact query parameters if not expired."""
    target_dir = Path(cache.get("dir") or get_search_cache_dir())
    cache_key = _make_cache_key(
        provider=provider,
        jurisdiction=jurisdiction,
        start_date=start_date,
        end_date=end_date,
        positive_keywords=positive_keywords,
        negative_keywords=negative_keywords,
        patent_status_filter=patent_status_filter,
        language=language,
        limit=limit,
    )
    file_path = _entry_file_path(target_dir, provider=provider, language=language, cache_key=cache_key)
    with _exclusive_file_lock(file_path):
        if not file_path.exists():
            return None
        try:
            if slim:
                entry = _read_slim_search_entry(file_path, on_progress)
            else:
                entry = _load_json_file(file_path)
        except Exception:
            logger.exception("Could not read search cache %s", file_path.name)
            return None

        cached_at = entry.get("cached_at")
        if cached_at and _is_cache_entry_expired(cached_at):
            try:
                file_path.unlink()
            except OSError:
                pass
            return None

        results = entry.get("results")
        if isinstance(results, dict) and _slim_result_payload_locked(file_path, results):
            _rewrite_cache_entry(file_path, entry)
        return results


def set_cached_search_results(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
    results: dict[str, Any],
) -> None:
    """Persist a single query's search results to its own JSON file."""
    target_dir = Path(cache.get("dir") or get_search_cache_dir())
    target_dir.mkdir(parents=True, exist_ok=True)
    cache_key = _make_cache_key(
        provider=provider,
        jurisdiction=jurisdiction,
        start_date=start_date,
        end_date=end_date,
        positive_keywords=positive_keywords,
        negative_keywords=negative_keywords,
        patent_status_filter=patent_status_filter,
        language=language,
        limit=limit,
    )
    file_path = _entry_file_path(target_dir, provider=provider, language=language, cache_key=cache_key)
    _jsonl_path, _meta_path, _ids_path = _partial_paths(file_path)
    entry = {
        "cached_at": _utc_now().isoformat(),
        "parameters": {
            "provider": provider,
            "jurisdiction": jurisdiction,
            "start_date": start_date,
            "end_date": end_date if start_date is not None else None,
            "positive_keywords": positive_keywords,
            "negative_keywords": negative_keywords,
            "patent_status_filter": patent_status_filter,
            "language": language,
            "limit": limit,
        },
        "results": results,
    }
    with _exclusive_file_lock(file_path):
        full_path, _idx_path = _full_paths(file_path)
        extending = full_path.exists() and _jsonl_path.exists()
        preserved = _preserve_partial_locked(file_path, _jsonl_path)
        if preserved is not None:
            if extending:
                prior = [row for row in results.get("data") or [] if isinstance(row, dict)]
                seen_ids = {_patent_record_id(row) for row in prior}
                merged = list(prior)
                for record in preserved:
                    record_id = _patent_record_id(record)
                    if record_id and record_id in seen_ids:
                        continue
                    if record_id:
                        seen_ids.add(record_id)
                    merged.append(record)
                results["data"] = merged
            else:
                results["data"] = preserved
            results["filtered_total"] = len(results["data"])
        _slim_result_payload_locked(file_path, results)
        _dump_json_file(file_path, entry)
        discard_search_checkpoint(
            cache,
            provider=provider,
            jurisdiction=jurisdiction,
            start_date=start_date,
            end_date=end_date,
            positive_keywords=positive_keywords,
            negative_keywords=negative_keywords,
            patent_status_filter=patent_status_filter,
            language=language,
            limit=limit,
        )


def append_search_checkpoint(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
    records: list[dict[str, Any]],
    fetched_ids: list[str],
    total_from_api: int,
    resume_from_date: str | None,
) -> None:
    """Append one fetched page and fsync it before the next request."""
    _entry_path, jsonl_path, meta_path, ids_path = _query_paths(
        cache,
        provider,
        jurisdiction,
        start_date,
        end_date,
        positive_keywords,
        negative_keywords,
        patent_status_filter,
        language,
        limit,
    )
    with _exclusive_file_lock(_entry_path):
        _append_checkpoint_files(
            jsonl_path,
            meta_path,
            ids_path,
            records=records,
            fetched_ids=fetched_ids,
            total_from_api=total_from_api,
            resume_from_date=resume_from_date,
        )


def _append_checkpoint_files(
    jsonl_path: Path,
    meta_path: Path,
    ids_path: Path,
    *,
    records: list[dict[str, Any]],
    fetched_ids: list[str],
    total_from_api: int,
    resume_from_date: str | None,
) -> None:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "records": records,
        "fetched_ids": fetched_ids,
        "total_from_api": total_from_api,
        "resume_from_date": resume_from_date,
    }
    with jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    if fetched_ids:
        with ids_path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(fetched_ids) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    record_count = len(records)
    fetched_count = len(fetched_ids)
    if meta_path.exists():
        try:
            previous = json.loads(meta_path.read_text(encoding="utf-8"))
            record_count += int(previous.get("record_count") or 0)
            fetched_count += int(previous.get("fetched_count") or 0)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass

    meta = {
        "cached_at": _utc_now().isoformat(),
        "complete": False,
        "record_count": record_count,
        "fetched_count": fetched_count,
        "total_from_api": total_from_api,
        "resume_from_date": resume_from_date,
    }
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = meta_path.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(meta, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, meta_path)


def load_search_checkpoint(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
    include_records: bool = True,
) -> dict[str, Any] | None:
    """Load an incomplete download. A finished cache file is not a checkpoint.

    Pass `include_records=False` to resume from the id list without reading
    every saved patent back into memory.
    """
    entry_path, jsonl_path, meta_path, ids_path = _query_paths(
        cache,
        provider,
        jurisdiction,
        start_date,
        end_date,
        positive_keywords,
        negative_keywords,
        patent_status_filter,
        language,
        limit,
    )
    with _exclusive_file_lock(entry_path):
        return _read_checkpoint(jsonl_path, meta_path, ids_path, include_records)


def _read_checkpoint(
    jsonl_path: Path,
    meta_path: Path,
    ids_path: Path,
    include_records: bool,
) -> dict[str, Any] | None:
    if not include_records and ids_path.exists() and meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            fetched_ids = []
            seen_ids: set[str] = set()
            for fetched_id in ids_path.read_text(encoding="utf-8").splitlines():
                if fetched_id and fetched_id not in seen_ids:
                    seen_ids.add(fetched_id)
                    fetched_ids.append(fetched_id)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            meta = None
        else:
            if fetched_ids or int(meta.get("record_count") or 0):
                return {
                    "records": [],
                    "fetched_ids": fetched_ids,
                    "total_from_api": int(meta.get("total_from_api") or 0),
                    "resume_from_date": meta.get("resume_from_date"),
                    "record_count": int(meta.get("record_count") or 0),
                }

    if not jsonl_path.exists():
        return None

    records: list[dict[str, Any]] = []
    fetched_ids: list[str] = []
    seen_records: set[str] = set()
    seen_ids: set[str] = set()
    total_from_api = 0
    resume_from_date: str | None = None
    try:
        lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        for record in item.get("records") or []:
            if not isinstance(record, dict):
                continue
            record_id = str(record.get("record_id") or record.get("lens_id") or "")
            if record_id and record_id in seen_records:
                continue
            if record_id:
                seen_records.add(record_id)
            if include_records:
                records.append(record)
        for fetched_id in item.get("fetched_ids") or []:
            fetched_text = str(fetched_id)
            if not fetched_text or fetched_text in seen_ids:
                continue
            seen_ids.add(fetched_text)
            fetched_ids.append(fetched_text)
        reported_total = item.get("total_from_api")
        if reported_total:
            total_from_api = int(reported_total)
        if item.get("resume_from_date"):
            resume_from_date = str(item["resume_from_date"])

    if not records and not fetched_ids:
        return None
    return {
        "records": records,
        "fetched_ids": fetched_ids,
        "total_from_api": total_from_api,
        "resume_from_date": resume_from_date,
        "record_count": len(records) if include_records else len(seen_records),
    }


def discard_search_checkpoint(
    cache: dict[str, Any],
    provider: str | None,
    jurisdiction: str | None,
    start_date: str | None,
    end_date: str | None,
    positive_keywords: list[Any] | None,
    negative_keywords: list[str] | None,
    patent_status_filter: list[str] | None,
    language: str,
    limit: int | None,
    *,
    including_full_text: bool = False,
) -> None:
    """Remove the in-progress checkpoint after a finished cache file is written.

    The full-text store stays so a later open can load claims. Pass
    `including_full_text` when the search itself is being discarded.
    """
    entry_path, jsonl_path, meta_path, ids_path = _query_paths(
        cache,
        provider,
        jurisdiction,
        start_date,
        end_date,
        positive_keywords,
        negative_keywords,
        patent_status_filter,
        language,
        limit,
    )
    paths = [jsonl_path, meta_path, ids_path]
    if including_full_text:
        paths.extend(_full_paths(entry_path))
    with _exclusive_file_lock(entry_path):
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def clean_expired_entries(cache: dict[str, Any]) -> int:
    """Remove expired per-query JSON files from the cache directory."""
    if CACHE_EXPIRATION_DAYS is None:
        return 0
    target_dir = Path(cache.get("dir") or get_search_cache_dir())
    if not target_dir.exists():
        return 0
    removed = 0
    for file_path in target_dir.glob("*.json"):
        try:
            with file_path.open("r", encoding="utf-8") as handle:
                entry = json.load(handle)
            cached_at = entry.get("cached_at")
            if cached_at and _is_cache_entry_expired(cached_at):
                file_path.unlink()
                if file_path.name.endswith(".partial.meta.json"):
                    stem = str(file_path).replace(".partial.meta.json", "")
                    Path(stem + ".partial.jsonl").unlink(missing_ok=True)
                    Path(stem + ".partial.ids").unlink(missing_ok=True)
                elif file_path.suffix == ".json" and ".partial." not in file_path.name:
                    full_jsonl, full_idx = _full_paths(file_path)
                    full_jsonl.unlink(missing_ok=True)
                    full_idx.unlink(missing_ok=True)
                removed += 1
        except Exception as exc:
            logger.debug("Skipping unreadable search cache file %s: %s", file_path, exc)
            continue
    return removed


def clear_search_cache(cache_dir: Path | None = None) -> int:
    """Delete all per-query search cache files and return count removed."""
    target_dir = cache_dir or get_search_cache_dir()
    if not target_dir.exists():
        return 0
    removed = 0
    for pattern in ("*.json", "*.jsonl", "*.ids", "*.idx", "*.lock"):
        for file_path in target_dir.glob(pattern):
            try:
                file_path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def get_search_cache_stats(cache_dir: Path | None = None) -> dict[str, Any]:
    """Return file count and total size in bytes for the search cache directory."""
    target_dir = cache_dir or get_search_cache_dir()
    if not target_dir.exists():
        return {"entries": 0, "size_bytes": 0, "path": str(target_dir)}
    files = list(target_dir.glob("*.json")) + list(target_dir.glob("*.jsonl"))
    total_size = sum(f.stat().st_size for f in files if f.exists())
    entry_count = sum(
        1
        for f in files
        if not f.name.endswith(".partial.jsonl") and not f.name.endswith(".full.jsonl")
    )
    return {"entries": entry_count, "size_bytes": total_size, "path": str(target_dir)}


def active_search_path(cache_dir: Path | None = None) -> Path:
    """Path of the in-progress search that should resume after an interruption."""
    return (cache_dir or get_search_cache_dir()) / "active_search.json"


def save_active_search(spec: dict[str, Any], cache_dir: Path | None = None) -> None:
    """Atomically store the arguments needed to continue an interrupted search."""
    path = active_search_path(cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(spec)
    payload["cached_at"] = _utc_now().isoformat()
    temporary = path.with_suffix(".json.tmp")
    with _exclusive_file_lock(path):
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)


def load_active_search(cache_dir: Path | None = None) -> dict[str, Any] | None:
    """Return the interrupted-search arguments, or None when there is nothing to resume."""
    path = active_search_path(cache_dir)
    with _exclusive_file_lock(path):
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        cached_at = payload.get("cached_at")
        if cached_at and _is_cache_entry_expired(cached_at):
            path.unlink(missing_ok=True)
            return None
        payload.pop("cached_at", None)
        return payload


def clear_active_search(cache_dir: Path | None = None) -> None:
    """Drop the resume marker after a search finishes."""
    path = active_search_path(cache_dir)
    with _exclusive_file_lock(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
