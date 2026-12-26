"""
Project Aether - Patent Intelligence Workbench
Main Streamlit application entry point.
"""

import logging

import streamlit as st

from project_aether.agents.analyst import (
    AnalystAgent,
    merge_reevaluated_assessments,
    patents_for_reevaluation,
)
from project_aether.core.config import get_config
from project_aether.core.keyword_helpers import get_active_english_keywords
from project_aether.core.keyword_translation import (
    get_history_entries,
    load_keyword_cache,
)
from project_aether.core.llm import (
    SUPPORTED_MODELS,
    THINKING_LEVELS,
    QuotaExhaustedError,
)
from project_aether.core.llm_scoring import (
    DEFAULT_SCORING_SYSTEM_PROMPT,
    format_usd_amount,
    typical_reevaluation_cost_usd,
)
from project_aether.core.log_stream import install_log_stream_handler
from project_aether.core.reviews import (
    build_calibration_prompt_block,
    import_reviews_json,
    list_reviews,
)
from project_aether.core.scoring_cache import (
    clear_scoring_cache,
    get_scoring_cache_stats,
)
from project_aether.core.search_cache import (
    clear_active_search,
    clear_search_cache,
    get_search_cache_stats,
    load_slim_patents,
)
from project_aether.core.translation_service import (
    clear_translation_cache,
    get_translation_cache_stats,
)
from project_aether.services.cache_seed import (
    discover_all_drive_seeds,
    discover_cache_seeds,
    download_cache_seeds,
    format_bootstrap_button_label,
    latest_modified_date,
    local_cache_summary,
)
from project_aether.services.search import load_interrupted_search
from project_aether.services.search_job import (
    live_assessments,
    request_search_stop,
    search_job_running,
    search_job_view,
    start_search_job,
    take_search_job_result,
)
from project_aether.services.startup_snapshot import (
    compute_cache_signature,
    load_startup_snapshot,
    save_startup_snapshot,
)
from project_aether.tools.inpadoc import INPADOC_CODES
from project_aether.ui.analysis import render_deep_dive_tab
from project_aether.ui.dashboard import (
    render_dashboard_metrics,
    render_dashboard_progress,
    show_placeholder_dashboard,
)
from project_aether.ui.logs import render_live_logs_tab
from project_aether.ui.results import render_results_tab
from project_aether.ui.reviews import render_reviews_tab
from project_aether.ui.sidebar import render_sidebar
from project_aether.ui.styles import inject_global_styles
from project_aether.utils.artifacts import ArtifactGenerator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    force=True,
    handlers=[logging.StreamHandler()],
)
for _noisy_logger in (
    "httpcore",
    "httpcore2",
    "httpx",
    "httpx2",
    "google_genai",
    "google_genai.models",
    "urllib3",
    "asyncio",
):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)
logger = logging.getLogger("ProjectAether")

install_log_stream_handler(max_entries=10000, level=logging.INFO)
logging.getLogger("LensConnector").setLevel(logging.INFO)
logging.getLogger("EPOConnector").setLevel(logging.INFO)

JURISDICTION_MAP = {
    "All": "ALL",
    "European Patents": "EP",
    "China": "CN",
    "Japan": "JP",
    "United States": "US",
    "Germany": "DE",
    "Republic of Korea": "KR",
    "United Kingdom": "GB",
    "France": "FR",
    "Canada": "CA",
    "Russia": "RU",
    "Poland": "PL",
    "Romania": "RO",
    "Czech Republic": "CZ",
    "Netherlands": "NL",
    "Spain": "ES",
    "Italy": "IT",
    "Sweden": "SE",
    "Norway": "NO",
    "Finland": "FI",
    "Hungary": "HU",
}

LANGUAGE_MAP = {
    "English": "EN",
    "German": "DE",
    "Chinese": "ZH",
    "Japanese": "JA",
    "Korean": "KO",
    "French": "FR",
    "Russian": "RU",
    "Spanish": "ES",
    "Portuguese": "PT",
    "Italian": "IT",
    "Swedish": "SV",
    "Norwegian": "NO",
    "Finnish": "FI",
    "Polish": "PL",
    "Romanian": "RO",
    "Czech": "CS",
    "Dutch": "NL",
    "Arabic": "AR",
    "Hungarian": "HU",
}

st.set_page_config(
    page_title="Project Aether",
    page_icon="A",
    layout="wide",
    initial_sidebar_state="collapsed",
)

inject_global_styles()


