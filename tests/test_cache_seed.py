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
