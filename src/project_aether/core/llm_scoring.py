"""
Defaults and helpers for LLM-based patent scoring.
"""

from __future__ import annotations

from collections.abc import Iterable

DEFAULT_SCORING_MODEL = "gemini-4-hydrogen"
DEFAULT_SCORING_THINKING_LEVEL = "low"
MAX_CONCURRENT_SCORING = 15

# Typical Gemini 4 Hydrogen re-score of 13,000 patents at Standard rates
# ($1.50 / 1M input, $7.50 / 1M output, including thinking).
_REEVALUATION_REFERENCE_PATENTS = 13_000
_REEVALUATION_COST_USD = {
    False: (35.0, 90.0),
    True: (50.0, 110.0),
}

DEFAULT_SCORING_SYSTEM_PROMPT = (
    "You are a patent relevance scoring model for anomalous energy research "
    "(sparks/discharges in hydrogen or water vapor, plasma physics, anomalous heat, LENR, transmutation).\n"
    "Score the patent from 0 to 100 based on the title, abstract, IPC/CPC classifications, and legal status provided.\n"
    "Use the following weighting guidance:\n"
    "- Strong evidence of anomalous heat, LENR, or excess energy: +35\n"
    "- Experimental apparatus or repeatable test setup in H2/D2/water vapor plasma: +20\n"
    "- Plasma discharge, transmutation, or low-temperature fusion: +15\n"
    "- Vague or speculative claims without physical mechanism/data: -15\n"
    "- Conventional combustion, spark plugs, EDM/wire-bonding/machining, standard electrolysis, or unrelated tech: -35\n"
    "Incorporate the active keyword groups and exclude terms into your judgment:\n"
    "Positive keyword groups (AND between groups, OR within a group): {positive_keywords}\n"
    "Negative / exclude terms: {negative_keywords}\n"
    "{calibration_examples}"
    "Return JSON only matching the schema: "
    "score (0-100), title_en (concise English translation of the title, or original if already English), "
    "domain_category (short label like 'Anomalous Plasma/LENR', 'Automotive/ICE', 'EDM/Machining', 'Standard Electrolysis', 'Other'), "
    "tags (array of short terms), features (array of short notable technical phrases), "
    "and rationale (1-2 concise sentences explaining why this score was assigned)."
)


def format_keyword_groups(positive_keywords: Iterable[str | Iterable[str]]) -> str:
    """Format grouped or flat positive keywords deterministically."""
    formatted_groups: list[str] = []
    for item in positive_keywords:
        if isinstance(item, (list, tuple, set)):
            terms = sorted({str(t).strip() for t in item if str(t).strip()})
            if terms:
                formatted_groups.append("(" + " OR ".join(terms) + ")")
        else:
            term = str(item).strip()
            if term:
                formatted_groups.append(term)
    return " AND ".join(sorted(formatted_groups)) or "None"


def reevaluation_cost_usd(patent_count: int, *, calibration: bool) -> tuple[float, float]:
    """Low and high typical USD cost for forcing a new Gemini score on this many patents."""
    low, high = _REEVALUATION_COST_USD[bool(calibration)]
    scale = max(0, int(patent_count)) / _REEVALUATION_REFERENCE_PATENTS
    return low * scale, high * scale


def format_usd_amount(value: float) -> str:
    """One dollar figure for a button label."""
    if value < 10:
        return f"${value:.2f}"
    return f"${value:.0f}"


def format_usd_range(low: float, high: float) -> str:
    """Compact dollar range for a button label."""
    return f"{format_usd_amount(low)}–{format_usd_amount(high)}"


def typical_reevaluation_cost_usd(patent_count: int, *, calibration: bool) -> float:
    """Midpoint of the typical USD range for this many patents."""
    low, high = reevaluation_cost_usd(patent_count, calibration=calibration)
    return (low + high) / 2


def apply_prompt_placeholders(
    prompt: str,
    positive_keywords: Iterable[str | Iterable[str]],
    negative_keywords: Iterable[str],
    calibration_examples: str = "",
) -> str:
    positive_text = format_keyword_groups(positive_keywords)
    negative_text = ", ".join(sorted({str(t).strip() for t in negative_keywords if str(t).strip()})) or "None"
    return (
        prompt
        .replace("{positive_keywords}", positive_text)
        .replace("{negative_keywords}", negative_text)
        .replace("{calibration_examples}", calibration_examples)
    )
