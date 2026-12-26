"""
Pure-Python patent search & analysis orchestration service.
Decoupled from Streamlit so it can be tested directly and reused for future
scheduled reports.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from project_aether.agents.analyst import AnalystAgent, PatentAssessment
from project_aether.core.config import get_config
from project_aether.core.keyword_helpers import (
    get_active_english_keywords,
    translation_context,
)
from project_aether.core.keyword_translation import (
    ensure_keyword_set,
    get_cached_translation,
    keyword_set_id,
    load_keyword_cache,
    save_keyword_cache,
    set_cached_translation,
    translate_keywords_with_llm,
)
from project_aether.core.llm_scoring import (
    DEFAULT_SCORING_MODEL,
    DEFAULT_SCORING_SYSTEM_PROMPT,
    DEFAULT_SCORING_THINKING_LEVEL,
)
from project_aether.core.reviews import build_calibration_prompt_block, get_reviews_map
from project_aether.core.search_cache import (
    append_search_checkpoint,
    cached_search_filename,
    cached_search_frontier,
    clean_expired_entries,
    clear_active_search,
    discard_search_checkpoint,
    get_cached_search_results,
    load_active_search,
    load_search_cache,
    load_search_checkpoint,
    release_patent_full_text,
    save_active_search,
    search_refresh_action,
    set_cached_search_results,
)
from project_aether.tools.epo_api import EPOConnector
from project_aether.tools.lens_api import LensConnector
from project_aether.utils.artifacts import ArtifactGenerator, DashboardArtifact

logger = logging.getLogger("ProjectAether")

PATENTS_PER_LANGUAGE = 1000


class SearchStopped(Exception):
    """The user stopped a download after the current page was saved."""


@dataclass
class SearchProgressEvent:
    status_text: str
    progress_percent: int
    total_scanned: int = 0
    high_count: int = 0
    medium_count: int = 0
    low_count: int = 0


@dataclass
class SearchRunResult:
    assessments: list[PatentAssessment] = field(default_factory=list)
    raw_results: list[dict[str, Any]] = field(default_factory=list)
    dashboard: DashboardArtifact | None = None
    search_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    keyword_cache: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    paused: bool = False
    result_files: list[str] = field(default_factory=list)
    scoring_note: str | None = None


def _emit_progress(
    callback: Callable[[SearchProgressEvent], None] | None,
    *,
    status_text: str,
    progress_percent: int,
    total_scanned: int = 0,
    high_count: int = 0,
    medium_count: int = 0,
    low_count: int = 0,
) -> None:
    if callback is None:
        return
    callback(
        SearchProgressEvent(
            status_text=status_text,
            progress_percent=max(0, min(100, int(progress_percent))),
            total_scanned=total_scanned,
            high_count=high_count,
            medium_count=medium_count,
            low_count=low_count,
        )
    )


def execute_patent_search(
    *,
    language_codes: list[str],
    language_names: list[str],
    keyword_config: dict[str, Any],
    keyword_cache: dict[str, Any] | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    jurisdiction: str | None = None,
    patent_status_filter: list[str] | None = None,
    patents_per_language: int = PATENTS_PER_LANGUAGE,
    scoring_model: str | None = None,
    scoring_thinking_level: str | None = None,
    scoring_system_prompt: str | None = None,
    keyword_model: str | None = None,
    keyword_thinking_level: str | None = None,
    relevance_threshold: float = 40.0,
    high_threshold: float = 70.0,
    use_calibration_examples: bool = True,
    force_refresh_search: bool = False,
    progress_callback: Callable[[SearchProgressEvent], None] | None = None,
    stop_event: threading.Event | None = None,
    score_cached_only: bool = False,
    enable_lens: bool = True,
    enable_epo: bool = True,
    enable_gemini: bool = True,
    enable_scoring: bool | None = None,
    discard_low_signal: bool = False,
) -> SearchRunResult:
    """
    Execute multilingual patent search, deduplication, and native-multilingual
    LLM scoring/analysis without UI coupling.
    """
    result_bundle = SearchRunResult()
    if end_date is None:
        end_date = datetime.now()

    _emit_progress(progress_callback, status_text="Initializing", progress_percent=5)

    config = get_config()
    selected_provider = config.normalized_patent_provider
    if selected_provider == "lens":
        primary_connector: Any = LensConnector()
        primary_enabled = enable_lens
        fallback_provider = "epo"
        fallback_connector: Any = EPOConnector()
        fallback_enabled = enable_epo
    else:
        primary_connector = EPOConnector()
        primary_enabled = enable_epo
        fallback_provider = "lens"
        fallback_connector = LensConnector()
        fallback_enabled = enable_lens

    if not keyword_config:
        result_bundle.errors.append(
            "No active keyword set found. Set Include/Exclude terms in the sidebar before searching."
        )
        return result_bundle

    cache = keyword_cache if keyword_cache is not None else load_keyword_cache()
    include_terms, exclude_terms = get_active_english_keywords(keyword_config)
    if not include_terms:
        result_bundle.errors.append(
            "At least one include keyword is required. Update the active keyword set in the sidebar."
        )
        return result_bundle

    ensure_keyword_set(cache, include_terms, exclude_terms)
    save_keyword_cache(cache)
    result_bundle.keyword_cache = cache

    def _persist_active_search() -> None:
        save_active_search(
            {
                "language_codes": language_codes,
                "language_names": language_names,
                "keyword_config": keyword_config,
                "start_date": start_date.isoformat() if start_date else None,
                "end_date": end_date.isoformat() if end_date else None,
                "jurisdiction": jurisdiction,
                "patent_status_filter": patent_status_filter,
                "patents_per_language": patents_per_language,
                "scoring_model": scoring_model,
                "scoring_thinking_level": scoring_thinking_level,
                "scoring_system_prompt": scoring_system_prompt,
                "keyword_model": keyword_model,
                "keyword_thinking_level": keyword_thinking_level,
                "relevance_threshold": relevance_threshold,
                "high_threshold": high_threshold,
                "use_calibration_examples": use_calibration_examples,
                "force_refresh_search": False,
            }
        )

    if not score_cached_only:
        _persist_active_search()

    calibration_block = build_calibration_prompt_block() if use_calibration_examples else ""
    chosen_scoring_model = scoring_model or config.llm_scoring_model or DEFAULT_SCORING_MODEL
    chosen_scoring_thinking = (
        scoring_thinking_level
        or config.llm_scoring_thinking_level
        or DEFAULT_SCORING_THINKING_LEVEL
    )
    chosen_prompt = scoring_system_prompt or DEFAULT_SCORING_SYSTEM_PROMPT

    _emit_progress(
        progress_callback,
        status_text="Loading scoring cache…",
        progress_percent=6,
    )

    def _on_scoring_cache_progress(count: int) -> None:
        pct = min(9, 6 + int(count / 10000))
        _emit_progress(
            progress_callback,
            status_text=f"Loading scoring cache ({count:,} entries)…",
            progress_percent=pct,
        )

    analyst = AnalystAgent(
        keyword_config=keyword_config,
        scoring_system_prompt=chosen_prompt,
        scoring_model=chosen_scoring_model,
        scoring_thinking_level=chosen_scoring_thinking,
        relevance_threshold=relevance_threshold,
        high_threshold=high_threshold,
        calibration_examples=calibration_block,
        enable_gemini=enable_gemini,
        enable_scoring=enable_scoring,
        cache_progress_callback=_on_scoring_cache_progress,
    )
    generator = ArtifactGenerator()

    search_cache = load_search_cache()
    expired_count = clean_expired_entries(search_cache)
    if expired_count > 0:
        logger.info("Cleaned %d expired search cache entries", expired_count)

    all_results: list[dict[str, Any]] = []
    seen_record_ids: set[str] = set()
    search_diagnostics: list[dict[str, Any]] = []
    limit = None if patents_per_language >= 1000 else int(patents_per_language)
    total_langs = max(1, len(language_codes))

    for lang_idx, (language_code, language_name) in enumerate(zip(language_codes, language_names)):
        if stop_event is not None and stop_event.is_set():
            result_bundle.paused = True
            result_bundle.warnings.append(
                "Search stopped. Saved patents stay on disk. Run search again to continue."
            )
            return result_bundle
        base_pct = 10 + int(lang_idx * (35 / total_langs))
        _emit_progress(
            progress_callback,
            status_text=f"Searching in {language_name} ({lang_idx + 1}/{total_langs})",
            progress_percent=base_pct,
            total_scanned=len(all_results),
        )

        final_include_terms = include_terms
        final_exclude_terms = exclude_terms

        if language_name != "English":
            set_id = keyword_set_id(include_terms, exclude_terms)
            cached_translation = get_cached_translation(cache, set_id, language_name)

            if cached_translation:
                final_include_terms = cached_translation.get("include", include_terms)
                final_exclude_terms = cached_translation.get("exclude", exclude_terms)
                _emit_progress(
                    progress_callback,
                    status_text=f"Using cached keyword translations for {language_name}",
                    progress_percent=base_pct + 2,
                    total_scanned=len(all_results),
                )
            elif enable_gemini and config.google_api_key:
                _emit_progress(
                    progress_callback,
                    status_text=f"Translating keywords to {language_name}...",
                    progress_percent=base_pct + 2,
                    total_scanned=len(all_results),
                )
                try:
                    final_include_terms, final_exclude_terms = translate_keywords_with_llm(
                        include_terms=include_terms,
                        exclude_terms=exclude_terms,
                        target_language=language_name,
                        context=translation_context(),
                        api_key=config.google_api_key,
                        model=keyword_model or config.llm_keyword_model,
                        thinking_level=keyword_thinking_level or config.llm_keyword_thinking_level,
                    )
                    set_cached_translation(
                        cache,
                        set_id=set_id,
                        language=language_name,
                        include_terms=final_include_terms,
                        exclude_terms=final_exclude_terms,
                        source="llm",
                        model=keyword_model or config.llm_keyword_model,
                    )
                    save_keyword_cache(cache)
                    logger.info("Translated keywords to %s using LLM", language_name)
                except Exception as exc:
                    logger.warning("LLM keyword translation failed for %s: %s", language_name, exc)
            else:
                logger.warning("No translation available for %s, using English terms", language_name)

        try:
            query_start_date = start_date.strftime("%Y-%m-%d") if start_date else None
            query_end_date = end_date.strftime("%Y-%m-%d")

            cache_args = {
                "cache": search_cache,
                "provider": selected_provider,
                "jurisdiction": jurisdiction,
                "start_date": query_start_date,
                "end_date": query_end_date,
                "positive_keywords": final_include_terms,
                "negative_keywords": final_exclude_terms,
                "patent_status_filter": patent_status_filter,
                "language": language_code,
                "limit": limit,
            }
            cached_result = None
            checkpoint = None
            cache_load_elapsed = 0.0
            if not force_refresh_search:
                _emit_progress(
                    progress_callback,
                    status_text=f"Reading the saved {language_name} search…",
                    progress_percent=max(8, base_pct),
                    total_scanned=len(all_results),
                )
            if force_refresh_search:
                discard_search_checkpoint(**cache_args, including_full_text=True)
            else:
                def _on_cache_read(
                    count: int,
                    _base_pct: int = base_pct,
                    _lang_name: str = language_name,
                ) -> None:
                    _emit_progress(
                        progress_callback,
                        status_text=f"Reading saved {_lang_name} patents ({count:,})",
                        progress_percent=max(8, _base_pct),
                        total_scanned=count,
                    )

                cache_load_started = time.monotonic()
                cached_result = get_cached_search_results(
                    **cache_args,
                    slim=True,
                    on_progress=_on_cache_read,
                )
                cache_load_elapsed = time.monotonic() - cache_load_started
                if cached_result is None:
                    checkpoint = load_search_checkpoint(**cache_args, include_records=False)
            restored_count = int(checkpoint["record_count"]) if checkpoint else 0

            keyword_progress = {
                "completed": 0,
                "total": max(1, len(final_include_terms)),
            }

            def _on_keyword_search_progress(
                event: dict[str, Any],
                _kw_progress: dict[str, int] = keyword_progress,
                _base_pct: int = base_pct,
                _lang_name: str = language_name,
            ) -> None:
                _kw_progress["completed"] = int(
                    event.get("completed", _kw_progress["completed"])
                )
                _kw_progress["total"] = max(
                    1, int(event.get("total", _kw_progress["total"]))
                )
                keyword = str(event.get("keyword", ""))
                message = str(event.get("message", ""))
                keyword_short = f"{keyword[:32]}..." if len(keyword) > 35 else keyword
                progress_within_lang = _kw_progress["completed"] / _kw_progress["total"]
                pct = _base_pct + int(progress_within_lang * (25 / total_langs))

                if message:
                    status_text = f"Searching {_lang_name}: {message}"
                else:
                    status_text = (
                        f"Searching {_lang_name}: keyword "
                        f"{_kw_progress['completed']}/{_kw_progress['total']}"
                    )
                    if keyword_short:
                        status_text += f" ({keyword_short})"

                fetched_now = int(event.get("completed") or 0)
                _emit_progress(
                    progress_callback,
                    status_text=status_text,
                    progress_percent=pct,
                    total_scanned=max(len(all_results), fetched_now),
                )

            extend_from: dict[str, Any] | None = None
            fresh_total: int | None = None
            if (
                cached_result is not None
                and isinstance(primary_connector, LensConnector)
                and primary_enabled
                and not score_cached_only
            ):
                cached_total = int(cached_result.get("total_from_api") or 0)
                try:
                    fresh_total = asyncio.run(
                        primary_connector.count_results(
                            jurisdiction=jurisdiction,
                            start_date=query_start_date,
                            end_date=query_end_date,
                            positive_keywords=final_include_terms,
                            negative_keywords=final_exclude_terms,
                            patent_status_filter=patent_status_filter,
                            language=language_code,
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "Lens count check failed for %s; using the saved search: %s",
                        language_name,
                        exc,
                    )
                    fresh_total = None
                resume_date, _saved_ids = cached_search_frontier(
                    list(cached_result.get("data") or [])
                )
                if (
                    search_refresh_action(cached_total, fresh_total) == "extend"
                    and resume_date is None
                    and cached_result.get("data")
                ):
                    logger.warning(
                        "Saved %s search has no publication date; keeping it",
                        language_name,
                    )
                    fresh_total = cached_total
                if search_refresh_action(cached_total, fresh_total) == "extend":
                    extend_from = cached_result
                    cached_result = None
                    added = int(fresh_total or 0) - cached_total
                    _emit_progress(
                        progress_callback,
                        status_text=(
                            f"Lens has {added:,} {language_name} patents since the saved search. "
                            "Downloading those."
                        ),
                        progress_percent=base_pct + 2,
                        total_scanned=len(all_results) + cached_total,
                    )

            if cached_result is not None:
                logger.info(
                    "Loaded cached search results for %s (%d results) in %.2f seconds",
                    language_name,
                    len(cached_result.get("data", [])),
                    cache_load_elapsed,
                )
                search_result = cached_result
                provider_used = search_result.get("provider_used", selected_provider)
                fallback_reason = search_result.get("fallback_reason")
            else:
                if restored_count:
                    _emit_progress(
                        progress_callback,
                        status_text=(
                            f"Restored {restored_count:,} saved {language_name} patents; "
                            "continuing search"
                        ),
                        progress_percent=base_pct + 2,
                        total_scanned=len(all_results) + restored_count,
                    )

                def _on_search_batch(
                    records: list[dict[str, Any]],
                    meta: dict[str, Any],
                    _cache_args: dict[str, Any] = cache_args,
                ) -> None:
                    append_search_checkpoint(
                        **_cache_args,
                        records=records,
                        fetched_ids=list(meta.get("fetched_ids") or []),
                        total_from_api=int(meta.get("total_from_api") or 0),
                        resume_from_date=meta.get("resume_from_date"),
                    )
                    for record in records:
                        release_patent_full_text(record)
                    _persist_active_search()
                    if stop_event is not None and stop_event.is_set():
                        raise SearchStopped()

                lens_resume: dict[str, Any] = {}
                if isinstance(primary_connector, LensConnector):
                    resume_from_date = (
                        checkpoint.get("resume_from_date") if checkpoint else None
                    )
                    skip_ids = set(checkpoint["fetched_ids"]) if checkpoint else set()
                    known_total = int(checkpoint["total_from_api"]) if checkpoint else None
                    if extend_from is not None:
                        frontier, saved_ids = cached_search_frontier(
                            list(extend_from.get("data") or [])
                        )
                        skip_ids.update(saved_ids)
                        if frontier and (
                            resume_from_date is None or frontier > str(resume_from_date)
                        ):
                            resume_from_date = frontier
                        partial = load_search_checkpoint(**cache_args, include_records=False)
                        if partial:
                            skip_ids.update(str(item) for item in partial.get("fetched_ids") or [])
                            partial_date = partial.get("resume_from_date")
                            if partial_date and (
                                resume_from_date is None or str(partial_date) > str(resume_from_date)
                            ):
                                resume_from_date = str(partial_date)
                        known_total = fresh_total
                    lens_resume = {
                        "resume_from_date": resume_from_date,
                        "skip_ids": skip_ids,
                        "known_total": known_total,
                        "on_batch": _on_search_batch,
                    }

                if score_cached_only:
                    result_bundle.warnings.append(
                        f"No saved {language_name} search to browse."
                    )
                    continue

                if not primary_enabled and not fallback_enabled:
                    result_bundle.warnings.append(
                        f"No cached {language_name} search and live providers are disabled. "
                        "Enable Lens or EPO OPS fallback at the top of the page to download it."
                    )
                    continue

                cache_complete = True
                try:
                    if not primary_enabled:
                        raise RuntimeError(f"{selected_provider.upper()} provider is disabled.")
                    search_result = asyncio.run(
                        primary_connector.search_by_jurisdiction(
                            jurisdiction=jurisdiction,
                            start_date=query_start_date,
                            end_date=query_end_date,
                            positive_keywords=final_include_terms,
                            negative_keywords=final_exclude_terms,
                            patent_status_filter=patent_status_filter,
                            language=language_code,
                            limit=limit,
                            progress_callback=_on_keyword_search_progress,
                            **lens_resume,
                        )
                    )
                    provider_used = selected_provider
                    fallback_reason = None
                except SearchStopped:
                    result_bundle.paused = True
                    result_bundle.warnings.append(
                        "Search stopped. Saved patents stay on disk. Run search again to continue."
                    )
                    return result_bundle
                except Exception as primary_exc:
                    saved = load_search_checkpoint(**cache_args, include_records=False)
                    saved_count = int(saved["record_count"]) if saved else 0
                    fatal = any(
                        f"Lens API error {code}" in str(primary_exc) for code in ("400", "401", "403")
                    )
                    if saved_count and isinstance(primary_connector, LensConnector) and not fatal:
                        logger.warning(
                            "Lens search for %s stopped after saving %d patents: %s",
                            language_name,
                            saved_count,
                            primary_exc,
                        )
                        result_bundle.paused = True
                        result_bundle.warnings.append(
                            f"{language_name} search paused with {saved_count:,} patents saved. "
                            "Continuing from the last save."
                        )
                        _emit_progress(
                            progress_callback,
                            status_text=(
                                f"Saved {saved_count:,} {language_name} patents. Continuing search..."
                            ),
                            progress_percent=base_pct,
                            total_scanned=len(all_results) + saved_count,
                        )
                        return result_bundle
                    else:
                        if not fallback_enabled:
                            raise RuntimeError(
                                f"Primary provider ({selected_provider.upper()}) unavailable/failed "
                                f"({primary_exc}) and fallback provider ({fallback_provider.upper()}) is disabled."
                            )
                        logger.warning(
                            "Primary provider (%s) failed for %s: %s. Trying fallback provider.",
                            selected_provider,
                            language_name,
                            primary_exc,
                        )
                        try:
                            search_result = asyncio.run(
                                fallback_connector.search_by_jurisdiction(
                                    jurisdiction=jurisdiction,
                                    start_date=query_start_date,
                                    end_date=query_end_date,
                                    positive_keywords=final_include_terms,
                                    negative_keywords=final_exclude_terms,
                                    patent_status_filter=patent_status_filter,
                                    language=language_code,
                                    limit=limit,
                                    progress_callback=_on_keyword_search_progress,
                                )
                            )
                            provider_used = fallback_provider
                            fallback_reason = str(primary_exc)
                        except Exception as fallback_exc:
                            raise RuntimeError(
                                "Primary provider failed and fallback provider also failed. "
                                f"Primary error: {primary_exc} | Fallback error: {fallback_exc}"
                            ) from fallback_exc

                if cached_result is None:
                    search_result["provider_used"] = provider_used
                    if fallback_reason:
                        search_result["fallback_reason"] = fallback_reason
                    if extend_from is not None:
                        # Keep the saved patents. The checkpoint holds only the new pages,
                        # and saving merges those pages onto this list.
                        search_result["data"] = list(extend_from.get("data") or [])
                        if fresh_total is not None:
                            search_result["total_from_api"] = fresh_total
                    if cache_complete:
                        _emit_progress(
                            progress_callback,
                            status_text=f"Saving {language_name} search cache...",
                            progress_percent=base_pct + int(28 / total_langs),
                            total_scanned=len(all_results) + len(search_result.get("data") or []),
                        )
                        set_cached_search_results(
                            **cache_args,
                            results=search_result,
                        )

            result_bundle.result_files.append(cached_search_filename(**cache_args))
            patents = search_result.get("data", [])
            added_count = 0
            duplicate_count = 0

            for patent in patents:
                rid = (
                    patent.get("record_id")
                    or patent.get("lens_id")
                    or patent.get("epo_id")
                    or "UNKNOWN"
                )
                patent.setdefault("record_id", rid)
                patent.setdefault("lens_id", None)
                patent.setdefault("epo_id", None)
                patent.setdefault("provider_name", provider_used)
                patent.setdefault("provider_record_id", rid)
                patent.setdefault("search_language", language_name)
                patent.setdefault("is_fallback", provider_used != selected_provider)
                if fallback_reason:
                    patent.setdefault("fallback_reason", fallback_reason)

                if rid != "UNKNOWN" and rid in seen_record_ids:
                    duplicate_count += 1
                    continue
                if rid != "UNKNOWN":
                    seen_record_ids.add(rid)
                all_results.append(patent)
                added_count += 1

            diagnostics_entry = {
                "language": language_name,
                "provider": provider_used,
                "fallback_used": provider_used != selected_provider,
                "fallback_reason": fallback_reason,
                "from_cache": cached_result is not None,
                "query": search_result.get("query"),
                "query_strategy": search_result.get("query_strategy", "primary"),
                "endpoint_used": search_result.get("endpoint_used"),
                "total_available": search_result.get("total_available")
                or search_result.get("total_from_api"),
                "filtered_total": search_result.get("filtered_total", len(patents)),
                "added_unique": added_count,
                "duplicates_skipped": duplicate_count,
            }
            search_diagnostics.append(diagnostics_entry)

            _emit_progress(
                progress_callback,
                status_text=f"Search complete for {language_name} ({added_count} unique results)",
                progress_percent=10 + int((lang_idx + 1) * (35 / total_langs)),
                total_scanned=len(all_results),
            )

        except Exception as exc:
            logger.error("Search failed for %s: %s", language_name, exc)
            result_bundle.errors.append(f"Search failed for {language_name}: {exc}")
            continue

    result_bundle.raw_results = all_results
    result_bundle.search_diagnostics = search_diagnostics

    if result_bundle.paused:
        return result_bundle

    if stop_event is not None and stop_event.is_set():
        result_bundle.paused = True
        result_bundle.warnings.append(
            "Search stopped. Saved patents stay on disk. Run search again to continue."
        )
        return result_bundle

    if not all_results:
        result_bundle.warnings.append(
            "No patents found matching your criteria across all selected languages."
        )
        if not score_cached_only:
            clear_active_search()
        return result_bundle

    _emit_progress(
        progress_callback,
        status_text=(
            f"Loading saved scores for {len(all_results):,} patents"
            if score_cached_only
            else f"Scoring {len(all_results)} patents with {chosen_scoring_model} ({chosen_scoring_thinking})"
        ),
        progress_percent=50,
        total_scanned=len(all_results),
    )

    reviewed_ids: set[str] = set()
    if discard_low_signal:
        all_rids = [
            str(r.get("record_id") or r.get("lens_id") or r.get("epo_id") or "")
            for r in all_results
        ]
        reviewed_ids = set(get_reviews_map([rid for rid in all_rids if rid]).keys())

    counts = {"high": 0, "medium": 0, "low": 0}
    seen_score_ids: set[str] = set()
    loaded: list[PatentAssessment] = []
    last_publish = 0.0

    def _on_analysis_progress(
        completed: int,
        total: int,
        msg: str,
        assessment: PatentAssessment | None,
    ) -> None:
        nonlocal last_publish
        from project_aether.services.search_job import publish_live_assessments

        if assessment is not None and assessment.record_id not in seen_score_ids:
            seen_score_ids.add(assessment.record_id)
            if assessment.intelligence_value == "HIGH":
                counts["high"] += 1
            elif assessment.intelligence_value == "MEDIUM":
                counts["medium"] += 1
            else:
                counts["low"] += 1
            keep_live = (
                not discard_low_signal
                or assessment.intelligence_value in ("HIGH", "MEDIUM")
                or assessment.record_id in reviewed_ids
            )
            if keep_live:
                loaded.append(assessment)
        now = time.monotonic()
        if now - last_publish >= 1.0 or completed >= total:
            publish_live_assessments(loaded)
            last_publish = now
        pct = 50 + int((completed / total) * 45) if total > 0 else 50
        _emit_progress(
            progress_callback,
            status_text=msg,
            progress_percent=pct,
            total_scanned=total,
            high_count=counts["high"],
            medium_count=counts["medium"],
            low_count=counts["low"],
        )

    batch = analyst.analyze_batch(
        all_results,
        progress_callback=_on_analysis_progress,
        stop_event=stop_event,
        cache_only=score_cached_only,
        discard_low=discard_low_signal and score_cached_only,
        keep_low_ids=reviewed_ids if discard_low_signal else None,
    )
    used_uncalibrated_fallback = False
    partial_uncalibrated_fallback = False
    if score_cached_only and calibration_block and not batch.stopped:
        from project_aether.agents.analyst import BatchScoreResult, _scoring_text

        first_total = (
            sum(batch.counts.values()) if batch.counts is not None else len(batch.assessments)
        )
        if batch.matched_ids:
            unmatched_results = [
                record
                for record in all_results
                if _scoring_text(record)[0] not in batch.matched_ids
            ]
        else:
            unmatched_results = all_results if first_total == 0 else []

        if unmatched_results:
            if first_total == 0:
                logger.info(
                    "No cached scores matched with calibration examples; retrying cache lookup without calibration."
                )
            else:
                logger.info(
                    "Matched %d/%d cached scores with calibration examples; checking %d remaining patents without calibration.",
                    first_total,
                    len(all_results),
                    len(unmatched_results),
                )
            from project_aether.core.llm_scoring import apply_prompt_placeholders
            from project_aether.core.scoring_cache import prompt_hash

            analyst.calibration_examples = ""
            analyst._resolved_system_prompt = apply_prompt_placeholders(
                analyst.scoring_system_prompt,
                analyst.positive_groups,
                analyst.false_positive_keywords,
                calibration_examples="",
            )
            analyst._prompt_hash = prompt_hash(analyst._resolved_system_prompt)
            fallback_batch = analyst.analyze_batch(
                unmatched_results,
                progress_callback=_on_analysis_progress,
                stop_event=stop_event,
                cache_only=True,
                discard_low=discard_low_signal,
                keep_low_ids=reviewed_ids if discard_low_signal else None,
            )
            fallback_total = (
                sum(fallback_batch.counts.values())
                if fallback_batch.counts is not None
                else len(fallback_batch.assessments)
            )
            if fallback_total > 0 or fallback_batch.assessments or first_total == 0:
                merged_assessments = analyst._assessments_in_record_order(
                    all_results,
                    list(batch.assessments) + list(fallback_batch.assessments),
                )
                merged_counts = None
                if batch.counts is not None and fallback_batch.counts is not None:
                    merged_counts = {
                        "high": int(batch.counts["high"]) + int(fallback_batch.counts["high"]),
                        "medium": int(batch.counts["medium"]) + int(fallback_batch.counts["medium"]),
                        "low": int(batch.counts["low"]) + int(fallback_batch.counts["low"]),
                    }
                batch = BatchScoreResult(
                    assessments=merged_assessments,
                    stopped=batch.stopped or fallback_batch.stopped,
                    counts=merged_counts,
                    matched_ids=set(batch.matched_ids) | set(fallback_batch.matched_ids),
                )
                used_uncalibrated_fallback = True
                partial_uncalibrated_fallback = first_total > 0
    assessments = batch.assessments
    partial = bool(batch.stopped or batch.quota_message or batch.unscored_count or score_cached_only)
    if partial and len(assessments) == len(all_results) and not batch.quota_message and not batch.unscored_count:
        partial = False
    if partial:
        if batch.quota_message:
            note = (
                f"{batch.quota_message} {len(assessments):,} of {len(all_results):,} patents "
                "are ready to browse. Run search again to continue."
            )
        elif batch.unscored_count:
            note = (
                f"Showing {len(assessments):,} scored of {len(all_results):,} patents "
                f"({batch.unscored_count:,} unscored). Enable **Google Gemini** and **Scoring** "
                "at the top of the page and run again to score the rest."
            )
        else:
            scored_total = (
                sum(batch.counts.values()) if batch.counts is not None else len(assessments)
            )
            note = (
                f"Scored {scored_total:,} of {len(all_results):,} patents. "
                "Search Results and Detailed Analysis show these. Run search again to continue."
            )
            if used_uncalibrated_fallback:
                if partial_uncalibrated_fallback:
                    note += " (Loaded remaining saved scores generated without calibration examples.)"
                else:
                    note += " (Loaded saved scores generated without calibration examples.)"
        result_bundle.scoring_note = note
        result_bundle.warnings.append(note)
    dashboard = generator.create_dashboard_artifact(
        assessments=[a.to_dict() for a in assessments],
        jurisdictions=[jurisdiction] if jurisdiction else ["ALL"],
    )
    if batch.counts is not None and discard_low_signal and score_cached_only:
        total_n = int(batch.counts["high"]) + int(batch.counts["medium"]) + int(batch.counts["low"])
        dashboard.total_patents_searched = total_n
        dashboard.high_priority_count = int(batch.counts["high"])
        dashboard.medium_priority_count = int(batch.counts["medium"])
        dashboard.low_priority_count = int(batch.counts["low"])
    if discard_low_signal:
        assessments = [
            a
            for a in assessments
            if a.intelligence_value in ("HIGH", "MEDIUM") or a.record_id in reviewed_ids
        ]

    if result_bundle.scoring_note is None:
        _emit_progress(
            progress_callback,
            status_text="Completed",
            progress_percent=100,
            total_scanned=dashboard.total_patents_searched,
            high_count=dashboard.high_priority_count,
            medium_count=dashboard.medium_priority_count,
            low_count=dashboard.low_priority_count,
        )

    result_bundle.assessments = assessments
    result_bundle.dashboard = dashboard
    if result_bundle.scoring_note is None:
        clear_active_search()
    return result_bundle


def load_interrupted_search() -> dict[str, Any] | None:
    """Return the arguments for a search that was interrupted before it finished."""
    spec = load_active_search()
    if not spec:
        return None
    for key in ("start_date", "end_date"):
        if spec.get(key):
            spec[key] = datetime.fromisoformat(spec[key])
    return spec
