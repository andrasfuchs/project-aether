import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from project_aether.agents.analyst import (
    AnalystAgent,
    _scoring_text,
    _scoring_text_with_langs,
    merge_reevaluated_assessments,
    patents_for_reevaluation,
)
from project_aether.services.search import execute_patent_search
from project_aether.tools.inpadoc import StatusAnalysis, StatusSeverity


def _status(severity: StatusSeverity) -> StatusAnalysis:
    return StatusAnalysis(
        is_refused=(severity == StatusSeverity.HIGH),
        is_withdrawn=False,
        is_lapsed=False,
        is_expired=False,
        is_inactive=False,
        is_active=(severity == StatusSeverity.LOW),
        is_pending=False,
        severity=severity,
        refusal_reason="Test",
        code_found=None,
        jurisdiction="RU",
        interpretation="Test",
    )


def test_triage_rules_score_driven():
    analyst = AnalystAgent(
        keyword_config={"English": {"positive": [["hydrogen"]], "negative": []}},
        relevance_threshold=40.0,
        high_threshold=70.0,
    )
    # High score active patent -> HIGH
    assert analyst._determine_intelligence_value(_status(StatusSeverity.LOW), 85.0, []) == "HIGH"
    # Low score refused automotive patent -> LOW (not promoted to MEDIUM)
    assert analyst._determine_intelligence_value(_status(StatusSeverity.HIGH), 10.0, []) == "LOW"
    # Medium score + substantive refusal -> HIGH
    assert analyst._determine_intelligence_value(_status(StatusSeverity.HIGH), 55.0, []) == "HIGH"
    # Medium score active -> MEDIUM
    assert analyst._determine_intelligence_value(_status(StatusSeverity.LOW), 55.0, []) == "MEDIUM"


