"""
Analyst Agent for Project Aether.
Performs forensic legal-status analysis, native-multilingual LLM scoring,
and intelligence triage of patent records.
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from project_aether.core.config import get_config
from project_aether.core.keyword_helpers import get_active_english_keywords
from project_aether.core.llm import (
    QuotaExhaustedError,
    estimate_cost_usd,
    extract_usage_tokens,
    generate_content,
)
from project_aether.core.llm_scoring import (
    DEFAULT_SCORING_MODEL,
    DEFAULT_SCORING_SYSTEM_PROMPT,
    DEFAULT_SCORING_THINKING_LEVEL,
    MAX_CONCURRENT_SCORING,
    apply_prompt_placeholders,
)
from project_aether.core.scoring_cache import (
    get_cached_score,
    load_scoring_cache,
    prompt_hash,
    set_cached_score,
)
from project_aether.core.translation_service import (
    get_cached_translation,
    load_translation_cache,
    set_cached_translation,
    translate_text,
)
from project_aether.tools.inpadoc import (
    StatusAnalysis,
    StatusSeverity,
    analyze_legal_status,
)

logger = logging.getLogger("AnalystAgent")

_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SCORING)
_scoring_cache_lock = threading.Lock()
_translation_cache_lock = threading.Lock()
_ui_yield = itertools.count()


def _yield_to_ui() -> None:
    """Let the page paint while a large cached batch is rebuilt."""
    if next(_ui_yield) % 250 == 0:
        time.sleep(0)


class PatentScoringResponse(BaseModel):
    score: float = Field(ge=0, le=100)
    title_en: str = ""
    domain_category: str = ""
    tags: list[str] = Field(default_factory=list)
    features: list[str] = Field(default_factory=list)
    rationale: str = ""


def _safe_get_nested(data: dict[str, Any], path: str, default: Any = None) -> Any:
    keys = path.split(".")
    current: Any = data
    for key in keys:
        if isinstance(current, dict):
            current = current.get(key)
            if current is None:
                return default
        else:
            return default
    return current if current is not None else default


def _extract_party_names(parties_data: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(parties_data, list):
        return names
    for party in parties_data:
        if not isinstance(party, dict):
            continue
        name = None
        extracted = party.get("extracted_name")
        if isinstance(extracted, dict):
            name = extracted.get("value")
        if not name:
            name = party.get("name") or party.get("full_name")
        if name and isinstance(name, str):
            names.append(name.strip())
    return names


def _pick_preferred_text_with_lang(data: Any, fallback: str = "") -> tuple[str, str | None]:
    """Return `(text, lang)` preferring `lang == 'en'` when a list of variants is provided."""
    if isinstance(data, list) and data:
        first_valid: tuple[str, str | None] | None = None
        for item in data:
            if isinstance(item, dict):
                text = str(item.get("text") or "").strip()
                lang = str(item.get("lang") or "").strip().lower() or None
            else:
                text = str(item).strip()
                lang = None
            if not text:
                continue
            if lang == "en":
                return text, "en"
            if first_valid is None:
                first_valid = (text, lang)
        if first_valid is not None:
            return first_valid
        return fallback, None
    if isinstance(data, dict):
        text = str(data.get("text") or "").strip()
        lang = str(data.get("lang") or "").strip().lower() or None
        return (text or fallback), lang
    if isinstance(data, str):
        return (data or fallback), None
    return fallback, None


def _scoring_text_with_langs(
    patent_record: dict[str, Any],
) -> tuple[str, str, str | None, str, str | None]:
    """Record id, title/lang, and abstract/lang preferring English when Lens provides it."""
    record_id = str(
        patent_record.get("record_id")
        or patent_record.get("lens_id")
        or patent_record.get("epo_id")
        or "UNKNOWN"
    )
    title_data = _safe_get_nested(patent_record, "biblio.invention_title")
    title, title_lang = _pick_preferred_text_with_lang(title_data, fallback="Untitled")

    abstract_en = patent_record.get("abstract_en")
    if abstract_en:
        abstract = str(abstract_en)
        abstract_lang: str | None = "en"
    else:
        abstract, abstract_lang = _pick_preferred_text_with_lang(
            patent_record.get("abstract", ""), fallback=""
        )
    return record_id, title, title_lang, abstract, abstract_lang


def _scoring_text(patent_record: dict[str, Any]) -> tuple[str, str, str]:
    """Record id, title, and abstract used for the scoring cache key."""
    record_id, title, _title_lang, abstract, _abstract_lang = _scoring_text_with_langs(patent_record)
    return record_id, title, abstract


@dataclass
class BatchScoreResult:
    """Scores finished so far. Stopped runs still include every patent already in the cache."""

    assessments: list[PatentAssessment]
    stopped: bool = False
    quota_message: str | None = None
    unscored_count: int = 0
    counts: dict[str, int] | None = None
    matched_ids: set[str] = field(default_factory=set)


@dataclass
class PatentAssessment:
    """Complete assessment of a patent's intelligence value."""

    record_id: str
    lens_id: str | None
    epo_id: str | None
    provider_name: str
    provider_record_url: str | None
    jurisdiction: str
    doc_number: str
    title: str
    inventors: list[str]

    # Legal analysis
    status_analysis: StatusAnalysis

    # Semantic analysis
    relevance_score: float
    is_anomalous: bool
    classification_tags: list[str]
    llm_tags: list[str]
    llm_features: list[str]

    # Summary
    intelligence_value: str  # "HIGH", "MEDIUM", "LOW"
    summary: str

    # Extended metadata
    title_en: str | None = None
    domain_category: str = ""
    rationale: str = ""
    legal_history_url: str | None = None
    date_published: str | None = None
    applicants: list[str] = field(default_factory=list)
    all_classifications: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "lens_id": self.lens_id,
            "epo_id": self.epo_id,
            "provider_name": self.provider_name,
            "provider_record_url": self.provider_record_url,
            "legal_history_url": self.legal_history_url,
            "jurisdiction": self.jurisdiction,
            "doc_number": self.doc_number,
            "date_published": self.date_published,
            "title": self.title,
            "title_en": self.title_en,
            "inventors": self.inventors,
            "applicants": self.applicants,
            "status_analysis": self.status_analysis.to_dict(),
            "relevance_score": self.relevance_score,
            "is_anomalous": self.is_anomalous,
            "classification_tags": self.classification_tags,
            "all_classifications": self.all_classifications,
            "llm_tags": self.llm_tags,
            "llm_features": self.llm_features,
            "domain_category": self.domain_category,
            "rationale": self.rationale,
            "intelligence_value": self.intelligence_value,
            "summary": self.summary,
        }


