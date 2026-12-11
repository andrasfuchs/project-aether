import json
import threading

from project_aether.core.reviews import (
    build_calibration_prompt_block,
    delete_review,
    export_reviews_json,
    get_review,
    import_reviews_json,
    list_reviews,
    save_review,
)
from project_aether.core.scoring_cache import (
    get_cached_score,
    load_scoring_cache,
    set_cached_score,
)
from project_aether.core.search_cache import (
    _exclusive_file_lock,
    append_search_checkpoint,
    cached_search_filename,
    cached_search_frontier,
    clean_expired_entries,
    clear_active_search,
    get_cached_search_results,
    load_active_search,
    load_cached_patent,
    load_search_cache,
    load_search_checkpoint,
    release_patent_full_text,
    save_active_search,
    search_refresh_action,
    set_cached_search_results,
)
from project_aether.core.translation_service import (
    get_cached_translation,
    load_translation_cache,
    set_cached_translation,
)


def test_scoring_cache_invalidates_on_model_thinking_and_prompt(tmp_path):
    cache_file = tmp_path / "scoring_cache.jsonl"
    cache = load_scoring_cache(cache_file)

    set_cached_score(
        cache,
        record_id="REC-1",
        title="Plasma reactor",
        abstract="Hydrogen discharge",
        system_message="prompt v1",
        model="gemini-4-hydrogen",
        thinking_level="low",
        score=82.0,
        tags=["plasma"],
        features=["discharge"],
        rationale="Good match",
        append_path=cache_file,
        persist=True,
    )

    # Exact match hits
    hit = get_cached_score(
        cache, "REC-1", "Plasma reactor", "Hydrogen discharge", "prompt v1", "gemini-4-hydrogen", "low"
    )
    assert hit is not None
    assert hit["score"] == 82.0

    # Changing thinking_level, model, or prompt misses
    assert (
        get_cached_score(
            cache, "REC-1", "Plasma reactor", "Hydrogen discharge", "prompt v1", "gemini-4-hydrogen", "medium"
        )
        is None
    )
    assert (
        get_cached_score(
            cache, "REC-1", "Plasma reactor", "Hydrogen discharge", "prompt v2", "gemini-4-hydrogen", "low"
        )
        is None
    )

    # Reloading from JSONL preserves entry
    reloaded = load_scoring_cache(cache_file)
    hit2 = get_cached_score(
        reloaded, "REC-1", "Plasma reactor", "Hydrogen discharge", "prompt v1", "gemini-4-hydrogen", "low"
    )
    assert hit2 is not None and hit2["rationale"] == "Good match"


def test_search_cache_unbounded_ignores_end_date(tmp_path):
    cache_dir = tmp_path / "search_cache"
    cache = load_search_cache(cache_dir)

    set_cached_search_results(
        cache=cache,
        provider="lens",
        jurisdiction=None,
        start_date=None,
        end_date="2026-11-24",
        positive_keywords=[["spark"]],
        negative_keywords=["plug"],
        patent_status_filter=None,
        language="EN",
        limit=100,
        results={"data": [{"record_id": "R1"}]},
    )

    # Next day still hits when start_date is None
    hit = get_cached_search_results(
        cache=cache,
        provider="lens",
        jurisdiction=None,
        start_date=None,
        end_date="2026-11-25",
        positive_keywords=[["spark"]],
        negative_keywords=["plug"],
        patent_status_filter=None,
        language="EN",
        limit=100,
    )
    assert hit is not None
    assert hit["data"][0]["record_id"] == "R1"


def test_slim_cache_read_drops_family_and_citation_bulk(tmp_path):
    cache_dir = tmp_path / "search_cache"
    cache = load_search_cache(cache_dir)
    args = {
        "cache": cache,
        "provider": "lens",
        "jurisdiction": None,
        "start_date": "2020-01-01",
        "end_date": "2026-12-11",
        "positive_keywords": [["spark"]],
        "negative_keywords": [],
        "patent_status_filter": None,
        "language": "EN",
        "limit": None,
    }
    set_cached_search_results(
        **args,
        results={
            "total_from_api": 1,
            "provider_used": "lens",
            "data": [
                {
                    "record_id": "R1",
                    "lens_id": "R1",
                    "date_published": "2020-01-02",
                    "abstract": [{"lang": "en", "text": "a spark gap"}],
                    "families": {"simple_family": {"members": [{"lens_id": "other"}]}},
                    "biblio": {
                        "invention_title": [{"text": "Spark gap", "lang": "en"}],
                        "parties": {
                            "applicants": [{"name": "Ada"}],
                            "owners": [{"name": "a very long owner list"}],
                        },
                        "classifications_ipcr": [{"symbol": "H01T"}],
                        "references_cited": {"citations": [{"patcit": {"lens_id": "cite"}}]},
                    },
                    "legal_status": {"patent_status": "ACTIVE"},
                }
            ],
        },
    )
    seen: list[int] = []
    hit = get_cached_search_results(**args, slim=True, on_progress=seen.append)
    assert hit is not None
    assert hit["total_from_api"] == 1
    assert hit["provider_used"] == "lens"
    row = hit["data"][0]
    assert row["record_id"] == "R1"
    assert "families" not in row
    assert row["biblio"]["invention_title"][0]["text"] == "Spark gap"
    assert row["biblio"]["parties"]["applicants"][0]["name"] == "Ada"
    assert "owners" not in row["biblio"]["parties"]
    assert "references_cited" not in row["biblio"]
    assert row["biblio"]["classifications_ipcr"][0]["symbol"] == "H01T"
    assert seen == [1]
    full = get_cached_search_results(**args)
    assert full is not None
    assert "families" in full["data"][0]


