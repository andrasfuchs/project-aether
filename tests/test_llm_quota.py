from project_aether.core.llm import gemini_quota_message
from project_aether.core.llm_scoring import (
    format_usd_amount,
    format_usd_range,
    reevaluation_cost_usd,
    typical_reevaluation_cost_usd,
)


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


def test_reevaluation_cost_scales_from_the_thirteen_thousand_patent_range():
    assert reevaluation_cost_usd(13_000, calibration=False) == (35.0, 90.0)
    assert reevaluation_cost_usd(13_000, calibration=True) == (50.0, 110.0)
    low, high = reevaluation_cost_usd(1_300, calibration=False)
    assert round(low, 2) == 3.50
    assert round(high, 2) == 9.00
    assert format_usd_range(low, high) == "$3.50–$9.00"
    assert format_usd_range(35, 90) == "$35–$90"
    assert typical_reevaluation_cost_usd(13_000, calibration=False) == 62.5
    assert format_usd_amount(typical_reevaluation_cost_usd(13_000, calibration=True)) == "$80"


def test_unspecified_429_says_when_to_contact_the_developer():
    message = gemini_quota_message(
        RuntimeError("429 RESOURCE_EXHAUSTED"),
        "gemini-4-hydrogen",
    )
    assert "Wait one minute" in message
    assert "contact the developer" in message
    assert "request a higher quota" in message
