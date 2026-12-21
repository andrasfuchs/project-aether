import httpx
import pytest

from project_aether.services import cache_seed
from project_aether.services.cache_seed import (
    CacheSeed,
    download_cache_seeds,
    drive_download_url,
    seeds_to_fetch,
)


def test_drive_url_confirms_the_large_file_download():
    url = drive_download_url("abc")
    assert url.startswith("https://drive.usercontent.google.com/download?")
    assert "id=abc" in url
    assert "confirm=t" in url


def test_present_files_are_kept_unless_replacement_is_confirmed(tmp_path, monkeypatch):
    missing = CacheSeed("abc", "scores.jsonl", "Gemini scores", 4)
    present = CacheSeed("def", "search.json", "Saved patent list", 4)
    (tmp_path / "search.json").write_bytes(b"1234")
    monkeypatch.setattr(cache_seed, "CACHE_SEEDS", (missing, present))

    assert [seed.relative_path for seed in seeds_to_fetch(overwrite=False, data_dir=tmp_path)] == [
        "scores.jsonl"
    ]
    assert [seed.relative_path for seed in seeds_to_fetch(overwrite=True, data_dir=tmp_path)] == [
        "scores.jsonl",
        "search.json",
    ]


def test_a_short_score_file_is_fetched_again(tmp_path, monkeypatch):
    scores = CacheSeed("abc", "scores.jsonl", "Gemini scores", 100)
    patents = CacheSeed("def", "search.json", "Saved patent list", 4)
    (tmp_path / "scores.jsonl").write_bytes(b"x" * 10)
    (tmp_path / "search.json").write_bytes(b"yyyy")
    monkeypatch.setattr(cache_seed, "CACHE_SEEDS", (scores, patents))

    assert [seed.relative_path for seed in seeds_to_fetch(overwrite=False, data_dir=tmp_path)] == [
        "scores.jsonl"
    ]


def test_download_rejects_a_body_shorter_than_content_length(tmp_path):
    seed = CacheSeed("abc", "scores.jsonl", "Gemini scores", 4)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"abcdefghij", headers={"content-length": "20"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(RuntimeError, match="stopped at"),
    ):
        download_cache_seeds([seed], data_dir=tmp_path, client=client)

    assert not (tmp_path / "scores.jsonl").exists()


def test_download_writes_the_file_and_drops_the_partial(tmp_path):
    seed = CacheSeed("abc", "nested/scores.jsonl", "Gemini scores", 4)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["id"] == "abc"
        return httpx.Response(200, content=b"abcdefghij")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        written = download_cache_seeds([seed], data_dir=tmp_path, client=client)

    target = tmp_path / "nested" / "scores.jsonl"
    assert written == [target]
    assert target.read_bytes() == b"abcdefghij"
    assert not target.with_name(target.name + ".partial").exists()


def test_download_rejects_a_drive_html_page_and_removes_the_partial(tmp_path):
    seed = CacheSeed("abc", "scores.jsonl", "Gemini scores", 4)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>sign in</html>")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(RuntimeError, match="web page"),
    ):
        download_cache_seeds([seed], data_dir=tmp_path, client=client)

    assert not (tmp_path / "scores.jsonl").exists()
    assert not (tmp_path / "scores.jsonl.partial").exists()


def test_parse_drive_modified_date_formats():
    from datetime import UTC, datetime

    today = datetime(2026, 12, 21, tzinfo=UTC)
    assert cache_seed._parse_drive_modified_date("Dec 11", today=today) == "2026-12-11"
    assert cache_seed._parse_drive_modified_date("Dec 25", today=today) == "2025-12-25"
    assert cache_seed._parse_drive_modified_date("Jan 5, 2024", today=today) == "2024-01-05"
    assert cache_seed._parse_drive_modified_date("5:30 PM", today=today) == "2026-12-21"


def test_discover_cache_seeds_lists_multilingual_search_folder():
    root_html = (
        '<div id="entry-data1"><a href="https://drive.google.com/drive/folders/data1">'
        '<div class="flip-entry-title">data</div></a></div></body>'
    )
    data_html = (
        '<div id="entry-sc1"><a href="https://drive.google.com/drive/folders/sc1">'
        '<div class="flip-entry-title">search_cache</div></a></div>'
        '<div id="entry-score1"><a href="https://drive.google.com/file/d/score1/view">'
        '<div class="flip-entry-title">scoring_cache.jsonl</div></a>'
        '<div class="flip-entry-last-modified"><div>Dec 11, 2026</div></div></div>'
        '<div id="entry-tr1"><a href="https://drive.google.com/file/d/tr1/view">'
        '<div class="flip-entry-title">translation_cache.jsonl</div></a>'
        '<div class="flip-entry-last-modified"><div>Dec 21, 2026</div></div></div></body>'
    )
    search_html = (
        '<div id="entry-en1"><a href="https://drive.google.com/file/d/en1/view">'
        '<div class="flip-entry-title">lens_EN_abc.json</div></a>'
        '<div class="flip-entry-last-modified"><div>Dec 21, 2026</div></div></div>'
        '<div id="entry-de1"><a href="https://drive.google.com/file/d/de1/view">'
        '<div class="flip-entry-title">lens_DE_def.json</div></a>'
        '<div class="flip-entry-last-modified"><div>Dec 20, 2026</div></div></div></body>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        fid = request.url.params["id"]
        if fid == "root1":
            return httpx.Response(200, text=root_html)
        if fid == "data1":
            return httpx.Response(200, text=data_html)
        if fid == "sc1":
            return httpx.Response(200, text=search_html)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        search_seeds = cache_seed.discover_cache_seeds("search", folder_id="root1", client=client)
        scoring_seeds = cache_seed.discover_cache_seeds("scoring", folder_id="root1", client=client)
        trans_seeds = cache_seed.discover_cache_seeds("translation", folder_id="root1", client=client)

    assert [s.relative_path for s in search_seeds] == [
        "search_cache/lens_DE_def.json",
        "search_cache/lens_EN_abc.json",
    ]
    assert cache_seed.latest_modified_date(search_seeds) == "2026-12-21"
    assert [s.relative_path for s in scoring_seeds] == ["scoring_cache.jsonl"]
    assert scoring_seeds[0].modified_date == "2026-12-11"
    assert [s.relative_path for s in trans_seeds] == ["translation_cache.jsonl"]
    assert trans_seeds[0].modified_date == "2026-12-21"


def test_local_cache_summary_and_button_label(tmp_path):
    sc_dir = tmp_path / "search_cache"
    sc_dir.mkdir()
    (sc_dir / "lens_EN_1.json").write_text("{}", encoding="utf-8")
    (sc_dir / "lens_DE_2.json").write_text("{}", encoding="utf-8")
    (sc_dir / "active_search.json").write_text("{}", encoding="utf-8")
    (sc_dir / "lens_FR_3.partial.meta.json").write_text("{}", encoding="utf-8")

    count, latest = cache_seed.local_cache_summary("search", data_dir=tmp_path)
    assert count == 2
    assert latest is not None and len(latest) == 10
    assert (
        cache_seed.format_bootstrap_button_label("Bootstrap search cache", count, latest)
        == f"Bootstrap search cache\n(2 files, {latest})"
    )
    assert (
        cache_seed.format_bootstrap_button_label("Bootstrap scoring cache", 0, None)
        == "Bootstrap scoring cache\n(0 files)"
    )