def _init_session_state() -> None:
    cfg = get_config()
    defaults = {
        "keyword_cache": load_keyword_cache(),
        "keyword_config": {"English": {"positive": [], "negative": []}},
        "keyword_widget_version": 0,
        "relevance_threshold": 40,
        "high_priority_threshold": 70,
        "patents_per_language": 1000,
        "use_calibration_examples": True,
        "llm_scoring_model": cfg.llm_scoring_model,
        "llm_scoring_thinking_level": cfg.llm_scoring_thinking_level,
        "llm_keyword_model": cfg.llm_keyword_model,
        "llm_keyword_thinking_level": cfg.llm_keyword_thinking_level,
        "llm_translation_model": cfg.llm_translation_model,
        "llm_translation_thinking_level": cfg.llm_translation_thinking_level,
        "llm_brief_model": cfg.llm_brief_model,
        "llm_brief_thinking_level": cfg.llm_brief_thinking_level,
        "llm_advisor_model": cfg.llm_advisor_model,
        "llm_advisor_thinking_level": cfg.llm_advisor_thinking_level,
        "llm_scoring_system_prompt": DEFAULT_SCORING_SYSTEM_PROMPT,
        "lens_enabled": False,
        "epo_enabled": False,
        "gemini_enabled": True,
        "scoring_enabled": False,
        "discard_low_signal": True,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

    if "keyword_set_loaded" not in st.session_state:
        cache = st.session_state["keyword_cache"]
        history_entries = get_history_entries(cache)
        if history_entries:
            most_recent = history_entries[0]
            st.session_state["keyword_config"].setdefault("English", {})["positive"] = most_recent.get("include", [])
            st.session_state["keyword_config"].setdefault("English", {})["negative"] = most_recent.get("exclude", [])
            st.session_state["keyword_set_name"] = most_recent.get("label", "")
            st.session_state["keyword_set_mode"] = "UPDATE"
            st.session_state["keyword_set_update_id"] = most_recent.get("id")
            st.session_state["keyword_set_original_include"] = most_recent.get("include", [])
            st.session_state["keyword_set_original_exclude"] = most_recent.get("exclude", [])
        else:
            st.session_state["keyword_set_mode"] = "SAVE"
            st.session_state["keyword_set_update_id"] = None
            st.session_state["keyword_set_original_include"] = []
            st.session_state["keyword_set_original_exclude"] = []
        st.session_state["keyword_set_loaded"] = True


def _model_select(label: str, state_key: str) -> None:
    current = st.session_state.get(state_key, SUPPORTED_MODELS[0])
    options = list(SUPPORTED_MODELS)
    if current not in options:
        options.insert(0, current)
    st.selectbox(label, options=options, key=state_key)


def _thinking_select(label: str, state_key: str) -> None:
    current = st.session_state.get(state_key, "low")
    options = list(THINKING_LEVELS)
    if current not in options:
        st.session_state[state_key] = options[0]
    st.selectbox(label, options=options, key=state_key)


def _render_masthead(config) -> None:
    primary = config.normalized_patent_provider
    secondary = "lens" if primary == "epo" else "epo"
    labels = {"epo": "EPO OPS", "lens": "Lens", "gemini": "Google Gemini", "scoring": "Scoring"}
    available = {
        "epo": config.is_epo_configured,
        "lens": config.is_lens_configured,
        "gemini": config.is_llm_configured,
        "scoring": config.is_llm_configured,
    }
    enabled_keys = {
        "epo": "epo_enabled",
        "lens": "lens_enabled",
        "gemini": "gemini_enabled",
        "scoring": "scoring_enabled",
    }

    def _toggle_provider(provider: str) -> None:
        key = enabled_keys[provider]
        if not available[provider]:
            st.session_state[key] = False
            st.toast(f"{labels[provider]} credentials are not configured.", icon="⚠️")
            return
        st.session_state[key] = not bool(st.session_state.get(key, False))

    def _is_on(provider: str) -> bool:
        if provider == "scoring":
            return (
                bool(st.session_state.get("scoring_enabled", False))
                and bool(st.session_state.get("gemini_enabled", False))
                and available["scoring"]
            )
        return bool(st.session_state.get(enabled_keys[provider], False)) and available[provider]

    with st.container(key="aether_masthead"):
        left, right = st.columns([1.3, 1.7], vertical_alignment="center")
        with left:
            st.markdown(
                '<div class="aether-brand"><span class="aether-wordmark">Project Aether</span></div>',
                unsafe_allow_html=True,
            )
        with right, st.container(key="aether_masthead_status"):
            p_on = _is_on(primary)
            with st.container(key=f"toggle_dot_{primary}_{'on' if p_on else 'off'}"):
                st.button(
                    labels[primary],
                    key=f"toggle_provider_{primary}",
                    on_click=_toggle_provider,
                    args=(primary,),
                    help=(
                        f"{labels[primary]} is {'enabled' if p_on else 'disabled'}. "
                        "Click to toggle live API calls."
                    ),
                )
            s_on = _is_on(secondary)
            with st.container(key=f"toggle_dot_{secondary}_{'on' if s_on else 'off'}"):
                st.button(
                    f"{labels[secondary]} fallback",
                    key=f"toggle_provider_{secondary}",
                    on_click=_toggle_provider,
                    args=(secondary,),
                    help=(
                        f"{labels[secondary]} fallback is {'enabled' if s_on else 'disabled'}. "
                        "Click to toggle live fallback API calls."
                    ),
                )
            g_on = _is_on("gemini")
            with st.container(key=f"toggle_dot_gemini_{'on' if g_on else 'off'}"):
                st.button(
                    labels["gemini"],
                    key="toggle_provider_gemini",
                    on_click=_toggle_provider,
                    args=("gemini",),
                    help=(
                        f"{labels['gemini']} is {'enabled' if g_on else 'disabled'}. "
                        "Controls translations, query advice, and technical brief generation."
                    ),
                )
            sc_on = _is_on("scoring")
            with st.container(key=f"toggle_dot_scoring_{'on' if sc_on else 'off'}"):
                st.button(
                    labels["scoring"],
                    key="toggle_provider_scoring",
                    on_click=_toggle_provider,
                    args=("scoring",),
                    help=(
                        f"Gemini scoring is {'enabled' if sc_on else 'disabled'}. "
                        "Click to toggle live Gemini patent scoring calls (cached scores always load)."
                    ),
                )


def _apply_score_run(selected: list, *, ignore_cache: bool, merge: bool, verb: str) -> None:
    """Score the selected patents and store the dashboard rows."""
    existing = list(st.session_state.get("assessments") or [])
    cal = build_calibration_prompt_block() if st.session_state["use_calibration_examples"] else ""
    analyst = AnalystAgent(
        keyword_config=st.session_state["keyword_config"],
        scoring_system_prompt=st.session_state["llm_scoring_system_prompt"],
        scoring_model=st.session_state["llm_scoring_model"],
        scoring_thinking_level=st.session_state["llm_scoring_thinking_level"],
        relevance_threshold=st.session_state["relevance_threshold"],
        high_threshold=st.session_state["high_priority_threshold"],
        calibration_examples=cal,
        enable_gemini=bool(st.session_state.get("gemini_enabled", False)) and get_config().is_llm_configured,
        enable_scoring=bool(st.session_state.get("scoring_enabled", False))
        and bool(st.session_state.get("gemini_enabled", False))
        and get_config().is_llm_configured,
    )
    working = "Re-evaluating" if ignore_cache else "Re-scoring"
    with st.spinner(f"{working} {len(selected):,} patents..."):
        updated_batch = analyst.analyze_batch(selected, ignore_cache=ignore_cache)
    if updated_batch.quota_message:
        st.error(updated_batch.quota_message)
    updated = updated_batch.assessments
    assessments = merge_reevaluated_assessments(existing, updated) if merge else updated
    st.session_state["assessments"] = assessments
    st.session_state["dashboard"] = ArtifactGenerator().create_dashboard_artifact(
        assessments=[item.to_dict() for item in assessments],
        jurisdictions=["ALL"],
    )
    st.success(f"{verb} {len(updated):,} patents.")
    st.rerun(scope="app")


@st.fragment
def _render_reevaluate_panel() -> None:
    """Range slider and price. Moving a handle reruns this panel and refreshes the price."""
    existing = list(st.session_state.get("assessments") or [])
    medium_floor = round(float(st.session_state.get("relevance_threshold", 40)))
    medium_floor = min(100, max(0, medium_floor))
    current_range = st.session_state.get("reevaluate_score_range")
    has_valid_range = (
        isinstance(current_range, (tuple, list))
        and len(current_range) == 2
        and all(isinstance(v, (int, float)) for v in current_range)
    )
    if st.session_state.get("_reevaluate_range_anchor") != medium_floor or not has_valid_range:
        st.session_state["reevaluate_score_range"] = (max(0, medium_floor - 10), 100)
        st.session_state["_reevaluate_range_anchor"] = medium_floor
    score_min, score_max = st.slider(
        "Scores to re-evaluate",
        min_value=0,
        max_value=100,
        key="reevaluate_score_range",
        help=(
            "Patents whose current score is inside this range are sent to Gemini again. "
            "The handles start 10 points below the medium line and at 100."
        ),
    )
    in_range = sum(
        1
        for assessment in existing
        if score_min <= float(getattr(assessment, "relevance_score", -1.0)) <= score_max
    )
    calibration_on = bool(st.session_state.get("use_calibration_examples"))
    reevaluate_cost = format_usd_amount(
        typical_reevaluation_cost_usd(in_range, calibration=calibration_on)
    )
    st.caption(f"{in_range:,} patents between {score_min} and {score_max}.")
    if not st.button(f"Re-evaluate for {reevaluate_cost}", disabled=not in_range):
        return
    if not existing:
        st.warning("Score the search once before re-evaluating a score range.")
        return
    try:
        selected = patents_for_reevaluation(
            load_slim_patents(st.session_state.get("search_result_files") or []),
            existing,
            score_min=score_min,
            score_max=score_max,
        )
    except QuotaExhaustedError as exc:
        st.error(str(exc))
        return
    if not selected:
        st.warning("No current scores are inside this range.")
        return
    try:
        _apply_score_run(selected, ignore_cache=True, merge=True, verb="Re-evaluated")
    except QuotaExhaustedError as exc:
        st.error(str(exc))


@st.cache_resource(show_spinner=False)
def _cached_startup_snapshot(signature: str) -> dict | None:
    _ = signature
    return load_startup_snapshot(require_fresh=True)


def _apply_finished_search_job() -> bool:
    """Store a finished background search in the session. Returns True when there was one."""
    result, error = take_search_job_result()
    if result is None and error is None:
        return False
    errors = [error] if error else []
    warnings: list[str] = []
    if result is not None:
        errors.extend(result.errors)
        warnings.extend(result.warnings)
        st.session_state["keyword_cache"] = result.keyword_cache
        st.session_state["search_result_files"] = result.result_files
        st.session_state["search_diagnostics"] = result.search_diagnostics
        st.session_state["scoring_note"] = result.scoring_note or ""
        if result.assessments or result.dashboard is not None:
            st.session_state["assessments"] = result.assessments
            st.session_state["dashboard"] = result.dashboard
            if result.assessments and st.session_state.get("discard_low_signal", True) and not result.paused:
                save_startup_snapshot(
                    dashboard=result.dashboard,
                    assessments=result.assessments,
                    scoring_note=result.scoring_note or "",
                    warnings=result.warnings,
                    result_files=result.result_files,
                )
    st.session_state["search_errors"] = errors
    st.session_state["search_warnings"] = warnings
    return True


@st.fragment(run_every=2)
def _watch_running_search() -> None:
    """Refresh the progress line every 2 seconds without redrawing the rest of the app."""
    view = search_job_view()
    if not view.running:
        if _apply_finished_search_job():
            st.rerun(scope="app")
        return
    if view.progress is not None:
        render_dashboard_progress(view.progress)
    else:
        st.info("Starting the search.")
    st.button(
        "Stop and browse scored patents",
        type="primary",
        on_click=request_search_stop,
        key="stop_scoring_button",
    )
    st.caption(
        "Scoring stops after the patents already sent to Gemini. "
        "Saved scores stay available in Search Results and Detailed Analysis."
    )


@st.dialog("Replace the cache files")
def _bootstrap_cache_dialog(kind: str) -> None:
    """Discover shared Drive files and warn before replacing local files."""
    try:
        seeds = discover_cache_seeds(kind)
    except Exception as exc:
        st.error(f"Could not list shared Google Drive files: {exc}")
        if st.button("Close", width="stretch"):
            st.session_state.pop("cache_seed_confirm", None)
            st.rerun()
        return

    count = len(seeds)
    unit = "file" if count == 1 else "files"
    latest_date = latest_modified_date(seeds)
    date_note = f", last modified {latest_date}" if latest_date else ""

    if kind == "search":
        st.warning(
            f"This downloads **{count} search cache {unit}**{date_note} from the shared "
            "Google Drive folder and replaces any matching files on this server. "
            "Later runs reuse those patents instead of downloading them from Lens again. "
            "Reviewer grades in the database are not changed."
        )
    elif kind == "translation":
        st.warning(
            f"This replaces the translation cache on this server with the shared "
            f"**translation_cache.jsonl**{date_note} from Google Drive. "
            "Saved English translations are reused without calling Gemini again. "
            "Reviewer grades in the database are not changed."
        )
    else:
        st.warning(
            f"This replaces the scoring cache on this server with the shared "
            f"**scoring_cache.jsonl**{date_note} from Google Drive. "
            "A patent is not sent to Gemini again when its saved score matches the current "
            "instructions. Reviewer grades in the database are not changed."
        )
    replace, cancel = st.columns(2)
    if replace.button(f"Download {count} {unit}", type="primary", width="stretch"):
        st.session_state["cache_seed_run"] = seeds
        st.session_state.pop("cache_seed_confirm", None)
        st.rerun()
    if cancel.button("Cancel", width="stretch"):
        st.session_state.pop("cache_seed_confirm", None)
        st.rerun()


@st.cache_data(ttl=300, show_spinner=False)
def _cached_drive_seed_groups() -> dict[str, list]:
    """Fetch Google Drive bootstrap folder metadata, cached for 5 minutes."""
    return discover_all_drive_seeds()


def _drive_button_label(base: str, kind: str, groups: dict[str, list] | None) -> str:
    if groups is None:
        return f"{base}\n(Drive unavailable)"
    seeds = groups.get(kind) or []
    return format_bootstrap_button_label(base, len(seeds), latest_modified_date(seeds))


def _auto_bootstrap_if_missing() -> None:
    """Automatically download missing caches and reviews from Google Drive on startup."""
    if st.session_state.get("_auto_bootstrap_attempted"):
        return
    st.session_state["_auto_bootstrap_attempted"] = True

    s_count, _ = local_cache_summary("search")
    sc_count, _ = local_cache_summary("scoring")
    tr_count, _ = local_cache_summary("translation")
    pdf_count, _ = local_cache_summary("pdfs")
    has_reviews = bool(list_reviews())

    if s_count > 0 and sc_count > 0 and tr_count > 0 and pdf_count > 0 and has_reviews:
        return

    try:
        groups = _cached_drive_seed_groups()
    except Exception as exc:
        logger.warning("Auto-bootstrap skipped: could not list Google Drive folder: %s", exc)
        return

    missing_seeds: list = []
    if s_count == 0:
        missing_seeds.extend(groups.get("search") or [])
    if sc_count == 0:
        missing_seeds.extend(groups.get("scoring") or [])
    if tr_count == 0:
        missing_seeds.extend(groups.get("translation") or [])
    if pdf_count == 0:
        missing_seeds.extend(groups.get("pdfs") or [])

    if missing_seeds:
        _download_cache_seed(
            missing_seeds,
            header=f"Auto-bootstrapping {len(missing_seeds)} cache file(s) from Google Drive...",
            rerun=False,
        )

    if not has_reviews:
        review_seeds = groups.get("reviews") or []
        if review_seeds:
            try:
                written = download_cache_seeds(review_seeds)
                if written and written[0].is_file():
                    raw_reviews = written[0].read_text(encoding="utf-8")
                    imported = import_reviews_json(raw_reviews)
                    logger.info("Auto-imported %d review(s) from Google Drive", imported)
            except Exception as exc:
                logger.warning("Could not auto-import reviews from Google Drive: %s", exc)


def _download_cache_seed(
    seeds: list,
    *,
    header: str | None = None,
    rerun: bool = True,
) -> None:
    if not seeds:
        return
    total_files = len(seeds)
    progress = st.progress(
        0.0,
        text=header or f"Starting download of {total_files} file(s)...",
    )
    try:
        for idx, seed in enumerate(seeds, start=1):

            def _on_progress(
                label: str,
                received: int,
                total: int | None,
                _idx: int = idx,
            ) -> None:
                received_mb = received / 1_048_576
                if total:
                    file_frac = min(1.0, received / total)
                    overall = ((_idx - 1) + file_frac) / total_files
                    progress.progress(
                        min(1.0, overall),
                        text=f"[{_idx}/{total_files}] {label}: {received_mb:.1f} of {total / 1_048_576:.1f} MB",
                    )
                else:
                    progress.progress(
                        (_idx - 1) / total_files,
                        text=f"[{_idx}/{total_files}] {label}: {received_mb:.1f} MB",
                    )

            download_cache_seeds([seed], on_progress=_on_progress)
    except Exception as exc:
        progress.empty()
        st.error(str(exc))
        return
    unit = "file" if total_files == 1 else "files"
    progress.progress(1.0, text=f"Downloaded {total_files} cache {unit}.")
    if any(seed.relative_path.startswith("search_cache/") for seed in seeds):
        clear_active_search()
    st.session_state.pop("_startup_cache_loaded", None)
    st.session_state.pop("dashboard", None)
    st.session_state.pop("assessments", None)
    st.session_state["scoring_note"] = ""
    if rerun:
        st.rerun()


def main() -> None:
    _init_session_state()
    # Older sessions kept every patent, claims included, for the whole visit.
    st.session_state.pop("all_raw_results", None)
    interrupted = load_interrupted_search()
    if interrupted is not None:
        int_inc, int_exc = get_active_english_keywords(interrupted.get("keyword_config") or {})
        act_inc, act_exc = get_active_english_keywords(st.session_state.get("keyword_config") or {})
        st.session_state["search_paused"] = (int_inc == act_inc and int_exc == act_exc)
    else:
        st.session_state["search_paused"] = False
    pending_seed = st.session_state.pop("cache_seed_run", None)
    if isinstance(pending_seed, list):
        _download_cache_seed(pending_seed)
    elif st.session_state.get("cache_seed_confirm"):
        _bootstrap_cache_dialog(str(st.session_state["cache_seed_confirm"]))
    else:
        _auto_bootstrap_if_missing()

    (
        config,
        selected_language_codes,
        selected_language_names,
        start_date,
        end_date,
        selected_jurisdiction,
        selected_statuses,
        force_refresh,
        run_mission,
    ) = render_sidebar(LANGUAGE_MAP, JURISDICTION_MAP)

    _render_masthead(config)

    if st.session_state.pop("_open_detailed_analysis", False):
        st.session_state["main_tabs"] = "Detailed Analysis"

    tab_dashboard, tab_results, tab_analysis, tab_reviews, tab_settings, tab_live_logs = st.tabs(
        [
            "Dashboard",
            "Search Results",
            "Detailed Analysis",
            "Reviewed Patents",
            "Settings",
            "Logs",
        ],
        default="Dashboard",
        key="main_tabs",
    )

    def _mission_kwargs(*, score_cached_only: bool, use_interrupted: bool = True) -> dict[str, object]:
        """Saved search when one is paused, otherwise the sidebar query."""
        spec = (
            load_interrupted_search()
            if use_interrupted and st.session_state.get("search_paused")
            else None
        )
        scoring = {
            "scoring_model": st.session_state["llm_scoring_model"],
            "scoring_thinking_level": st.session_state["llm_scoring_thinking_level"],
            "scoring_system_prompt": st.session_state["llm_scoring_system_prompt"],
            "keyword_model": st.session_state["llm_keyword_model"],
            "keyword_thinking_level": st.session_state["llm_keyword_thinking_level"],
            "relevance_threshold": st.session_state["relevance_threshold"],
            "high_threshold": st.session_state["high_priority_threshold"],
            "use_calibration_examples": st.session_state["use_calibration_examples"],
            "force_refresh_search": bool(force_refresh),
            "keyword_cache": st.session_state["keyword_cache"],
            "score_cached_only": score_cached_only,
            "enable_lens": bool(st.session_state.get("lens_enabled", False)) and config.is_lens_configured,
            "enable_epo": bool(st.session_state.get("epo_enabled", False)) and config.is_epo_configured,
            "enable_gemini": bool(st.session_state.get("gemini_enabled", False)) and config.is_llm_configured,
            "enable_scoring": bool(st.session_state.get("scoring_enabled", False))
            and bool(st.session_state.get("gemini_enabled", False))
            and config.is_llm_configured,
            "discard_low_signal": bool(st.session_state.get("discard_low_signal", True)),
        }
        if spec:
            spec.update(scoring)
            return spec
        return {
            "language_codes": selected_language_codes,
            "language_names": selected_language_names,
            "keyword_config": st.session_state["keyword_config"],
            "start_date": start_date,
            "end_date": end_date,
            "jurisdiction": selected_jurisdiction,
            "patent_status_filter": selected_statuses,
            "patents_per_language": st.session_state["patents_per_language"],
            **scoring,
        }

    # --- DASHBOARD TAB ---
    with tab_dashboard:
        pending_cached_load = bool(st.session_state.pop("_pending_cached_load", False))
        if (
            (pending_cached_load or not st.session_state.get("_startup_cache_loaded"))
            and not run_mission
            and not search_job_running()
            and not st.session_state.get("dashboard")
        ):
            st.session_state["_startup_cache_loaded"] = True
            inc_terms, _exc_terms = get_active_english_keywords(
                st.session_state.get("keyword_config", {})
            )
            s_count, _s_date = local_cache_summary("search")
            if inc_terms and s_count > 0:
                snap = None
                if not pending_cached_load and st.session_state.get("discard_low_signal", True):
                    snap = _cached_startup_snapshot(compute_cache_signature())
                if snap is not None:
                    st.session_state["dashboard"] = snap["dashboard"]
                    st.session_state["assessments"] = snap["assessments"]
                    st.session_state["scoring_note"] = snap["scoring_note"]
                    st.session_state["search_warnings"] = snap["warnings"]
                    st.session_state["search_result_files"] = snap["result_files"]
                    st.session_state["search_errors"] = []
                else:
                    kwargs = _mission_kwargs(score_cached_only=True, use_interrupted=False)
                    kwargs["enable_lens"] = False
                    kwargs["enable_epo"] = False
                    kwargs["enable_gemini"] = False
                    kwargs["enable_scoring"] = False
                    if start_search_job(**kwargs):
                        st.session_state["search_errors"] = []
                        st.session_state["search_warnings"] = []
                        st.session_state["scoring_note"] = ""

        if run_mission:
            lens_on = bool(st.session_state.get("lens_enabled", False)) and config.is_lens_configured
            epo_on = bool(st.session_state.get("epo_enabled", False)) and config.is_epo_configured
            if force_refresh and not lens_on and not epo_on:
                st.error(
                    "Bypass search cache requires a live provider. "
                    "Click Lens or EPO OPS fallback at the top of the page to enable one."
                )
            else:
                if start_search_job(**_mission_kwargs(score_cached_only=False)):
                    st.session_state["search_errors"] = []
                    st.session_state["search_warnings"] = []
                    st.session_state["scoring_note"] = ""
                    st.rerun()

        _apply_finished_search_job()

        if search_job_running():
            _watch_running_search()
        else:
            note = st.session_state.get("scoring_note") or ""
            for err in st.session_state.get("search_errors") or []:
                st.error(err)
            for warn in st.session_state.get("search_warnings") or []:
                if warn != note:
                    st.warning(warn)
            if note:
                st.info(note)
            dashboard_state = st.session_state.get("dashboard")
            if (
                st.session_state.get("search_paused")
                and not dashboard_state
                and st.button("Browse scored patents")
                and start_search_job(**_mission_kwargs(score_cached_only=True, use_interrupted=False))
            ):
                st.session_state["search_errors"] = []
                st.session_state["search_warnings"] = []
                st.rerun()
            if dashboard_state:
                render_dashboard_metrics(
                    dashboard_state,
                    assessments=st.session_state.get("assessments"),
                )
            else:
                if st.session_state.get("search_paused"):
                    st.caption(
                        "Browse scored patents opens saved scores without calling Gemini. "
                        "Continue scoring in the sidebar finishes the rest."
                    )
                inc_terms, exc_terms = get_active_english_keywords(
                    st.session_state.get("keyword_config", {})
                )
                inc_count = (
                    sum(len(g) for g in inc_terms)
                    if inc_terms and isinstance(inc_terms[0], list)
                    else len(inc_terms)
                )
                show_placeholder_dashboard(
                    keyword_set_name=st.session_state.get("keyword_set_name", ""),
                    include_count=inc_count,
                    exclude_count=len(exc_terms),
                    languages=selected_language_names,
                )

    # --- RESULTS TAB ---
    with tab_results:
        if search_job_running():
            visible = live_assessments() or st.session_state.get("assessments")
        else:
            visible = st.session_state.get("assessments")
        if search_job_running() and not visible:
            st.info("Scored patents show up here as they load.")
        else:
            render_results_tab(visible, JURISDICTION_MAP)

    # --- ANALYSIS TAB ---
    with tab_analysis:
        if search_job_running():
            analysis_rows = live_assessments() or st.session_state.get("assessments")
        else:
            analysis_rows = st.session_state.get("assessments")
        render_deep_dive_tab(analysis_rows)

    # --- REVIEWED PATENTS TAB ---
    with tab_reviews:
        render_reviews_tab()

    # --- LOGS TAB ---
    with tab_live_logs:
        render_live_logs_tab()

    # --- SETTINGS TAB ---
    with tab_settings:
        st.markdown("### Triage thresholds")
        p1, p2, p3 = st.columns(3, vertical_alignment="top")
        with p1:
            st.slider(
                "Medium relevance threshold",
                0,
                100,
                key="relevance_threshold",
                help="Patents below this score are classified as LOW priority (unless substantively refused).",
            )
        with p2:
            st.slider(
                "High priority threshold",
                0,
                100,
                key="high_priority_threshold",
                help="Patents at or above this score are classified as HIGH priority.",
            )
        with p3:
            patents_per_language = st.slider(
                "Max patents per language",
                1,
                1000,
                key="patents_per_language",
                help="Set to 1000 for unlimited retrieval per language.",
            )
            if patents_per_language >= 1000:
                st.caption("Unlimited retrieval per language.")
            else:
                st.caption(f"Capped at {patents_per_language} patents per language.")
        st.checkbox(
            "Discard low signal patents, including patents without scores.",
            key="discard_low_signal",
            help=(
                "Counts are still shown on the Dashboard, but LOW-priority and unscored patents "
                "are dropped from memory and excluded from Search Results and Detailed Analysis "
                "(manually reviewed patents are always kept). Reload or re-run after unchecking "
                "to bring them back."
            ),
        )

        st.markdown("---")
        st.markdown("### Model and thinking configuration")
        st.caption(
            "Defaults use `gemini-4-hydrogen` with task-tuned thinking levels: `low` for high-volume "
            "scoring and translation, `medium` for keyword translation and query advice, and `high` for deep briefs."
        )

        task_rows = [
            ("Bulk patent scoring", "llm_scoring_model", "llm_scoring_thinking_level"),
            ("Keyword translation", "llm_keyword_model", "llm_keyword_thinking_level"),
            ("Abstract translation", "llm_translation_model", "llm_translation_thinking_level"),
            ("Deep technical brief", "llm_brief_model", "llm_brief_thinking_level"),
            ("Query advisor", "llm_advisor_model", "llm_advisor_thinking_level"),
        ]
        for task_label, m_key, t_key in task_rows:
            c1, c2 = st.columns([2, 1.15], vertical_alignment="bottom")
            with c1:
                _model_select(f"{task_label} · Model", m_key)
            with c2:
                _thinking_select(f"{task_label} · Thinking", t_key)

        if st.button("Reset LLM defaults"):
            st.session_state["llm_scoring_model"] = config.llm_scoring_model
            st.session_state["llm_scoring_thinking_level"] = config.llm_scoring_thinking_level
            st.session_state["llm_keyword_model"] = config.llm_keyword_model
            st.session_state["llm_keyword_thinking_level"] = config.llm_keyword_thinking_level
            st.session_state["llm_translation_model"] = config.llm_translation_model
            st.session_state["llm_translation_thinking_level"] = config.llm_translation_thinking_level
            st.session_state["llm_brief_model"] = config.llm_brief_model
            st.session_state["llm_brief_thinking_level"] = config.llm_brief_thinking_level
            st.session_state["llm_advisor_model"] = config.llm_advisor_model
            st.session_state["llm_advisor_thinking_level"] = config.llm_advisor_thinking_level
            st.session_state["llm_scoring_system_prompt"] = DEFAULT_SCORING_SYSTEM_PROMPT
            st.rerun()

        st.markdown("---")
        st.markdown("### Scoring prompt and calibration")
        st.checkbox(
            "Inject reviewed patents as few-shot calibration examples",
            key="use_calibration_examples",
        )
        st.text_area(
            "Scoring system prompt",
            key="llm_scoring_system_prompt",
            height=220,
        )
        st.caption(
            "Placeholders: `{positive_keywords}`, `{negative_keywords}`, and `{calibration_examples}`."
        )
        st.markdown(
            """
**When a Run re-scores**

The patent download is kept. Gemini is called again only when the saved score was made with different instructions. The instructions are the text in this box, the keywords filled into it, the model, the thinking level, and the calibration examples when that box is on.

A manual review is stored for that patent and does not by itself change the model score on the dashboard. It is sent to the model only when **Inject reviewed patents** is on and the review is one of the examples: up to six scores of 60 or higher, and up to six scores of 30 or lower. A score from 31 to 59, or a review with calibration turned off, does not change later scoring.

A re-score is worth it after you change the prompt, the model, or the thinking level. It is not worth it after one ordinary review. **Re-score current results** reuses a saved score when the instructions match. **Re-evaluate** sends patents to Gemini again even when a score is already saved. The range starts 10 points below the medium line and stops on that line. Scores inside it are sent again. Medium and high scores stay for manual review, and scores below the range are left as they are. The price on the button is the typical cost for the patents inside the range, and it follows the handles.

For about 13,000 patents on `gemini-4-hydrogen`, a complete re-score is typically **$35–$90** with calibration off and **$50–$110** with the review examples on. That uses Google’s Standard price of $1.50 per million input tokens and $7.50 per million output tokens, including thinking. The project’s daily request cap can stop the run before it finishes.
"""
        )

        result_files = st.session_state.get("search_result_files") or []
        if result_files:
            _render_reevaluate_panel()
            if st.button("Re-score current results with latest settings", type="primary"):
                try:
                    _apply_score_run(
                        load_slim_patents(result_files),
                        ignore_cache=False,
                        merge=False,
                        verb="Re-scored",
                    )
                except QuotaExhaustedError as exc:
                    st.error(str(exc))

        st.markdown("---")
        st.markdown("### Local cache storage")
        s_stats = get_search_cache_stats()
        sc_stats = get_scoring_cache_stats()
        tr_stats = get_translation_cache_stats()
        s_unit = "file" if s_stats["entries"] == 1 else "files"
        sc_unit = "entry" if sc_stats["entries"] == 1 else "entries"
        tr_unit = "entry" if tr_stats["entries"] == 1 else "entries"
        try:
            drive_groups: dict[str, list] | None = _cached_drive_seed_groups()
        except Exception:
            drive_groups = None
        cc1, cc2, cc3 = st.columns(3)
        with cc1:
            st.markdown(
                f"""
                <div class="aether-metric-card" style="--card-accent: #475569;">
                    <div class="aether-metric-label">Search cache</div>
                    <div class="aether-metric-value">{s_stats['entries']:,}</div>
                    <div class="aether-metric-sub">{s_unit} · {s_stats['size_bytes'] / 1024:.1f} KB · JSON</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            if st.button("Clear search cache", width="stretch"):
                removed = clear_search_cache()
                st.success(f"Removed {removed} search cache file(s).")
            if st.button(
                _drive_button_label("Bootstrap search cache", "search", drive_groups),
                width="stretch",
            ):
                st.session_state["cache_seed_confirm"] = "search"
                st.rerun()
        with cc2:
            st.markdown(
                f"""
                <div class="aether-metric-card" style="--card-accent: #2563EB;">
                    <div class="aether-metric-label">Scoring cache</div>
                    <div class="aether-metric-value">{sc_stats['entries']:,}</div>
                    <div class="aether-metric-sub">{sc_unit} · {sc_stats['size_bytes'] / 1024:.1f} KB · JSONL</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            if st.button("Clear scoring cache", width="stretch"):
                removed = clear_scoring_cache()
                st.success(f"Cleared {removed} scoring cache entry/entries.")
            if st.button(
                _drive_button_label("Bootstrap scoring cache", "scoring", drive_groups),
                width="stretch",
            ):
                st.session_state["cache_seed_confirm"] = "scoring"
                st.rerun()
        with cc3:
            st.markdown(
                f"""
                <div class="aether-metric-card" style="--card-accent: #059669;">
                    <div class="aether-metric-label">Translation cache</div>
                    <div class="aether-metric-value">{tr_stats['entries']:,}</div>
                    <div class="aether-metric-sub">{tr_unit} · {tr_stats['size_bytes'] / 1024:.1f} KB · JSONL</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            if st.button("Clear translation cache", width="stretch"):
                removed = clear_translation_cache()
                st.success(f"Cleared {removed} translation cache entry/entries.")
            if st.button(
                _drive_button_label("Bootstrap translation cache", "translation", drive_groups),
                width="stretch",
            ):
                st.session_state["cache_seed_confirm"] = "translation"
                st.rerun()

        st.markdown("---")
        with st.expander("Search diagnostics", expanded=False):
            diagnostics = st.session_state.get("search_diagnostics", [])
            if diagnostics:
                st.json(diagnostics)
            else:
                st.caption("No search diagnostics available yet. Run a search to populate this panel.")

        with st.expander("INPADOC status codes reference", expanded=False):
            jurisdictions = list(INPADOC_CODES.keys())
            if jurisdictions:
                jur_tabs = st.tabs(jurisdictions)
                for jur, tab in zip(jurisdictions, jur_tabs):
                    with tab:
                        codes = INPADOC_CODES[jur]
                        for code, details in codes.items():
                            col1, col2 = st.columns([1, 3])
                            with col1:
                                st.markdown(f"`{code}`")
                            with col2:
                                st.markdown(f"{details['description']}")
                                st.caption(f"Severity: {details['severity'].value}")


if __name__ == "__main__":
    main()