def test_analyst_native_scoring_with_mocked_llm(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    from project_aether.core.config import reload_config
    reload_config()

    analyst = AnalystAgent(
        keyword_config={"English": {"positive": [["plasma", "spark"]], "negative": ["spark plug"]}},
    )
    analyst.scoring_cache = {"version": 3, "entries": {}}

    mock_resp = SimpleNamespace(
        text='{"score": 88, "title_en": "Hydrogen plasma discharge reactor", '
             '"domain_category": "Anomalous Plasma/LENR", "tags": ["plasma", "hydrogen"], '
             '"features": ["pulsed cathode"], "rationale": "Describes excess heat in H2 discharge."}'
    )

    patent = {
        "record_id": "REC-RU-1",
        "lens_id": "REC-RU-1",
        "provider_name": "lens",
        "provider_record_url": "https://www.lens.org/lens/patent/REC-RU-1/frontpage",
        "jurisdiction": "RU",
        "doc_number": "RU999",
        "date_published": "2025-01-10",
        "biblio": {
            "invention_title": [{"text": "Плазменный реактор", "lang": "ru"}],
            "parties": {
                "inventors": [{"extracted_name": {"value": "Ivanov I."}}],
                "applicants": [{"extracted_name": {"value": "Lab X"}}],
            },
            "classifications_ipcr": [{"symbol": "H05H 1/00"}],
        },
        "abstract": [{"text": "Описание разряда в водороде", "lang": "ru"}],
        "legal_status": {"patent_status": "REJECTED", "events": [{"event_code": "FC9A"}]},
    }

    with patch("project_aether.agents.analyst.generate_content", return_value=mock_resp), \
         patch("project_aether.agents.analyst.set_cached_score"):
        assessment = analyst.analyze_patent(patent)

    assert assessment.relevance_score == 88.0
    assert assessment.title_en == "Hydrogen plasma discharge reactor"
    assert assessment.domain_category == "Anomalous Plasma/LENR"
    assert assessment.rationale == "Describes excess heat in H2 discharge."
    assert assessment.intelligence_value == "HIGH"
    assert assessment.applicants == ["Lab X"]
    assert "H05H 1/00" in assessment.all_classifications


def test_search_deduplicates_across_languages(tmp_path, monkeypatch):
    monkeypatch.setenv("PATENT_PROVIDER", "lens")
    monkeypatch.setenv("LENS_ORG_API_TOKEN", "fake-lens")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    from project_aether.core.config import reload_config
    reload_config()

    shared_patent = {
        "record_id": "DUP-1",
        "lens_id": "DUP-1",
        "jurisdiction": "EP",
        "doc_number": "EP123",
        "biblio": {"invention_title": [{"text": "Hydrogen spark", "lang": "en"}]},
        "abstract": [{"text": "Plasma discharge", "lang": "en"}],
        "legal_status": {"patent_status": "ACTIVE", "events": []},
    }

    mock_search = AsyncMock(
        return_value={"data": [dict(shared_patent)], "total_available": 1, "filtered_total": 1}
    )

    with patch("project_aether.services.search.LensConnector.search_by_jurisdiction", new=mock_search), \
         patch("project_aether.services.search.get_cached_search_results", return_value=None), \
         patch("project_aether.services.search.load_search_checkpoint", return_value=None), \
         patch("project_aether.services.search.save_active_search"), \
         patch("project_aether.services.search.clear_active_search"), \
         patch("project_aether.services.search.set_cached_search_results"), \
         patch("project_aether.services.search.save_keyword_cache"), \
         patch("project_aether.services.search.build_calibration_prompt_block", return_value=""):
        res = execute_patent_search(
            language_codes=["EN", "DE"],
            language_names=["English", "German"],
            keyword_config={"English": {"positive": [["hydrogen"]], "negative": []}},
            keyword_cache={"version": 1, "keyword_sets": {}, "history": [], "translations": {}},
        )

    assert len(res.raw_results) == 1
    assert len(res.assessments) == 1
    assert res.search_diagnostics[1]["duplicates_skipped"] == 1


def test_reevaluate_keeps_scores_inside_the_range():
    records = [
        {"record_id": "L"},
        {"record_id": "M"},
        {"record_id": "H"},
        {"record_id": "EDGE"},
        {"record_id": "BELOW"},
    ]
    existing = [
        SimpleNamespace(record_id="L", relevance_score=5),
        SimpleNamespace(record_id="M", relevance_score=35),
        SimpleNamespace(record_id="H", relevance_score=80),
        SimpleNamespace(record_id="EDGE", relevance_score=40),
        SimpleNamespace(record_id="BELOW", relevance_score=29.9),
    ]
    chosen = patents_for_reevaluation(records, existing, score_min=30, score_max=40)
    assert [row["record_id"] for row in chosen] == ["M", "EDGE"]

    kept = [
        SimpleNamespace(record_id="L", intelligence_value="LOW"),
        SimpleNamespace(record_id="M", intelligence_value="MEDIUM"),
        SimpleNamespace(record_id="H", intelligence_value="HIGH"),
    ]
    updated = [SimpleNamespace(record_id="M", intelligence_value="HIGH")]
    merged = merge_reevaluated_assessments(kept, updated)
    assert [item.record_id for item in merged] == ["L", "M", "H"]
    assert merged[1].intelligence_value == "HIGH"
    assert merged[0].intelligence_value == "LOW"


def _patent(record_id: str, title: str, abstract: str) -> dict:
    return {
        "record_id": record_id,
        "lens_id": record_id,
        "jurisdiction": "US",
        "doc_number": record_id,
        "biblio": {"invention_title": [{"text": title, "lang": "en"}]},
        "abstract": [{"text": abstract, "lang": "en"}],
        "legal_status": {"patent_status": "ACTIVE", "events": []},
    }


def test_cache_only_batch_skips_patents_without_a_saved_score(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    from project_aether.core.config import reload_config
    from project_aether.core.scoring_cache import set_cached_score

    reload_config()
    analyst = AnalystAgent(
        keyword_config={"English": {"positive": [["hydrogen"]], "negative": []}},
    )
    analyst.scoring_cache = {"version": 3, "entries": {}}
    kept = _patent("KEEP", "Hydrogen spark", "Plasma discharge")
    record_id, title, abstract = _scoring_text(kept)
    set_cached_score(
        analyst.scoring_cache,
        record_id,
        title,
        abstract,
        analyst._resolved_system_prompt,
        analyst.scoring_model,
        77.0,
        ["plasma"],
        ["spark"],
        thinking_level=analyst.scoring_thinking_level,
        persist=False,
    )
    with patch("project_aether.agents.analyst.generate_content", side_effect=AssertionError("gemini")):
        result = analyst.analyze_batch(
            [kept, _patent("DROP", "Other invention", "Unrelated text")],
            cache_only=True,
        )
    assert result.stopped is False
    assert [item.record_id for item in result.assessments] == ["KEEP"]
    assert result.assessments[0].relevance_score == 77.0


def test_stop_returns_finished_patents_and_leaves_the_rest(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    from project_aether.core.config import reload_config

    reload_config()
    analyst = AnalystAgent(
        keyword_config={"English": {"positive": [["hydrogen"]], "negative": []}},
    )
    analyst.scoring_cache = {"version": 3, "entries": {}}
    stop = threading.Event()
    started = {"n": 0}
    lock = threading.Lock()
    original = analyst.analyze_patent

    def wrapped(record, *args, **kwargs):
        with lock:
            started["n"] += 1
            if started["n"] >= 3:
                stop.set()
        time.sleep(0.3)
        return original(record, *args, **kwargs)

    analyst.analyze_patent = wrapped
    records = [_patent(f"STOP-{i}", "Hydrogen spark", "Plasma discharge") for i in range(30)]
    with patch("project_aether.agents.analyst.generate_content", side_effect=AssertionError("gemini")):
        result = analyst.analyze_batch(records, stop_event=stop)
    assert result.stopped
    assert 1 <= len(result.assessments) < len(records)


def test_scoring_text_prefers_english_for_both_title_and_abstract():
    record = {
        "record_id": "DE-1",
        "biblio": {
            "invention_title": [
                {"text": "Ionenquelle", "lang": "de"},
                {"text": "Ion source", "lang": "en"},
            ]
        },
        "abstract": [
            {"text": "Deutsche Beschreibung", "lang": "de"},
            {"text": "English abstract", "lang": "en"},
        ],
    }
    rid, title, title_lang, abstract, abstract_lang = _scoring_text_with_langs(record)
    assert (rid, title, title_lang, abstract, abstract_lang) == (
        "DE-1",
        "Ion source",
        "en",
        "English abstract",
        "en",
    )
    assert _scoring_text(record) == ("DE-1", "Ion source", "English abstract")


def test_missing_english_title_and_abstract_are_translated_and_cached(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "aether.db"))
    from project_aether.core.config import reload_config

    reload_config()
    analyst = AnalystAgent(
        keyword_config={"English": {"positive": [["hydrogen"]], "negative": []}},
    )
    record = {
        "record_id": "ZH-1",
        "search_language": "Chinese",
        "jurisdiction": "CN",
        "biblio": {"invention_title": [{"text": "氢放电装置", "lang": "zh"}]},
        "abstract": [{"text": "一种氢气电火花装置", "lang": "zh"}],
    }
    translated_calls = []

    def fake_translate(text, source_lang, target_lang, *_args, **_kwargs):
        translated_calls.append((text, source_lang, target_lang))
        if "氢放电装置" in text:
            return "Hydrogen discharge apparatus"
        return "A hydrogen spark apparatus"

    fake_score_resp = SimpleNamespace(
        text='{"score": 82, "title_en": "", "domain_category": "Anomalous Plasma/LENR", '
        '"tags": ["hydrogen"], "features": ["spark"], "rationale": "Relevant."}'
    )
    with (
        patch("project_aether.agents.analyst.translate_text", side_effect=fake_translate),
        patch("project_aether.agents.analyst.generate_content", return_value=fake_score_resp),
    ):
        assessment = analyst.analyze_patent(record)
        assert assessment is not None
        assert assessment.title_en == "Hydrogen discharge apparatus"
        assert assessment.is_anomalous is True
        assert len(translated_calls) == 2
        # Original text stays in the scoring cache key so reruns hit without re-translating.
        assert analyst._has_cached_score("ZH-1", "氢放电装置", "一种氢气电火花装置")
        cached_again = analyst.analyze_patent(record)
        assert cached_again is not None
        assert len(translated_calls) == 2


def test_enable_scoring_false_skips_scoring_but_keeps_gemini_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "aether.db"))
    from project_aether.core.config import reload_config

    reload_config()
    analyst = AnalystAgent(
        keyword_config={"English": {"positive": [["hydrogen"]], "negative": []}},
        enable_gemini=True,
        enable_scoring=False,
    )
    analyst.scoring_cache = {"version": 3, "entries": {}}
    assert analyst.enable_gemini is True
    assert analyst.enable_scoring is False
    with patch("project_aether.agents.analyst.generate_content", side_effect=AssertionError("gemini")):
        result = analyst.analyze_batch([_patent("SKIP-1", "Hydrogen spark", "Plasma discharge")])
    assert result.assessments == []
    assert result.unscored_count == 1