class AnalystAgent:
    """
    The Domain Expert Agent.
    Performs forensic analysis and native-multilingual LLM scoring of patent data.
    """

    def __init__(
        self,
        keyword_config: dict[str, Any] | None = None,
        scoring_system_prompt: str | None = None,
        scoring_model: str | None = None,
        scoring_thinking_level: str | None = None,
        relevance_threshold: float = 40.0,
        high_threshold: float = 70.0,
        calibration_examples: str = "",
        enable_gemini: bool = True,
        enable_scoring: bool | None = None,
        cache_progress_callback: Callable[[int], None] | None = None,
    ):
        self.logger = logger
        self.config = get_config()
        self.enable_gemini = enable_gemini
        self.enable_scoring = enable_gemini if enable_scoring is None else enable_scoring
        self.scoring_system_prompt = scoring_system_prompt or DEFAULT_SCORING_SYSTEM_PROMPT
        self.scoring_model = scoring_model or self.config.llm_scoring_model or DEFAULT_SCORING_MODEL
        self.scoring_thinking_level = (
            scoring_thinking_level
            or self.config.llm_scoring_thinking_level
            or DEFAULT_SCORING_THINKING_LEVEL
        )
        self.relevance_threshold = float(relevance_threshold)
        self.high_threshold = max(float(high_threshold), self.relevance_threshold)
        self.calibration_examples = calibration_examples or ""
        self.scoring_cache = load_scoring_cache(on_progress=cache_progress_callback)
        self.translation_cache = load_translation_cache()
        self._batch_usage: dict[str, int] = {
            "cache_hits": 0,
            "api_calls": 0,
            "unscored": 0,
            "input_tokens": 0,
            "output_tokens": 0,
        }

        active_keyword_config = keyword_config or {"English": {"positive": [], "negative": []}}
        self.positive_groups, self.false_positive_keywords = get_active_english_keywords(
            active_keyword_config
        )
        self.anomalous_keywords = sorted(
            {term for group in self.positive_groups for term in group if term}
        )

        # Precompute deterministic system prompt once for batch prefix-cache efficiency
        self._resolved_system_prompt = apply_prompt_placeholders(
            self.scoring_system_prompt,
            self.positive_groups,
            self.false_positive_keywords,
            calibration_examples=self.calibration_examples,
        )
        self._prompt_hash = prompt_hash(self._resolved_system_prompt)

        self.high_value_classifications = {
            "G21B 3/00",  # Low temperature nuclear fusion
            "H01J 37/00",  # Discharge tubes
            "H05H 1/00",  # Plasma technique
            "C25B 1/00",  # Electrolytic production
        }

    def analyze_patent(
        self,
        patent_record: dict[str, Any],
        progress_callback: Callable[..., Any] | None = None,
        *,
        ignore_cache: bool = False,
        cache_only: bool = False,
    ) -> PatentAssessment | None:
        _ = progress_callback
        record_id, title, title_lang, abstract, abstract_lang = _scoring_text_with_langs(
            patent_record
        )
        search_language = str(patent_record.get("search_language") or "") or None
        if cache_only and not self._has_cached_score(record_id, title, abstract):
            _yield_to_ui()
            return None
        lens_id = patent_record.get("lens_id")
        epo_id = patent_record.get("epo_id")
        provider_name = patent_record.get("provider_name", "unknown")
        provider_record_url = patent_record.get("provider_record_url")
        legal_history_url = patent_record.get("legal_history_url")
        jurisdiction = patent_record.get("jurisdiction", "UNKNOWN")
        doc_number = patent_record.get("doc_number", "UNKNOWN")
        date_published = patent_record.get("date_published")

        inventors = _extract_party_names(
            _safe_get_nested(patent_record, "biblio.parties.inventors", [])
        )
        applicants = _extract_party_names(
            _safe_get_nested(patent_record, "biblio.parties.applicants", [])
        )

        status_analysis = analyze_legal_status(patent_record)

        claims = str(patent_record.get("claim_excerpt") or "")
        if not claims:
            claims_data = patent_record.get("claims_en") or patent_record.get("claims", "")
            if isinstance(claims_data, list) and claims_data:
                first_claim = claims_data[0]
                claims = (
                    first_claim.get("text", "")
                    if isinstance(first_claim, dict)
                    else str(first_claim)
                )
            else:
                claims = str(claims_data) if claims_data else ""

        classification_tags, all_classifications = self._extract_classification_tags(patent_record)

        llm_result = self._score_with_llm(
            record_id=record_id,
            title=title,
            abstract=abstract,
            jurisdiction=jurisdiction,
            classifications=all_classifications,
            status_summary=status_analysis.interpretation,
            ignore_cache=ignore_cache,
            title_lang=title_lang,
            abstract_lang=abstract_lang,
            search_language=search_language,
        )
        if llm_result.get("skipped") and (not self.enable_gemini or not self.enable_scoring):
            _yield_to_ui()
            return None
        relevance_score = llm_result["score"]
        title_en = llm_result.get("title_en") or patent_record.get("title_en") or None
        if title_en and title_en.strip().lower() == title.strip().lower():
            title_en = None
        domain_category = llm_result.get("domain_category", "")
        rationale = llm_result.get("rationale", "")
        llm_tags = llm_result["tags"]
        llm_features = llm_result["features"]

        abstract_for_keywords = llm_result.get("translated_abstract") or abstract
        searchable_text = f"{title_en or title} {abstract_for_keywords} {claims}".lower()
        is_anomalous = self._is_anomalous_content(searchable_text)

        intelligence_value = self._determine_intelligence_value(
            status_analysis,
            relevance_score,
            classification_tags,
        )

        summary = self._generate_summary(
            status_analysis,
            relevance_score,
            is_anomalous,
            classification_tags,
        )

        assessment = PatentAssessment(
            record_id=record_id,
            lens_id=lens_id,
            epo_id=epo_id,
            provider_name=provider_name,
            provider_record_url=provider_record_url,
            legal_history_url=legal_history_url,
            jurisdiction=jurisdiction,
            doc_number=doc_number,
            date_published=date_published,
            title=title,
            title_en=title_en,
            inventors=inventors,
            applicants=applicants,
            status_analysis=status_analysis,
            relevance_score=relevance_score,
            is_anomalous=is_anomalous,
            classification_tags=classification_tags,
            all_classifications=all_classifications,
            llm_tags=llm_tags,
            llm_features=llm_features,
            domain_category=domain_category,
            rationale=rationale,
            intelligence_value=intelligence_value,
            summary=summary,
        )
        _yield_to_ui()
        return assessment

    def _calculate_relevance_score(self, text: str) -> float:
        """Fallback keyword-based relevance score when LLM key is absent."""
        score = 0.0
        anomalous_hits = sum(1 for kw in self.anomalous_keywords if kw.lower() in text)
        score += anomalous_hits * 15
        false_positive_hits = sum(
            1 for kw in self.false_positive_keywords if kw.lower() in text
        )
        score -= false_positive_hits * 20
        if "hydrogen" in text or "deuterium" in text:
            score += 10
        if "plasma" in text or "discharge" in text:
            score += 10
        return max(0.0, min(100.0, score))

    def _has_cached_score(self, record_id: str, title: str, abstract: str) -> bool:
        with _scoring_cache_lock:
            cached = get_cached_score(
                self.scoring_cache,
                record_id,
                title,
                abstract,
                self._resolved_system_prompt,
                self.scoring_model,
                self.scoring_thinking_level,
                cached_prompt_hash=self._prompt_hash,
            )
        return cached is not None

    def _ensure_english_field(
        self,
        *,
        record_id: str,
        suffix: str,
        text: str,
        detected_lang: str | None,
        search_language: str | None,
    ) -> str:
        """Translate a non-English-only title/abstract to English and cache it for reuse."""
        if not text or not text.strip():
            return text
        if not detected_lang or detected_lang == "en":
            return text
        source_language = (
            search_language
            if search_language and search_language != "English"
            else detected_lang
        )
        cache_id = f"{record_id}_{suffix}"
        with _translation_cache_lock:
            cached = get_cached_translation(
                self.translation_cache, cache_id, source_language, "English"
            )
        if cached:
            return cached
        if not self.enable_gemini or not self.config.google_api_key:
            return text
        try:
            translated = translate_text(
                text,
                source_language,
                "English",
                self.config.google_api_key,
                model=self.config.llm_translation_model,
                thinking_level=self.config.llm_translation_thinking_level,
            )
        except QuotaExhaustedError:
            raise
        except Exception as exc:
            logger.warning(
                "Pre-scoring translation failed for %s (%s): %s", cache_id, source_language, exc
            )
            return text
        if not translated:
            return text
        with _translation_cache_lock:
            set_cached_translation(
                self.translation_cache,
                cache_id,
                source_language,
                "English",
                translated,
                model=self.config.llm_translation_model,
                original_text=text,
                persist=True,
            )
        return translated

    def _score_with_llm(
        self,
        *,
        record_id: str,
        title: str,
        abstract: str,
        jurisdiction: str,
        classifications: list[str],
        status_summary: str,
        ignore_cache: bool = False,
        title_lang: str | None = None,
        abstract_lang: str | None = None,
        search_language: str | None = None,
    ) -> dict[str, Any]:
        cached = None
        if not ignore_cache:
            with _scoring_cache_lock:
                cached = get_cached_score(
                    self.scoring_cache,
                    record_id,
                    title,
                    abstract,
                    self._resolved_system_prompt,
                    self.scoring_model,
                    self.scoring_thinking_level,
                    cached_prompt_hash=self._prompt_hash,
                )
        if cached:
            with _scoring_cache_lock:
                self._batch_usage["cache_hits"] += 1
            cached_score = float(cached.get("score", 0.0))
            logger.debug(
                "Using cached score for %s (%s): %.2f",
                record_id,
                jurisdiction,
                cached_score,
            )
            return {
                "score": cached_score,
                "title_en": cached.get("title_en") or "",
                "domain_category": cached.get("domain_category") or "",
                "tags": cached.get("tags", []) or [],
                "features": cached.get("features", []) or [],
                "rationale": cached.get("rationale") or "",
            }

        if not self.enable_gemini or not self.enable_scoring or not self.config.google_api_key:
            with _scoring_cache_lock:
                self._batch_usage["unscored"] += 1
            if not self.enable_gemini:
                reason = "Google Gemini disabled"
            elif not self.enable_scoring:
                reason = "Gemini scoring disabled"
            else:
                reason = "no GEMINI_API_KEY"
            logger.debug("LLM scoring skipped: %s", reason)
            return {
                "score": 0.0,
                "title_en": "",
                "domain_category": "",
                "tags": [],
                "features": [],
                "rationale": f"LLM scoring skipped ({reason}).",
                "skipped": True,
            }

        prompt_title = self._ensure_english_field(
            record_id=record_id,
            suffix="title",
            text=title,
            detected_lang=title_lang,
            search_language=search_language,
        )
        prompt_abstract = self._ensure_english_field(
            record_id=record_id,
            suffix="abstract",
            text=abstract,
            detected_lang=abstract_lang,
            search_language=search_language,
        )

        ipc_text = ", ".join(classifications[:10]) if classifications else "None"
        user_prompt = (
            f"Jurisdiction: {jurisdiction}\n"
            f"IPC/CPC: {ipc_text}\n"
            f"Legal Status: {status_summary}\n\n"
            f"Title:\n{prompt_title}\n\n"
            f"Abstract:\n{prompt_abstract}"
        )

        response = generate_content(
            api_key=self.config.google_api_key,
            model=self.scoring_model,
            contents=user_prompt,
            system_instruction=self._resolved_system_prompt,
            temperature=0.1,
            thinking_level=self.scoring_thinking_level,
            response_schema=PatentScoringResponse,
            response_mime_type="application/json",
        )

        parsed = self._parse_llm_json(response.text or "{}")
        in_tok, out_tok = extract_usage_tokens(response)
        with _scoring_cache_lock:
            self._batch_usage["api_calls"] += 1
            self._batch_usage["input_tokens"] += in_tok
            self._batch_usage["output_tokens"] += out_tok
        score = max(0.0, min(100.0, float(parsed.get("score", 0.0))))
        title_en = str(parsed.get("title_en") or "").strip()
        if not title_en and prompt_title != title:
            title_en = prompt_title
        domain_category = str(parsed.get("domain_category") or "").strip()
        rationale = str(parsed.get("rationale") or "").strip()

        raw_tags = parsed.get("tags") or []
        if not isinstance(raw_tags, list):
            raw_tags = [str(raw_tags)]
        tags = [str(tag).strip() for tag in raw_tags if str(tag).strip()]

        raw_features = parsed.get("features") or []
        if not isinstance(raw_features, list):
            raw_features = [str(raw_features)]
        features = [str(f).strip() for f in raw_features if str(f).strip()]

        logger.debug("Determined LLM score for %s (%s): %.2f", record_id, jurisdiction, score)

        with _scoring_cache_lock:
            set_cached_score(
                self.scoring_cache,
                record_id=record_id,
                title=title,
                abstract=abstract,
                system_message=self._resolved_system_prompt,
                model=self.scoring_model,
                thinking_level=self.scoring_thinking_level,
                score=score,
                title_en=title_en,
                domain_category=domain_category,
                tags=tags,
                features=features,
                rationale=rationale,
                persist=True,
            )

        return {
            "score": score,
            "title_en": title_en,
            "domain_category": domain_category,
            "tags": tags,
            "features": features,
            "rationale": rationale,
            "translated_abstract": prompt_abstract if prompt_abstract != abstract else "",
        }

    def _parse_llm_json(self, text: str) -> dict[str, Any]:
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", cleaned, re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(0))
                except json.JSONDecodeError:
                    pass
        return {}

    def _is_anomalous_content(self, text: str) -> bool:
        for keyword in self.anomalous_keywords:
            if keyword.lower() in text:
                return True
        return bool(("over-unity" in text or "excess" in text) and ("energy" in text or "heat" in text))

    def _extract_classification_tags(
        self, patent_record: dict[str, Any]
    ) -> tuple[list[str], list[str]]:
        high_value_tags: list[str] = []
        all_symbols: list[str] = []

        for field_path in ("biblio.classifications_ipcr", "biblio.classifications_cpc"):
            items = _safe_get_nested(patent_record, field_path, [])
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict):
                    symbol = str(item.get("symbol") or "").strip()
                    if symbol:
                        all_symbols.append(symbol)
                        if any(hv in symbol for hv in self.high_value_classifications):
                            high_value_tags.append(symbol)

        return list(dict.fromkeys(high_value_tags)), list(dict.fromkeys(all_symbols))

    def _determine_intelligence_value(
        self,
        status_analysis: StatusAnalysis,
        relevance_score: float,
        classification_tags: list[str],
    ) -> str:
        """
        Determine priority tier driven primarily by relevance score,
        boosted when substantive refusal or high-value IPC/CPC codes are present.
        """
        if relevance_score >= self.high_threshold:
            return "HIGH"

        if relevance_score >= self.relevance_threshold and (
            status_analysis.severity == StatusSeverity.HIGH or bool(classification_tags)
        ):
            return "HIGH"

        if relevance_score >= self.relevance_threshold:
            return "MEDIUM"

        if status_analysis.severity == StatusSeverity.HIGH and relevance_score >= 25.0:
            return "MEDIUM"

        return "LOW"

    def _generate_summary(
        self,
        status_analysis: StatusAnalysis,
        relevance_score: float,
        is_anomalous: bool,
        classification_tags: list[str],
    ) -> str:
        parts = []
        if status_analysis.is_refused:
            parts.append(f"🚨 Substantively refused: {status_analysis.refusal_reason}")
        elif status_analysis.is_withdrawn:
            parts.append("⚠️ Withdrawn by applicant")
        else:
            parts.append(f"ℹ️ {status_analysis.interpretation}")

        if relevance_score >= self.high_threshold:
            parts.append(f"📊 High relevance score: {relevance_score:.0f}/100")
        elif relevance_score >= self.relevance_threshold:
            parts.append(f"📊 Moderate relevance: {relevance_score:.0f}/100")
        else:
            parts.append(f"📊 Low relevance: {relevance_score:.0f}/100")

        if is_anomalous:
            parts.append("⚡ Contains anomalous phenomena terminology")
        if classification_tags:
            parts.append(f"🏷️ High-value classifications: {', '.join(classification_tags)}")
        return " | ".join(parts)

    def analyze_batch(
        self,
        patent_records: list[dict[str, Any]],
        progress_callback: Callable[[int, int, str, PatentAssessment | None], None] | None = None,
        *,
        ignore_cache: bool = False,
        cache_only: bool = False,
        stop_event: threading.Event | None = None,
        discard_low: bool = False,
        keep_low_ids: set[str] | None = None,
    ) -> BatchScoreResult:
        with _scoring_cache_lock:
            self._batch_usage = {
                "cache_hits": 0,
                "api_calls": 0,
                "unscored": 0,
                "input_tokens": 0,
                "output_tokens": 0,
            }
        total = len(patent_records)
        if cache_only:
            matched_ids: set[str] = set()
            collected, stopped, fast_counts = self._load_cached_assessments(
                patent_records,
                progress_callback=progress_callback,
                stop_event=stop_event,
                discard_low=discard_low,
                keep_low_ids=keep_low_ids,
                matched_ids=matched_ids,
            )
            ordered = self._assessments_in_record_order(patent_records, collected)
            return BatchScoreResult(
                assessments=ordered,
                stopped=stopped,
                counts=fast_counts,
                matched_ids=matched_ids,
            )
        records = patent_records
        collected, stopped, quota_message = self._score_records(
            records,
            ignore_cache=ignore_cache,
            cache_only=cache_only,
            stop_event=stop_event,
            progress_callback=progress_callback,
            total=total,
            completed_offset=0,
            status_label="Loading saved scores" if cache_only else "Analyzed",
        )
        if (stopped or quota_message) and not cache_only:
            done_ids = {assessment.record_id for assessment in collected}
            saved_records = []
            for record in patent_records:
                record_id, title, abstract = _scoring_text(record)
                if record_id in done_ids or not self._has_cached_score(record_id, title, abstract):
                    continue
                saved_records.append(record)
            if saved_records:
                extra, _, extra_quota = self._score_records(
                    saved_records,
                    ignore_cache=False,
                    cache_only=True,
                    stop_event=None,
                    progress_callback=progress_callback,
                    total=total,
                    completed_offset=len(collected),
                    status_label="Loading saved scores",
                )
                quota_message = quota_message or extra_quota
                collected.extend(extra)
        ordered = self._assessments_in_record_order(patent_records, collected)
        high_n = sum(1 for item in ordered if item.intelligence_value == "HIGH")
        med_n = sum(1 for item in ordered if item.intelligence_value == "MEDIUM")
        low_n = len(ordered) - high_n - med_n
        with _scoring_cache_lock:
            unscored_n = self._batch_usage["unscored"]
        state = "stopped" if stopped or quota_message else ("incomplete" if unscored_n else "complete")
        logger.info(
            "Batch scoring %s: %d/%d patents (HIGH=%d, MEDIUM=%d, LOW=%d, %s)",
            state,
            len(ordered),
            total,
            high_n,
            med_n,
            low_n,
            self._format_usage_summary(),
        )
        return BatchScoreResult(
            assessments=ordered,
            stopped=stopped,
            quota_message=quota_message,
            unscored_count=unscored_n,
        )

    def _assessments_in_record_order(
        self,
        patent_records: list[dict[str, Any]],
        assessments: list[PatentAssessment],
    ) -> list[PatentAssessment]:
        by_id = {assessment.record_id: assessment for assessment in assessments}
        ordered: list[PatentAssessment] = []
        seen: set[str] = set()
        for record in patent_records:
            record_id = _scoring_text(record)[0]
            assessment = by_id.get(record_id)
            if assessment is not None and record_id not in seen:
                ordered.append(assessment)
                seen.add(record_id)
        return ordered

    def _format_usage_summary(self) -> str:
        with _scoring_cache_lock:
            cache_hits = self._batch_usage["cache_hits"]
            api_calls = self._batch_usage["api_calls"]
            unscored = self._batch_usage["unscored"]
            in_tok = self._batch_usage["input_tokens"]
            out_tok = self._batch_usage["output_tokens"]
        total_tok = in_tok + out_tok
        cost = estimate_cost_usd(self.scoring_model, in_tok, out_tok)
        cost_text = f"${cost:.2f}" if cost is not None else "cost n/a"
        parts = [f"{cache_hits} cached", f"{api_calls} API"]
        if unscored:
            parts.append(f"{unscored} unscored")
        parts.extend([f"{total_tok:,} tokens", cost_text])
        return ", ".join(parts)

    def _format_scoring_progress(
        self,
        *,
        language: str,
        high_n: int,
        med_n: int,
        low_n: int,
        remaining: int,
        processed_in_batch: int,
        elapsed: float,
    ) -> str:
        lang_prefix = f"{language} " if language else ""
        if processed_in_batch > 0 and elapsed > 0:
            rate = processed_in_batch / elapsed
            eta_minutes = (remaining / rate) / 60.0
            eta_text = f"{eta_minutes:.1f} minutes"
        else:
            eta_text = "calculating..."
        return (
            f"Analyzing {lang_prefix}patents using {self.scoring_model} "
            f"({self.scoring_thinking_level})... Found {high_n} high signal "
            f"({self.high_threshold:.0f}+), {med_n} medium signal "
            f"({self.relevance_threshold:.0f}-{self.high_threshold:.0f}) and "
            f"{low_n} low signal ({self.relevance_threshold:.0f}-) patents so far "
            f"({self._format_usage_summary()}). "
            f"{remaining} remaining, ETA: {eta_text}."
        )

    def _load_cached_assessments(
        self,
        patent_records: list[dict[str, Any]],
        *,
        progress_callback: Callable[[int, int, str, PatentAssessment | None], None] | None,
        stop_event: threading.Event | None,
        discard_low: bool = False,
        keep_low_ids: set[str] | None = None,
        matched_ids: set[str] | None = None,
    ) -> tuple[list[PatentAssessment], bool, dict[str, int]]:
        """Read saved scores on this thread so the page can show each one as it loads."""
        total = len(patent_records)
        collected: list[PatentAssessment] = []
        latest: PatentAssessment | None = None
        high_n = med_n = low_n = 0
        kept_ids = keep_low_ids or set()
        started_at = time.monotonic()
        last_log_at = started_at
        for checked, record in enumerate(patent_records, start=1):
            if stop_event is not None and stop_event.is_set():
                return collected, True, {"high": high_n, "medium": med_n, "low": low_n}
            record_id, title, abstract = _scoring_text(record)
            with _scoring_cache_lock:
                cached = get_cached_score(
                    self.scoring_cache,
                    record_id,
                    title,
                    abstract,
                    self._resolved_system_prompt,
                    self.scoring_model,
                    self.scoring_thinking_level,
                    cached_prompt_hash=self._prompt_hash,
                )
            if cached is not None:
                if matched_ids is not None:
                    matched_ids.add(record_id)
                cached_score = float(cached.get("score", 0.0))
                # Fast path: skip building full PatentAssessment objects for clearly-LOW
                # unreviewed patents when discard_low is active (score < 25 can never be
                # boosted to MEDIUM/HIGH by legal status or IPC/CPC).
                if (
                    discard_low
                    and record_id not in kept_ids
                    and cached_score < min(25.0, self.relevance_threshold)
                ):
                    low_n += 1
                    with _scoring_cache_lock:
                        self._batch_usage["cache_hits"] += 1
                else:
                    assessment = self.analyze_patent(record, cache_only=True)
                    if assessment is not None:
                        if assessment.intelligence_value == "HIGH":
                            high_n += 1
                            logger.debug(
                                "HIGH VALUE TARGET: %s (%s) - %s",
                                assessment.record_id,
                                assessment.jurisdiction,
                                assessment.summary,
                            )
                        elif assessment.intelligence_value == "MEDIUM":
                            med_n += 1
                        else:
                            low_n += 1
                        keep = (
                            not discard_low
                            or assessment.intelligence_value in ("HIGH", "MEDIUM")
                            or record_id in kept_ids
                        )
                        if keep:
                            collected.append(assessment)
                            latest = assessment
            now = time.monotonic()
            if now - last_log_at >= 5.0:
                logger.info(
                    "%s",
                    self._format_scoring_progress(
                        language=str(record.get("search_language") or ""),
                        high_n=high_n,
                        med_n=med_n,
                        low_n=low_n,
                        remaining=max(0, total - checked),
                        processed_in_batch=checked,
                        elapsed=now - started_at,
                    ),
                )
                last_log_at = now
            report = latest is not None or checked % 250 == 0 or checked == total
            if report and progress_callback is not None:
                progress_callback(
                    checked,
                    total,
                    f"Loading saved scores {high_n + med_n + low_n:,} found · checked {checked:,}/{total:,}",
                    latest,
                )
                latest = None
            if checked % 250 == 0:
                time.sleep(0)
        if total > 0 and (high_n + med_n + low_n) == 0:
            from collections import Counter

            entry_sig = Counter(
                (
                    str(e.get("model") or ""),
                    str(e.get("thinking_level") or ""),
                    prompt_hash(str(e.get("system_message") or "")),
                )
                for e in self.scoring_cache.get("entries", {}).values()
                if isinstance(e, dict)
            ).most_common(3)
            logger.warning(
                "Scoring cache matched 0/%d patents! "
                "cache_entries=%d, lookup=(%r, %r, %r), calibration_chars=%d, top_cache_sigs=%s",
                total,
                len(self.scoring_cache.get("entries", {})),
                self.scoring_model,
                self.scoring_thinking_level,
                self._prompt_hash,
                len(self.calibration_examples),
                entry_sig,
            )
        return collected, False, {"high": high_n, "medium": med_n, "low": low_n}

    def _score_records(
        self,
        patent_records: list[dict[str, Any]],
        *,
        ignore_cache: bool,
        cache_only: bool,
        stop_event: threading.Event | None,
        progress_callback: Callable[[int, int, str, PatentAssessment | None], None] | None,
        total: int,
        completed_offset: int,
        status_label: str,
        discard_low: bool = False,
        keep_low_ids: set[str] | None = None,
    ) -> tuple[list[PatentAssessment], bool, str | None]:
        if not patent_records:
            return [], False, None

        collected: list[PatentAssessment] = []
        completed = completed_offset
        stopped = False
        quota_message: str | None = None
        high_n = med_n = low_n = 0
        kept_ids = keep_low_ids or set()
        started_at = time.monotonic()
        last_log_at = started_at

        # Process already-cached patents inline without creating tens of thousands of futures.
        to_score: list[dict[str, Any]] = []
        if not ignore_cache:
            for record in patent_records:
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    return collected, stopped, quota_message
                record_id, title, abstract = _scoring_text(record)
                with _scoring_cache_lock:
                    cached = get_cached_score(
                        self.scoring_cache,
                        record_id,
                        title,
                        abstract,
                        self._resolved_system_prompt,
                        self.scoring_model,
                        self.scoring_thinking_level,
                        cached_prompt_hash=self._prompt_hash,
                    )
                if cached is None:
                    to_score.append(record)
                    continue
                completed += 1
                cached_score = float(cached.get("score", 0.0))
                latest: PatentAssessment | None = None
                if (
                    discard_low
                    and record_id not in kept_ids
                    and cached_score < min(25.0, self.relevance_threshold)
                ):
                    low_n += 1
                    with _scoring_cache_lock:
                        self._batch_usage["cache_hits"] += 1
                else:
                    assessment = self.analyze_patent(record, cache_only=True)
                    if assessment is not None:
                        if assessment.intelligence_value == "HIGH":
                            high_n += 1
                            logger.debug(
                                "HIGH VALUE TARGET: %s (%s) - %s",
                                assessment.record_id,
                                assessment.jurisdiction,
                                assessment.summary,
                            )
                        elif assessment.intelligence_value == "MEDIUM":
                            med_n += 1
                        else:
                            low_n += 1
                        keep = (
                            not discard_low
                            or assessment.intelligence_value in ("HIGH", "MEDIUM")
                            or record_id in kept_ids
                        )
                        if keep:
                            collected.append(assessment)
                            latest = assessment
                now = time.monotonic()
                if now - last_log_at >= 5.0:
                    logger.info(
                        "%s",
                        self._format_scoring_progress(
                            language=str(record.get("search_language") or ""),
                            high_n=high_n,
                            med_n=med_n,
                            low_n=low_n,
                            remaining=max(0, total - completed),
                            processed_in_batch=completed - completed_offset,
                            elapsed=now - started_at,
                        ),
                    )
                    last_log_at = now
                if progress_callback and (latest is not None or completed % 250 == 0 or completed == total):
                    progress_callback(
                        completed,
                        total,
                        f"Loaded {completed:,}/{total:,} saved scores",
                        latest,
                    )
                if completed % 250 == 0:
                    time.sleep(0)
        else:
            to_score = list(patent_records)

        if not to_score:
            return collected, stopped, quota_message

        # Reset timer for live API calls so ETA reflects actual Gemini throughput.
        api_started_at = time.monotonic()
        api_completed = 0
        max_in_flight = max(1, MAX_CONCURRENT_SCORING * 2)
        pending_iter = iter(to_score)
        future_to_record: dict[Any, dict[str, Any]] = {}
        pending: set[Any] = set()

        def _submit_more() -> None:
            while len(pending) < max_in_flight:
                try:
                    rec = next(pending_iter)
                except StopIteration:
                    return
                fut = _executor.submit(
                    self.analyze_patent,
                    rec,
                    ignore_cache=ignore_cache,
                    cache_only=cache_only,
                )
                future_to_record[fut] = rec
                pending.add(fut)

        def _take(future: Any) -> None:
            nonlocal completed, api_completed, quota_message, high_n, med_n, low_n, last_log_at
            record = future_to_record.pop(future, None) or {}
            if future.cancelled():
                return
            try:
                assessment = future.result()
            except QuotaExhaustedError as exc:
                quota_message = str(exc)
                return
            except Exception as exc:
                logger.error("Failed to analyze patent: %s", exc)
                assessment = None
            completed += 1
            api_completed += 1
            if assessment is not None:
                collected.append(assessment)
                if assessment.intelligence_value == "HIGH":
                    high_n += 1
                    logger.debug(
                        "HIGH VALUE TARGET: %s (%s) - %s",
                        assessment.record_id,
                        assessment.jurisdiction,
                        assessment.summary,
                    )
                elif assessment.intelligence_value == "MEDIUM":
                    med_n += 1
                else:
                    low_n += 1
            now = time.monotonic()
            if now - last_log_at >= 5.0:
                logger.info(
                    "%s",
                    self._format_scoring_progress(
                        language=str(record.get("search_language") or ""),
                        high_n=high_n,
                        med_n=med_n,
                        low_n=low_n,
                        remaining=max(0, total - completed),
                        processed_in_batch=api_completed,
                        elapsed=now - api_started_at,
                    ),
                )
                last_log_at = now
            if progress_callback:
                progress_callback(
                    completed,
                    total,
                    f"{status_label} {completed:,}/{total:,} patents",
                    assessment,
                )

        _submit_more()
        while pending:
            user_stop = stop_event is not None and stop_event.is_set()
            if user_stop or quota_message:
                stopped = user_stop
                still_running = []
                for future in list(pending):
                    if future.done():
                        _take(future)
                    elif not future.cancel():
                        still_running.append(future)
                if still_running:
                    finished, _ = wait(still_running, timeout=45)
                    for future in finished:
                        _take(future)
                break
            finished, pending = wait(pending, timeout=0.4, return_when=FIRST_COMPLETED)
            for future in finished:
                _take(future)
            if not (stop_event is not None and stop_event.is_set()) and not quota_message:
                _submit_more()
        return collected, stopped, quota_message

    def filter_high_priority(self, assessments: list[PatentAssessment]) -> list[PatentAssessment]:
        return [a for a in assessments if a.intelligence_value == "HIGH"]


