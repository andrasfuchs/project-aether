import asyncio
import time
from xml.etree import ElementTree as ET

from project_aether.tools.epo_api import EPOConnector
from project_aether.tools.inpadoc import StatusSeverity, analyze_legal_status
from project_aether.tools.lens_api import LensConnector, RateLimitError


def test_lens_grouped_synonym_query():
    connector = LensConnector(api_token="test-token")
    query = connector.build_keyword_search_query(
        jurisdictions=["RU"],
        start_date=None,
        positive_keywords=[["spark", "electric discharge"], ["hydrogen"]],
        negative_keywords=["spark plug"],
        language="HU",
    )
    assert query["language"] == "other"
    must = query["query"]["bool"]["must"]
    # 1 jurisdiction + 2 positive groups
    assert len(must) == 3
    assert len(query["query"]["bool"]["must_not"]) == 1
    include_fields = {
        next(iter(clause["match_phrase"]))
        for clause in must[1]["bool"]["should"]
    }
    assert "description" in include_fields
    exclude_fields = {
        next(iter(clause["match_phrase"]))
        for clause in query["query"]["bool"]["must_not"][0]["bool"]["should"]
    }
    assert "description" not in exclude_fields


def test_lens_saves_each_page_and_resumes_after_the_scroll_dies():
    connector = LensConnector(api_token="test-token")
    calls: list[dict] = []

    async def fake_search(payload):
        calls.append(payload)
        if len(calls) == 1:
            return {
                "total": 3,
                "scroll_id": "scroll-1",
                "data": [
                    {"lens_id": "a", "date_published": "2001-01-01"},
                    {"lens_id": "b", "date_published": "2001-01-02"},
                ],
            }
        if "scroll_id" in payload:
            raise RateLimitError("limit")
        return {
            "total": 1,
            "data": [
                {"lens_id": "b", "date_published": "2001-01-02"},
                {"lens_id": "c", "date_published": "2001-02-01"},
            ],
        }

    connector.search_patents = fake_search  # type: ignore[method-assign]
    batches: list[tuple[list[str], str | None]] = []

    def on_batch(records, meta):
        batches.append(([row["lens_id"] for row in records], meta["resume_from_date"]))

    result = asyncio.run(
        connector.search_by_jurisdiction(
            jurisdiction=None,
            start_date=None,
            end_date="2026-12-10",
            positive_keywords=[["spark"]],
            negative_keywords=[],
            limit=None,
            on_batch=on_batch,
        )
    )

    assert [row["lens_id"] for row in result["data"]] == ["a", "b", "c"]
    assert result["total_from_api"] == 3
    assert batches == [(["a", "b"], "2001-01-02"), (["c"], "2001-02-01")]
    resumed = calls[2]
    assert resumed["sort"] == [{"date_published": "asc"}]
    assert resumed["query"]["bool"]["must"][0]["range"]["date_published"]["gte"] == "2001-01-02"


def test_lens_saves_the_page_and_returns_when_the_minute_is_up():
    connector = LensConnector(api_token="test-token")
    calls: list[dict] = []

    async def fake_search(payload):
        calls.append(payload)
        return {
            "total": 4,
            "scroll_id": "scroll-1",
            "data": [
                {"lens_id": "a", "date_published": "2001-01-01"},
                {"lens_id": "b", "date_published": "2001-01-02"},
            ],
        }

    connector.search_patents = fake_search  # type: ignore[method-assign]
    saved: list[list[str]] = []

    result = asyncio.run(
        connector.search_by_jurisdiction(
            jurisdiction=None,
            start_date=None,
            end_date="2026-12-11",
            positive_keywords=[["spark"]],
            negative_keywords=[],
            limit=None,
            deadline=time.monotonic(),
            on_batch=lambda records, _meta: saved.append([row["lens_id"] for row in records]),
        )
    )

    assert result["time_slice"] is True
    assert [row["lens_id"] for row in result["data"]] == ["a", "b"]
    assert saved == [["a", "b"]]
    assert len(calls) == 1


def test_lens_resume_keeps_reporting_when_a_page_is_already_saved():
    connector = LensConnector(api_token="test-token")

    async def fake_search(_payload):
        await asyncio.sleep(0.01)
        return {
            "total": 2,
            "data": [{"lens_id": "a", "date_published": "2001-01-01"}],
        }

    connector.search_patents = fake_search  # type: ignore[method-assign]
    events: list[dict] = []
    result = asyncio.run(
        connector.search_by_jurisdiction(
            jurisdiction=None,
            start_date=None,
            end_date="2026-12-11",
            positive_keywords=[["spark"]],
            negative_keywords=[],
            limit=None,
            skip_ids={"a"},
            known_total=2,
            progress_callback=events.append,
        )
    )

    messages = [str(event["message"]) for event in events]
    assert result["data"] == []
    assert any(message.startswith("restored") for message in messages)
    assert any(message.startswith("waiting on Lens") for message in messages)
    assert any("already downloaded" in message for message in messages)
    assert events[-1]["completed"] == 1


def test_epo_normalize_grouped_keywords():
    normalized = EPOConnector._normalize_keyword_list(
        [["spark", "electric discharge"], ["hydrogen", "spark"]]
    )
    assert normalized == ["spark", "electric discharge", "hydrogen"]


def test_epo_extract_legal_status_does_not_misclassify_granted():
    xml = """
    <ops:world-patent-data xmlns:ops="http://ops.epo.org">
      <ops:patent-family>
        <ops:family-member>
          <ops:legal>
            <ops:L008EP>GRNT</ops:L008EP>
            <ops:L019EP>20240501</ops:L019EP>
          </ops:legal>
          <ops:legal>
            <ops:L008EP>STAA</ops:L008EP>
            <ops:L019EP>20230101</ops:L019EP>
          </ops:legal>
        </ops:family-member>
      </ops:patent-family>
    </ops:world-patent-data>
    """
    connector = EPOConnector(consumer_key="k", consumer_secret="s")
    root = ET.fromstring(xml)
    status = connector._extract_legal_status(root)
    assert status["patent_status"] != "REFUSED"
    # Sorted ascending: oldest first, newest last
    assert status["events"][0]["event_code"] == "STAA"
    assert status["events"][-1]["event_code"] == "GRNT"


def test_inpadoc_sorts_events_chronologically():
    record = {
        "jurisdiction": "RU",
        "legal_status": {
            "patent_status": "ACTIVE",
            "events": [
                {"event_code": "GRNT", "date": "2024-06-01", "description": "Granted"},
                {"event_code": "STAA", "date": "2023-01-01", "description": "Published"},
            ],
        },
    }
    res = analyze_legal_status(record)
    assert res.code_found == "GRNT"
    assert res.is_active is True

    refused_record = {
        "jurisdiction": "RU",
        "legal_status": {
            "patent_status": "DISCONTINUED",
            "events": [
                {"event_code": "FC9A", "date": "2024-02-01", "description": "Refusal"},
            ],
        },
    }
    ref_res = analyze_legal_status(refused_record)
    assert ref_res.is_refused is True
    assert ref_res.severity == StatusSeverity.HIGH