def test_partial_uncalibrated_cache_fallback_merges_scores(monkeypatch, tmp_path):
    from project_aether.core.config import reload_config
    from project_aether.core.llm_scoring import apply_prompt_placeholders
    from project_aether.core.scoring_cache import set_cached_score
    from project_aether.services import search as search_mod

    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "aether.db"))
    reload_config()

    cal_block = "CALIBRATION:\n- Positive example: test\n"
    kw_cfg = {"English": {"positive": [["hydrogen"]], "negative": []}}
    cal_patent = _patent("CAL-HIGH", "Hydrogen fusion", "Anomalous heat in plasma.")
    uncal_high = _patent("UNCAL-HIGH", "Deuterium discharge", "Excess energy setup.")
    uncal_low = _patent("UNCAL-LOW", "Spark plug", "Automotive engine ignition.")
    all_patents = [cal_patent, uncal_high, uncal_low]

    shared_cache = {"version": 3, "entries": {}, "entries_by_text": {}}
    tmp_analyst = AnalystAgent(keyword_config=kw_cfg, calibration_examples=cal_block)
    cal_prompt = tmp_analyst._resolved_system_prompt
    uncal_prompt = apply_prompt_placeholders(
        tmp_analyst.scoring_system_prompt,
        tmp_analyst.positive_groups,
        tmp_analyst.false_positive_keywords,
        calibration_examples="",
    )
    set_cached_score(
        shared_cache,
        "CAL-HIGH",
        "Hydrogen fusion",
        "Anomalous heat in plasma.",
        cal_prompt,
        tmp_analyst.scoring_model,
        85.0,
        ["lenr"],
        ["excess heat"],
        thinking_level=tmp_analyst.scoring_thinking_level,
        persist=False,
    )
    set_cached_score(
        shared_cache,
        "UNCAL-HIGH",
        "Deuterium discharge",
        "Excess energy setup.",
        uncal_prompt,
        tmp_analyst.scoring_model,
        72.0,
        ["plasma"],
        ["discharge"],
        thinking_level=tmp_analyst.scoring_thinking_level,
        persist=False,
    )
    set_cached_score(
        shared_cache,
        "UNCAL-LOW",
        "Spark plug",
        "Automotive engine ignition.",
        uncal_prompt,
        tmp_analyst.scoring_model,
        5.0,
        ["auto"],
        ["plug"],
        thinking_level=tmp_analyst.scoring_thinking_level,
        persist=False,
    )

    with (
        patch.object(search_mod, "build_calibration_prompt_block", return_value=cal_block),
        patch.object(search_mod, "load_search_cache", return_value={"version": 1, "entries": {}}),
        patch.object(search_mod, "clean_expired_entries", return_value=0),
        patch.object(
            search_mod,
            "get_cached_search_results",
            return_value={
                "data": all_patents,
                "total_from_api": len(all_patents),
                "provider": "lens",
                "file_path": str(tmp_path / "search.json"),
            },
        ),
        patch("project_aether.agents.analyst.load_scoring_cache", return_value=shared_cache),
        patch("project_aether.agents.analyst.load_translation_cache", return_value={"version": 1, "entries": {}}),
    ):
        res = search_mod.execute_patent_search(
            language_codes=["en"],
            language_names=["English"],
            keyword_config=kw_cfg,
            score_cached_only=True,
            use_calibration_examples=True,
            discard_low_signal=True,
            enable_lens=False,
            enable_epo=False,
            enable_gemini=False,
        )

    assert res.dashboard is not None
    assert res.dashboard.total_patents_searched == 3
    assert res.dashboard.high_priority_count == 2
    assert res.dashboard.low_priority_count == 1
    assert {a.record_id for a in res.assessments} == {"CAL-HIGH", "UNCAL-HIGH"}
    assert "Loaded remaining saved scores generated without calibration examples." in (res.scoring_note or "")