def patents_for_reevaluation(
    records: list[dict[str, Any]],
    assessments: list[PatentAssessment],
    *,
    score_min: float,
    score_max: float,
) -> list[dict[str, Any]]:
    """Patents whose current score is inside the range, inclusive."""
    low = min(float(score_min), float(score_max))
    high = max(float(score_min), float(score_max))
    selected = {
        assessment.record_id
        for assessment in assessments
        if low <= float(getattr(assessment, "relevance_score", -1.0)) <= high
    }
    chosen: list[dict[str, Any]] = []
    for record in records:
        record_id = str(record.get("record_id") or record.get("lens_id") or record.get("epo_id") or "")
        if record_id in selected:
            chosen.append(record)
    return chosen


def merge_reevaluated_assessments(
    existing: list[PatentAssessment],
    updated: list[PatentAssessment],
) -> list[PatentAssessment]:
    """Replace matching patents and keep the previous order for the rest."""
    by_id = {assessment.record_id: assessment for assessment in existing}
    for assessment in updated:
        by_id[assessment.record_id] = assessment
    order = [assessment.record_id for assessment in existing]
    seen = set(order)
    merged = [by_id[record_id] for record_id in order if record_id in by_id]
    for assessment in updated:
        if assessment.record_id not in seen:
            merged.append(assessment)
    return merged
