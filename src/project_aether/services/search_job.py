"""One background search so the page can stop scoring and keep the patents already scored."""

from __future__ import annotations

import inspect
import logging
import threading
from dataclasses import dataclass

from project_aether.services.search import (
    SearchProgressEvent,
    SearchRunResult,
    execute_patent_search,
)

logger = logging.getLogger("ProjectAether.SearchJob")


@dataclass
class SearchJobView:
    running: bool
    progress: SearchProgressEvent | None
    result: SearchRunResult | None
    error: str | None


class _Job:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.running = False
        self.progress: SearchProgressEvent | None = None
        self.result: SearchRunResult | None = None
        self.error: str | None = None


_job = _Job()
_SEARCH_PARAMS = set(inspect.signature(execute_patent_search).parameters)
_live_lock = threading.Lock()
_live_assessments: list[object] = []


def publish_live_assessments(assessments: list[object]) -> None:
    """Share patents scored so far so the page can list them before the run finishes."""
    global _live_assessments
    with _live_lock:
        _live_assessments = list(assessments)


def live_assessments() -> list[object]:
    with _live_lock:
        return list(_live_assessments)


def search_job_running() -> bool:
    return _job.running


def search_job_view() -> SearchJobView:
    return SearchJobView(
        running=_job.running,
        progress=_job.progress,
        result=_job.result,
        error=_job.error,
    )


def request_search_stop() -> None:
    _job.stop_event.set()


def start_search_job(**kwargs: object) -> bool:
    """Start a search on a background thread. Returns False when one is already running."""
    kwargs = {key: value for key, value in kwargs.items() if key in _SEARCH_PARAMS}
    with _job.lock:
        if _job.running:
            return False
        _job.stop_event.clear()
        _job.progress = None
        _job.result = None
        _job.error = None
        _job.running = True
        publish_live_assessments([])

    def _on_progress(event: SearchProgressEvent) -> None:
        _job.progress = event

    def _target() -> None:
        try:
            _job.result = execute_patent_search(
                **kwargs,  # type: ignore[arg-type]
                progress_callback=_on_progress,
                stop_event=_job.stop_event,
            )
        except Exception as exc:
            logger.exception("Search job failed")
            _job.error = str(exc)
        finally:
            with _job.lock:
                _job.running = False

    threading.Thread(target=_target, name="aether-search", daemon=True).start()
    return True


def take_search_job_result() -> tuple[SearchRunResult | None, str | None]:
    """Return a finished job once, then clear it."""
    with _job.lock:
        if _job.running:
            return None, None
        result, error = _job.result, _job.error
        _job.result = None
        _job.error = None
        return result, error
