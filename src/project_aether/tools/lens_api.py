"""
Lens.org API Wrapper for Project Aether.
Implements the LensConnector class for patent search operations.
Follows the implementation plan from Section 10.1.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
)

from project_aether.core.config import get_config

# Configure Logging
logger = logging.getLogger("LensConnector")

# Include phrases may match the description. Exclude phrases stay on title,
# abstract, and claims: a description often cites engines or spark plugs as
# prior art, and that mention should not drop the patent.
_INCLUDE_TEXT_FIELDS = (
    "abstract",
    "biblio.invention_title.text",
    "claim",
    "description",
)
_EXCLUDE_TEXT_FIELDS = (
    "abstract",
    "biblio.invention_title.text",
    "claim",
)

# Mapping of jurisdiction codes to full country names for logging
JURISDICTION_NAMES = {
    "EP": "European Patent Office",
    "CN": "China",
    "JP": "Japan",
    "US": "United States",
    "DE": "Germany",
    "KR": "Republic of Korea",
    "GB": "United Kingdom",
    "FR": "France",
    "CA": "Canada",
    "RU": "Russia",
    "PL": "Poland",
    "RO": "Romania",
    "CZ": "Czech Republic",
    "NL": "Netherlands",
    "ES": "Spain",
    "IT": "Italy",
    "SE": "Sweden",
    "NO": "Norway",
    "FI": "Finland",
    "HU": "Hungary"
}


class LensAPIError(Exception):
    """Custom exception for Lens.org API failures."""


class RateLimitError(Exception):
    """Raised when API rate limit is hit."""


def _published_date(patent: dict[str, Any]) -> str | None:
    value = patent.get("date_published")
    if isinstance(value, str) and value:
        return value[:10]
    return None


def _matches_negative(patent: dict[str, Any], negative_keywords: list[str] | None) -> bool:
    """True when a negative phrase appears in the title or abstract."""
    if not negative_keywords:
        return False

    abstract_text = ""
    abstract = patent.get("abstract")
    if isinstance(abstract, list):
        abstract_text = " ".join(str(item.get("text", "")) for item in abstract if isinstance(item, dict))
    elif isinstance(abstract, str):
        abstract_text = abstract

    title_text = ""
    biblio = patent.get("biblio")
    title_data = biblio.get("invention_title") if isinstance(biblio, dict) else None
    if isinstance(title_data, list):
        title_text = " ".join(str(item.get("text", "")) for item in title_data if isinstance(item, dict))
    elif isinstance(title_data, dict):
        title_text = str(title_data.get("text", ""))
    elif isinstance(title_data, str):
        title_text = title_data

    combined = f"{abstract_text} {title_text}".lower()
    return any(term.lower() in combined for term in negative_keywords if term)


def _is_fatal_lens_error(exc: Exception) -> bool:
    text = str(exc)
    return any(f"Lens API error {code}" in text for code in ("400", "401", "403"))


def _emit_fetch_progress(
    progress_callback: Callable[[dict[str, Any]], None],
    *,
    fetched: int,
    total_from_api: int,
    target_limit: float,
    resumed: bool = False,
    detail: str | None = None,
) -> None:
    if total_from_api:
        expected_total = int(min(target_limit, total_from_api))
    elif target_limit != float("inf"):
        expected_total = int(target_limit)
    else:
        expected_total = fetched
    if detail:
        message = detail
    elif resumed and fetched:
        message = f"restored {fetched:,} saved patents, continuing..."
    elif total_from_api:
        message = f"found {fetched:,} of {int(total_from_api):,} patents"
    else:
        message = f"found {fetched:,} patents..."
    progress_callback({
        "message": message,
        "completed": fetched,
        "total": max(1, expected_total),
    })


class LensConnector:
    """
    The Researcher Agent's primary tool for accessing Lens.org.
    Implements rate limiting and resilient query execution.
    
    Based on implementation plan Section 10.1.
    """
    
    def __init__(self, api_token: str | None = None):
        """
        Initialize the Lens connector.
        
        Args:
            api_token: Lens.org API token. If None, loads from config.
        """
        self.config = get_config()
        self.api_token = api_token or self.config.lens_org_api_token
        self.base_url = self.config.lens_api_url
        
        if not self.api_token or self.api_token == "your_lens_api_token_here":
            logger.warning("⚠️ No valid LENS_ORG_API_TOKEN configured. API calls will fail.")
        
        self.headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }
        
        # Rate limiting state
        self._requests_made = 0
        self._window_start = datetime.now()

    @staticmethod
    def _normalize_lens_patent_record(patent: dict[str, Any]) -> dict[str, Any]:
        """
        Normalize a Lens patent record to the provider-neutral identifier contract.

        The normalized record keeps backwards-compatible Lens fields while adding:
        - `record_id`: canonical application-wide identifier
        - `epo_id`: nullable EPO identifier (always `None` in Lens provider)
        - provider metadata for provider-aware rendering and linking

        Args:
            patent: Raw patent record returned by Lens.org.

        Returns:
            Normalized patent record dictionary.
        """
        normalized = dict(patent)
        lens_id = normalized.get("lens_id")
        normalized["record_id"] = lens_id or normalized.get("record_id") or "UNKNOWN"
        normalized["lens_id"] = lens_id
        normalized.setdefault("epo_id", None)
        normalized["provider_name"] = "lens"
        normalized["provider_record_id"] = normalized["record_id"]
        normalized["provider_record_url"] = (
            f"https://www.lens.org/lens/patent/{lens_id}/frontpage"
            if lens_id
            else None
        )
        normalized.setdefault("provider_api_url", "https://api.lens.org/patent/search")
        return normalized

    async def _search_patents_with_wait_status(
        self,
        query: dict[str, Any],
        progress_callback: Callable[[dict[str, Any]], None] | None,
        *,
        fetched: int,
        total_from_api: int,
        target_limit: float,
    ) -> dict[str, Any]:
        """Keep the dashboard moving while a Lens page request is in flight."""
        if progress_callback is None:
            return await self.search_patents(query)

        stop = asyncio.Event()

        async def _pulse() -> None:
            started = time.monotonic()
            while not stop.is_set():
                elapsed = int(time.monotonic() - started)
                _emit_fetch_progress(
                    progress_callback,
                    fetched=fetched,
                    total_from_api=total_from_api,
                    target_limit=target_limit,
                    detail=f"waiting on Lens, {elapsed}s ({fetched:,} saved)",
                )
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                except TimeoutError:
                    continue

        pulse = asyncio.create_task(_pulse())
        try:
            return await self.search_patents(query)
        finally:
            stop.set()
            await pulse

    async def _check_rate_limit(self):
        """
        Internal rate limiting to respect API quotas.
        Implements a sliding window approach.
        """
        now = datetime.now()
        window_duration = timedelta(minutes=1)
        
        # Reset counter if window has passed
        if now - self._window_start > window_duration:
            self._requests_made = 0
            self._window_start = now
        
        # Check if we've exceeded the limit
        if self._requests_made >= self.config.max_requests_per_minute:
            sleep_time = 60 - (now - self._window_start).total_seconds()
            if sleep_time > 0:
                logger.info(f"Rate limit reached. Sleeping for {sleep_time:.1f}s")
                await asyncio.sleep(sleep_time)
                self._requests_made = 0
                self._window_start = datetime.now()
        
        self._requests_made += 1
    
    @retry(
        wait=wait_fixed(15),
        stop=stop_after_attempt(5),
        retry=retry_if_exception_type(RateLimitError),
    )
    async def search_patents(self, query_payload: dict) -> dict:
        """
        Execute a patent search with exponential backoff for rate limits.
        
        Args:
            query_payload: JSON query payload for Lens.org API
            
        Returns:
            JSON response from Lens.org API
            
        Raises:
            LensAPIError: If the API request fails
            RateLimitError: If rate limit is exceeded (triggers retry)
        """
        await self._check_rate_limit()
        
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                import json
                logger.debug(f"Sending query to Lens.org:\n{json.dumps(query_payload, indent=2)}")

                response = await client.post(
                    self.base_url,
                    headers=self.headers,
                    json=query_payload,
                )

                # Handle rate limiting
                if response.status_code == 429:
                    logger.warning("Rate limit hit (429). Retrying...")
                    raise RateLimitError("API rate limit exceeded")

                if response.status_code == 204:
                    # No Content (often means scroll exhausted)
                    return {"data": [], "total": 0}

                # Handle other errors
                if response.status_code != 200:
                    # Don't throw RateLimitError on pure rate limit warnings to not failover
                    # if the provider can still be queried later
                    error_msg = f"Lens API error {response.status_code}: {response.text}"
                    logger.error(error_msg)
                    raise LensAPIError(error_msg)
                
                result = response.json()
                return result
                
        except httpx.TimeoutException as e:
            logger.error(f"Request timeout: {e}")
            raise LensAPIError(f"Request timeout: {e}")
        except httpx.RequestError as e:
            logger.error(f"Request error: {e}")
            raise LensAPIError(f"Request error: {e}")
        except RateLimitError:
            # Re-raise so Tenacity can catch it and retry indefinitely
            raise
        except Exception as e:
            logger.error(f"Unexpected error: {e}")
            raise LensAPIError(f"Unexpected error: {e}")
    
    def build_keyword_search_query(
        self,
        jurisdictions: list[str] | None,
        start_date: str | None,
        end_date: str | None = None,
        positive_keywords: list[list[str]] | None = None,
        negative_keywords: list[str] | None = None,
        patent_status_filter: list[str] | None = None,
        language: str = "EN",
        limit: int | None = 100,
    ) -> dict:
        """
        Construct a flexible keyword-based patent search query.
        
        Uses AND logic between groups of positive keywords. Within each group, uses OR logic (match ANY keyword in the group).
        Uses AND logic for negative keywords (exclude results containing ANY negative keyword).
        
        Args:
            jurisdictions: List of jurisdiction codes (e.g., ["RU", "PL"]), or None for no jurisdiction filter
            start_date: Start date in ISO format (YYYY-MM-DD), or None for infinite lookback
            end_date: End date in ISO format. If None, uses today.
            positive_keywords: Keywords to include (List of groups of synonyms)
            negative_keywords: Keywords to exclude (AND exclusion logic)
            patent_status_filter: Optional patent status filter
            language: Language code for the search query (e.g., "EN", "ZH", "AR"). Defaults to "EN".
            limit: Maximum number of results to return (default: 100)
            
        Returns:
            JSON query payload for Lens.org API
        """
        if end_date is None:
            end_date = datetime.now().strftime("%Y-%m-%d")
        
        supported_lens_languages = {"AR", "DE", "EN", "ES", "FR", "JA", "KO", "PT", "RU", "ZH"}
        
        if language in supported_lens_languages:
            lens_language = language
        else:
            lens_language = "other"
            
        if positive_keywords is None:
            positive_keywords = []
        if negative_keywords is None:
            negative_keywords = []

        # Clean up empty strings
        cleaned_positive_keywords = []
        for group in positive_keywords:
            cleaned_group = [term for term in group if term]
            if cleaned_group:
                cleaned_positive_keywords.append(cleaned_group)
        positive_keywords = cleaned_positive_keywords
        
        negative_keywords = [term for term in negative_keywords if term]
        if not positive_keywords:
            raise LensAPIError(
                "Lens keyword search requires at least one include keyword from the active sidebar keyword set."
            )

        must_clauses = []
        
        # Add jurisdiction filter only if jurisdictions are specified
        if jurisdictions is not None and len(jurisdictions) > 0:
            must_clauses.append({
                "terms": {
                    "jurisdiction": jurisdictions
                }
            })
        
        # Add date range filter only if start_date is provided (not infinite)
        if start_date is not None:
            must_clauses.append({
                "range": {
                    "date_published": {
                        "gte": start_date,
                        "lte": end_date,
                    }
                }
            })
        
        # Add patent status filter if provided
        if patent_status_filter is not None and len(patent_status_filter) > 0:
            must_clauses.append({
                "bool": {
                    "should": [
                        {"term": {"legal_status.patent_status": status}}
                        for status in patent_status_filter
                    ]
                }
            })
        
        # Build positive keyword clauses (AND between groups, OR within groups)
        for group in positive_keywords:
            group_should_clauses = []
            for term in group:
                group_should_clauses.extend(
                    {"match_phrase": {field: term}} for field in _INCLUDE_TEXT_FIELDS
                )
            must_clauses.append({
                "bool": {
                    "should": group_should_clauses
                }
            })

        # Exclude if any negative phrase hits title, abstract, or claims.
        must_not_clauses = []
        for term in negative_keywords:
            must_not_clauses.append({
                "bool": {
                    "should": [
                        {"match_phrase": {field: term}} for field in _EXCLUDE_TEXT_FIELDS
                    ]
                }
            })

        # Build the query with AND between groups, OR for group members, AND exclusion for negative
        query = {
            "query": {
                "bool": {
                    "must": must_clauses,
                    "must_not": must_not_clauses,
                }
            },
            "language": lens_language,
            "include": [
                "lens_id",
                "jurisdiction",
                "doc_number",
                "biblio.invention_title",
                "abstract",
                "claims",
                "legal_status",
                "biblio.parties.applicants",
                "biblio.parties.inventors",
                "date_published",
                "biblio.classifications_ipcr",
                "biblio.classifications_cpc",
            ],
        }

        if limit is not None:
            query["size"] = limit
        
        return query

    async def count_results(
        self,
        jurisdiction: str | None,
        start_date: str | None,
        end_date: str | None = None,
        positive_keywords: list[list[str]] | None = None,
        negative_keywords: list[str] | None = None,
        patent_status_filter: list[str] | None = None,
        language: str = "EN",
    ) -> int:
        """Return the Lens hit count for this query without downloading the patents."""
        jurisdictions = [jurisdiction] if jurisdiction else None
        query = self.build_keyword_search_query(
            jurisdictions,
            start_date,
            end_date,
            positive_keywords=positive_keywords,
            negative_keywords=negative_keywords,
            patent_status_filter=patent_status_filter,
            language=language,
            limit=1,
        )
        query["include"] = ["lens_id"]
        query["size"] = 1
        result = await self.search_patents(query)
        return int(result.get("total") or 0)

    async def search_by_jurisdiction(
        self,
        jurisdiction: str | None,
        start_date: str | None,
        end_date: str | None = None,
        positive_keywords: list[list[str]] | None = None,
        negative_keywords: list[str] | None = None,
        patent_status_filter: list[str] | None = None,
        language: str = "EN",
        limit: int | None = 100,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
        resume_from_date: str | None = None,
        skip_ids: set[str] | None = None,
        known_total: int | None = None,
        on_batch: Callable[[list[dict[str, Any]], dict[str, Any]], None] | None = None,
        deadline: float | None = None,
    ) -> dict:
        """
        Search Lens and invoke `on_batch` after every page.

        A scroll cursor expires after one minute, so a saved download is resumed
        with a new query from `resume_from_date` (publication date, ascending).
        Patents in `skip_ids` are not returned again. `data` contains only
        patents fetched during this call.
        """
        jurisdictions = [jurisdiction] if jurisdiction else None
        target_limit = limit if limit is not None else float("inf")
        # Unbounded downloads use a fixed page of 50 so each page can be saved
        # before the next request. Lens caps a single response at 1000.
        if target_limit == float("inf"):
            batch_size = 50
        else:
            batch_size = min(int(target_limit), 1000)

        skip_ids = set(skip_ids or ())
        total_from_api = int(known_total or 0)
        filtered_results: list[dict[str, Any]] = []
        excluded_count = 0
        resume_date = resume_from_date
        final_result: dict[str, Any] = {}
        use_scroll = target_limit > batch_size
        max_scroll_restarts = 12
        restarts = 0
        time_slice_hit = False

        if skip_ids and progress_callback:
            _emit_fetch_progress(
                progress_callback,
                fetched=len(skip_ids),
                total_from_api=total_from_api,
                target_limit=target_limit,
                resumed=True,
            )

        while len(skip_ids) < target_limit:
            query_start = start_date
            if resume_date and (query_start is None or resume_date > query_start):
                query_start = resume_date

            base_query = self.build_keyword_search_query(
                jurisdictions,
                query_start,
                end_date,
                positive_keywords=positive_keywords,
                negative_keywords=negative_keywords,
                patent_status_filter=patent_status_filter,
                language=language,
                limit=batch_size,
            )
            if use_scroll or resume_date:
                base_query["sort"] = [{"date_published": "asc"}]
            if use_scroll:
                base_query["scroll"] = "1m"

            scroll_id = None
            last_request_was_scroll = False
            try:
                while len(skip_ids) < target_limit:
                    last_request_was_scroll = scroll_id is not None
                    current_query = (
                        {"scroll_id": scroll_id, "scroll": "1m"}
                        if scroll_id
                        else base_query
                    )
                    result = await self._search_patents_with_wait_status(
                        current_query,
                        progress_callback,
                        fetched=len(skip_ids),
                        total_from_api=total_from_api,
                        target_limit=target_limit,
                    )
                    if not final_result:
                        final_result = result

                    raw_results = result.get("data", [])
                    scroll_id = result.get("scroll_id")
                    # The first page of a fresh query includes the full hit count.
                    # A resumed query reports only the remainder, so keep the first total.
                    reported_total = result.get("total")
                    if reported_total and not total_from_api:
                        total_from_api = int(reported_total)

                    if not raw_results:
                        break

                    new_ids: list[str] = []
                    kept: list[dict[str, Any]] = []
                    page_date = resume_date
                    for patent in raw_results:
                        if len(skip_ids) >= target_limit:
                            break
                        published = _published_date(patent)
                        if published and (page_date is None or published > page_date):
                            page_date = published
                        patent_id = str(patent.get("lens_id") or patent.get("record_id") or "")
                        if patent_id and patent_id in skip_ids:
                            continue
                        if patent_id:
                            skip_ids.add(patent_id)
                            new_ids.append(patent_id)
                        if _matches_negative(patent, negative_keywords):
                            excluded_count += 1
                            continue
                        kept.append(self._normalize_lens_patent_record(patent))

                    resume_date = page_date
                    filtered_results.extend(kept)
                    if new_ids and on_batch:
                        on_batch(
                            kept,
                            {
                                "fetched_ids": new_ids,
                                "fetched_raw": len(skip_ids),
                                "total_from_api": total_from_api,
                                "resume_from_date": resume_date,
                            },
                        )
                    if progress_callback:
                        detail = None
                        if not new_ids:
                            detail = (
                                f"{len(skip_ids):,} saved, this page was already downloaded"
                            )
                        _emit_fetch_progress(
                            progress_callback,
                            fetched=len(skip_ids),
                            total_from_api=total_from_api,
                            target_limit=target_limit,
                            detail=detail,
                        )

                    if deadline is not None and time.monotonic() >= deadline:
                        time_slice_hit = True
                        break
                    if not scroll_id or not use_scroll:
                        break
                    if total_from_api and len(skip_ids) >= total_from_api:
                        break
                break
            except (LensAPIError, RateLimitError) as exc:
                if _is_fatal_lens_error(exc) or restarts >= max_scroll_restarts:
                    raise
                # A failed first request with nothing saved should surface.
                # A failed scroll, or a retry after a checkpoint, starts a new query.
                if not last_request_was_scroll and not skip_ids:
                    raise
                restarts += 1
                logger.warning(
                    "Lens page failed after %s saved patents (%s). Continuing from %s.",
                    len(skip_ids),
                    exc,
                    resume_date or "the start",
                )
                if not last_request_was_scroll:
                    await asyncio.sleep(min(30, 5 * restarts))
                continue

        final_result["data"] = filtered_results
        final_result["filtered_total"] = len(filtered_results)
        final_result["total_from_api"] = total_from_api
        final_result["time_slice"] = time_slice_hit
        
        # Generate detailed logging
        if jurisdiction:
            country_name = JURISDICTION_NAMES.get(jurisdiction, jurisdiction)
        else:
            country_name = "All Countries"
        
        # Format keywords for logging (truncate if too long)
        pos_keywords_str = ", ".join([f"'{kw}'" for kw in (positive_keywords or [])[:3]])
        if positive_keywords and len(positive_keywords) > 3:
            pos_keywords_str += f" (+{len(positive_keywords) - 3} more)"
        
        neg_keywords_str = ", ".join([f"'{kw}'" for kw in (negative_keywords or [])[:3]])
        if negative_keywords and len(negative_keywords) > 3:
            neg_keywords_str += f" (+{len(negative_keywords) - 3} more)"
        
        # Create the detailed log message
        logger.info(
            f"Completed patent search in {country_name} "
            f"with {language} keywords: "
            f"positive={pos_keywords_str or 'none'} and "
            f"negative={neg_keywords_str or 'none'} "
            f"with {len(filtered_results)} results "
            f"(from {total_from_api} API results, {excluded_count} filtered by negative keywords)"
        )
        
        return final_result
    
    async def get_patent_by_lens_id(
        self,
        lens_id: str,
        *,
        include_full_text: bool = False,
    ) -> dict | None:
        """
        Retrieve a specific patent by its Lens ID.
        
        Args:
            lens_id: Lens unique identifier
            include_full_text: If True, also request full `description` text.
            
        Returns:
            Patent data or None if not found
        """
        include_fields = [
            "lens_id",
            "jurisdiction",
            "doc_number",
            "biblio.invention_title",
            "abstract",
            "claims",
            "legal_status",
            "biblio.parties.applicants",
            "biblio.parties.inventors",
            "date_published",
            "biblio.classifications_ipcr",
            "biblio.classifications_cpc",
            "biblio",
        ]
        if include_full_text:
            include_fields.append("description")

        query = {
            "query": {"term": {"lens_id": lens_id}},
            "size": 1,
            "include": include_fields,
        }
        
        try:
            result = await self.search_patents(query)
            data = result.get("data", [])
            if not data:
                return None
            return self._normalize_lens_patent_record(data[0])
        except LensAPIError as e:
            logger.error(f"Failed to retrieve patent {lens_id}: {e}")
            return None

    async def get_by_identifier(self, identifier: str) -> dict[str, Any] | None:
        """
        Provider-neutral identifier lookup helper.

        Args:
            identifier: Lens identifier value.

        Returns:
            Patent record dictionary or `None`.
        """
        return await self.get_patent_by_lens_id(identifier)

    async def health_check(self) -> dict[str, Any]:
        """
        Perform a lightweight Lens provider health check.

        This check validates token presence and token formatting readiness.
        It intentionally avoids a live search request to prevent unnecessary
        quota consumption in routine diagnostics.

        Returns:
            Dictionary containing health status details.
        """
        if not self.api_token or self.api_token == "your_lens_api_token_here":
            return {
                "provider": "lens",
                "ok": False,
                "message": "Missing or placeholder Lens API token.",
            }

        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return {
                "provider": "lens",
                "ok": False,
                "message": "Lens authorization header is not configured correctly.",
            }

        return {
            "provider": "lens",
            "ok": True,
            "message": "Lens token is configured (connectivity not probed).",
        }


# Convenience function for simple usage
async def search_patents_by_keywords(
    jurisdictions: list[str],
    positive_keywords: list[str],
    negative_keywords: list[str] | None = None,
    days_back: int = 7,
    patent_status_filter: list[str] | None = None,
) -> dict:
    """
    Quick search function for the last N days using keyword filtering.
    
    Args:
        jurisdictions: List of jurisdiction codes
        positive_keywords: Keywords to search for (OR logic)
        negative_keywords: Keywords to exclude (AND logic)
        days_back: Number of days to search back
        patent_status_filter: Optional patent status filter
        
    Returns:
        Search results from Lens.org
    """
    connector = LensConnector()
    end_date = datetime.now()
    start_date = end_date - timedelta(days=days_back)
    
    query = connector.build_keyword_search_query(
        jurisdictions=jurisdictions,
        start_date=start_date.strftime("%Y-%m-%d"),
        end_date=end_date.strftime("%Y-%m-%d"),
        positive_keywords=positive_keywords,
        negative_keywords=negative_keywords,
        patent_status_filter=patent_status_filter,
        limit=99,
    )
    
    return await connector.search_patents(query)
