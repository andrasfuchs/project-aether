from project_aether.core.llm import gemini_quota_message


def test_daily_quota_tells_the_user_to_raise_the_limit():
    message = gemini_quota_message(
        RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded for requests per day"),
        "gemini-4-hydrogen",
    )
    assert "daily quota is used up" in message
    assert "Request a higher daily quota" in message
    assert "click Run again" in message


def test_per_minute_limit_tells_the_user_to_wait():
    message = gemini_quota_message(
        RuntimeError("429 rate limit: requests per minute"),
        "gemini-4-hydrogen",
    )
    assert "Wait one minute" in message
    assert "daily quota is used up" not in message


def test_unspecified_429_says_when_to_contact_the_developer():
    message = gemini_quota_message(
        RuntimeError("429 RESOURCE_EXHAUSTED"),
        "gemini-4-hydrogen",
    )
    assert "Wait one minute" in message
    assert "contact the developer" in message
    assert "request a higher quota" in message