def test_search_checkpoint_appends_each_page_until_finished(tmp_path):
    cache_dir = tmp_path / "search_cache"
    cache = load_search_cache(cache_dir)
    args = {
        "cache": cache,
        "provider": "lens",
        "jurisdiction": None,
        "start_date": None,
        "end_date": "2026-12-10",
        "positive_keywords": [["spark"]],
        "negative_keywords": ["plug"],
        "patent_status_filter": None,
        "language": "EN",
        "limit": None,
    }

    append_search_checkpoint(
        **args,
        records=[{"record_id": "A", "lens_id": "A"}],
        fetched_ids=["A"],
        total_from_api=3,
        resume_from_date="2001-01-01",
    )
    append_search_checkpoint(
        **args,
        records=[{"record_id": "B", "lens_id": "B"}],
        fetched_ids=["B", "NEG"],
        total_from_api=3,
        resume_from_date="2001-02-01",
    )
    # A torn final line from a crash must not drop the earlier pages.
    jsonl = next(cache_dir.glob("*.partial.jsonl"))
    with jsonl.open("a", encoding="utf-8") as handle:
        handle.write('{"records":')

    assert get_cached_search_results(**args) is None
    checkpoint = load_search_checkpoint(**args)
    assert checkpoint is not None
    assert [row["record_id"] for row in checkpoint["records"]] == ["A", "B"]
    assert checkpoint["fetched_ids"] == ["A", "B", "NEG"]
    assert checkpoint["resume_from_date"] == "2001-02-01"
    assert checkpoint["total_from_api"] == 3
    ids_only = load_search_checkpoint(**args, include_records=False)
    assert ids_only is not None
    assert ids_only["records"] == []
    assert ids_only["fetched_ids"] == ["A", "B", "NEG"]
    assert ids_only["record_count"] == 2

    set_cached_search_results(**args, results={"data": checkpoint["records"]})
    assert load_search_checkpoint(**args) is None
    assert get_cached_search_results(**args)["data"][0]["record_id"] == "A"
    assert list(cache_dir.glob("*.partial.jsonl")) == []


def test_claims_stay_on_disk_and_leave_memory(tmp_path):
    cache_dir = tmp_path / "search_cache"
    cache = load_search_cache(cache_dir)
    args = {
        "cache": cache,
        "provider": "lens",
        "jurisdiction": None,
        "start_date": None,
        "end_date": "2026-12-11",
        "positive_keywords": [["hydrogen"]],
        "negative_keywords": [],
        "patent_status_filter": None,
        "language": "EN",
        "limit": None,
    }
    record = {
        "record_id": "LENS1",
        "lens_id": "LENS1",
        "title": "Hydrogen spark",
        "claims": [
            {
                "lang": "en",
                "claims": [{"claim_text": ["A hydrogen spark apparatus for a sealed cell."]}],
            }
        ],
        "description": "A long description that should not stay in memory.",
    }
    append_search_checkpoint(
        **args,
        records=[record],
        fetched_ids=["LENS1"],
        total_from_api=1,
        resume_from_date="2001-01-01",
    )
    stored = next(cache_dir.glob("*.partial.jsonl")).read_text(encoding="utf-8")
    assert "hydrogen spark apparatus" in stored
    assert "long description" in stored

    release_patent_full_text(record)
    assert "claims" not in record
    assert "description" not in record
    assert record["claim_excerpt"].startswith("A hydrogen spark apparatus")

    set_cached_search_results(**args, results={"data": [record]})
    cached = get_cached_search_results(**args)
    assert cached is not None
    assert "claims" not in cached["data"][0]
    assert "description" not in cached["data"][0]
    assert "hydrogen spark apparatus" in cached["data"][0]["claim_excerpt"]

    loaded = load_cached_patent("LENS1", cache_dir=cache_dir)
    assert loaded is not None
    assert loaded["claims"][0]["claims"][0]["claim_text"][0].startswith("A hydrogen spark")
    assert "long description" in loaded["description"]
    assert list(cache_dir.glob("*.partial.jsonl")) == []


def test_finished_cache_spills_claims_the_first_time_it_is_read(tmp_path):
    from datetime import UTC, datetime

    cache_dir = tmp_path / "search_cache"
    cache = load_search_cache(cache_dir)
    args = {
        "cache": cache,
        "provider": "lens",
        "jurisdiction": None,
        "start_date": None,
        "end_date": "2026-12-11",
        "positive_keywords": [["plasma"]],
        "negative_keywords": [],
        "patent_status_filter": None,
        "language": "EN",
        "limit": None,
    }
    path = cache_dir / cached_search_filename(**args)
    path.write_text(
        json.dumps(
            {
                "cached_at": datetime.now(UTC).isoformat(),
                "results": {
                    "data": [
                        {
                            "record_id": "OLD1",
                            "claims": [{"claim_text": ["Plasma discharge in hydrogen."]}],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    cached = get_cached_search_results(**args)
    assert cached is not None
    assert "claims" not in cached["data"][0]
    assert cached["data"][0]["claim_excerpt"].startswith("Plasma discharge")
    loaded = load_cached_patent("OLD1", cache_dir=cache_dir)
    assert loaded is not None
    assert loaded["claims"][0]["claim_text"][0].startswith("Plasma discharge")


def test_same_lens_total_reuses_the_cache_and_a_higher_total_extends_it():
    assert search_refresh_action(100, 100) == "use"
    assert search_refresh_action(100, 90) == "use"
    assert search_refresh_action(100, None) == "use"
    assert search_refresh_action(100, 104) == "extend"


def test_newer_patents_are_added_without_dropping_the_saved_search(tmp_path):
    cache_dir = tmp_path / "search_cache"
    cache = load_search_cache(cache_dir)
    args = {
        "cache": cache,
        "provider": "lens",
        "jurisdiction": None,
        "start_date": None,
        "end_date": "2026-12-11",
        "positive_keywords": [["hydrogen"]],
        "negative_keywords": [],
        "patent_status_filter": None,
        "language": "EN",
        "limit": None,
    }
    append_search_checkpoint(
        **args,
        records=[
            {
                "record_id": "OLD",
                "date_published": "2001-01-01",
                "claims": [{"claim_text": ["An old hydrogen cell."]}],
            }
        ],
        fetched_ids=["OLD"],
        total_from_api=1,
        resume_from_date="2001-01-01",
    )
    set_cached_search_results(**args, results={"data": [], "total_from_api": 1})
    assert load_cached_patent("OLD", cache_dir=cache_dir)["claims"][0]["claim_text"][0].startswith(
        "An old"
    )

    append_search_checkpoint(
        **args,
        records=[
            {
                "record_id": "NEW",
                "date_published": "2026-12-01",
                "claims": [{"claim_text": ["A new hydrogen spark."]}],
            }
        ],
        fetched_ids=["NEW"],
        total_from_api=2,
        resume_from_date="2026-12-01",
    )
    saved = get_cached_search_results(**args)
    frontier, saved_ids = cached_search_frontier(saved["data"])
    assert frontier == "2001-01-01"
    assert saved_ids == {"OLD"}
    set_cached_search_results(
        **args,
        results={"data": saved["data"], "total_from_api": 2},
    )
    merged = get_cached_search_results(**args)
    assert [row["record_id"] for row in merged["data"]] == ["OLD", "NEW"]
    assert "claims" not in merged["data"][1]
    loaded = load_cached_patent("NEW", cache_dir=cache_dir)
    assert loaded["claims"][0]["claim_text"][0].startswith("A new hydrogen")
    assert load_cached_patent("OLD", cache_dir=cache_dir)["claims"][0]["claim_text"][0].startswith(
        "An old"
    )


def test_old_search_checkpoint_is_kept(tmp_path):
    cache_dir = tmp_path / "search_cache"
    cache = load_search_cache(cache_dir)
    args = {
        "cache": cache,
        "provider": "lens",
        "jurisdiction": None,
        "start_date": None,
        "end_date": "2026-12-10",
        "positive_keywords": [["spark"]],
        "negative_keywords": [],
        "patent_status_filter": None,
        "language": "EN",
        "limit": None,
    }
    append_search_checkpoint(
        **args,
        records=[{"record_id": "A"}],
        fetched_ids=["A"],
        total_from_api=1,
        resume_from_date="2001-01-01",
    )
    meta_path = next(cache_dir.glob("*.partial.meta.json"))
    meta = meta_path.read_text(encoding="utf-8").replace(
        meta_path.read_text(encoding="utf-8").split('"cached_at": "')[1].split('"')[0],
        "2000-01-01T00:00:00+00:00",
    )
    meta_path.write_text(meta, encoding="utf-8")

    assert clean_expired_entries(cache) == 0
    assert list(cache_dir.glob("*.partial.jsonl"))


def test_active_search_roundtrip(tmp_path):
    spec = {
        "language_codes": ["EN"],
        "language_names": ["English"],
        "keyword_config": {"English": {"positive": [["spark"]], "negative": []}},
        "start_date": None,
        "end_date": "2026-12-11T00:00:00",
        "force_refresh_search": False,
    }
    save_active_search(spec, tmp_path)
    loaded = load_active_search(tmp_path)
    assert loaded is not None
    assert loaded["language_codes"] == ["EN"]
    assert loaded["end_date"] == "2026-12-11T00:00:00"
    clear_active_search(tmp_path)
    assert load_active_search(tmp_path) is None


def test_cache_lock_blocks_another_thread(tmp_path):
    target = tmp_path / "entry.json"
    target.write_text("{}", encoding="utf-8")
    entered = threading.Event()

    def waiter() -> None:
        with _exclusive_file_lock(target):
            entered.set()

    with _exclusive_file_lock(target):
        thread = threading.Thread(target=waiter)
        thread.start()
        thread.join(0.3)
        assert not entered.is_set()
    thread.join(2)
    assert entered.is_set()


def test_translation_cache_jsonl_roundtrip(tmp_path):
    cache_file = tmp_path / "translation_cache.jsonl"
    cache = load_translation_cache(cache_file)
    set_cached_translation(
        cache,
        source_id="REC-1",
        source_language="Russian",
        target_language="Hungarian",
        translated_text="Plazma kisülés",
        model="gemini-4-hydrogen",
        append_path=cache_file,
        persist=True,
    )
    reloaded = load_translation_cache(cache_file)
    assert get_cached_translation(reloaded, "REC-1", "Russian", "Hungarian") == "Plazma kisülés"


def test_reviews_sqlite_crud_calibration_and_export(tmp_path):
    db_path = tmp_path / "aether.db"
    save_review(
        record_id="REC-HIGH",
        user_score=92,
        notes="Strong excess heat claim in Pd-D2",
        title="Anomalous heat cell",
        jurisdiction="RU",
        doc_number="RU123",
        llm_score=85.0,
        db_path=db_path,
    )
    save_review(
        record_id="REC-LOW",
        user_score=5,
        notes="Wire bonding EDM noise",
        title="Wire bonding spark apparatus",
        jurisdiction="US",
        doc_number="US456",
        llm_score=45.0,
        db_path=db_path,
    )

    assert get_review("REC-HIGH", db_path=db_path)["user_score"] == 92.0
    assert len(list_reviews(min_score=60, db_path=db_path)) == 1
    assert len(list_reviews(max_score=30, db_path=db_path)) == 1

    cal_block = build_calibration_prompt_block(db_path=db_path)
    assert "Score 92/100" in cal_block
    assert "Score 5/100" in cal_block
    assert "Wire bonding EDM noise" in cal_block

    exported = export_reviews_json(db_path=db_path)
    assert delete_review("REC-LOW", db_path=db_path) is True
    assert len(list_reviews(db_path=db_path)) == 1

    imported = import_reviews_json(exported, db_path=db_path)
    assert imported == 2
    assert len(list_reviews(db_path=db_path)) == 2


def test_patent_pdf_storage_and_brief(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch

    from project_aether.core.llm_advisor import (
        delete_patent_pdf,
        generate_technical_brief,
        load_patent_pdf,
        save_patent_pdf,
    )

    pdf_dir = tmp_path / "patent_pdfs"
    sample_bytes = b"%PDF-1.4 fake patent pdf content"
    saved_path = save_patent_pdf("071-049-022", sample_bytes, pdf_dir=pdf_dir)
    assert saved_path.exists()
    assert load_patent_pdf("071-049-022", pdf_dir=pdf_dir) == sample_bytes

    mock_resp = SimpleNamespace(text="## Apparatus\nNickel cathode in H2.")
    with patch("project_aether.core.llm_advisor.generate_content", return_value=mock_resp) as mock_call:
        brief = generate_technical_brief(
            title="Test",
            abstract="Short",
            claims="",
            jurisdiction="RU",
            status_summary="Refused",
            classifications=["H05H 1/00"],
            output_language="Hungarian",
            api_key="fake",
            pdf_bytes=sample_bytes,
        )
    assert "Uploaded Full Patent PDF" in brief
    assert "Nickel cathode" in brief
    assert isinstance(mock_call.call_args.kwargs["contents"], list)

    assert delete_patent_pdf("071-049-022", pdf_dir=pdf_dir) is True
    assert load_patent_pdf("071-049-022", pdf_dir=pdf_dir) is None
