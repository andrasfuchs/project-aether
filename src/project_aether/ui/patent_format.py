"""Pure formatters for patent claims and document links shown in Detailed Analysis."""

from __future__ import annotations

import ast
import html
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

_CLAIM_NUMBER = re.compile(r"^\s*(\d+)\s*[\.\)]\s*")
_CLAIM_REF = re.compile(r"\bclaims?\s+(\d+)\b", re.IGNORECASE)
_PROSE_CLAIM_SPLIT = re.compile(r"(?:^|\n)\s*(?=\d+\s*[\.\)]\s+\S)")
_KIND_SUFFIX = re.compile(r"(A1|A2|A3|A9|B1|B2|B3|S1|E1|H1|P\d)$", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedClaim:
    number: str
    kind_label: str
    preamble: str
    elements: list[str]


@dataclass(frozen=True)
class DocumentLink:
    label: str
    url: str
    direct_pdf: bool
    size_bytes: int | None = None

    @property
    def host(self) -> str:
        host = urlparse(self.url).netloc.lower()
        return host.removeprefix("www.")


def format_kilobytes(size_bytes: int) -> str:
    """File size in kilobytes, one decimal under 10 kB."""
    kilobytes = size_bytes / 1024
    if kilobytes < 10:
        return f"{kilobytes:.1f} kB"
    return f"{kilobytes:.0f} kB"


def replace_link(
    links: list[DocumentLink],
    label: str,
    *,
    url: str,
    direct_pdf: bool,
    size_bytes: int | None = None,
) -> list[DocumentLink]:
    """Replace the first link with this label, or append it."""
    replacement = DocumentLink(label, url, direct_pdf, size_bytes)
    updated: list[DocumentLink] = []
    replaced = False
    for link in links:
        if link.label == label and not replaced:
            updated.append(replacement)
            replaced = True
        else:
            updated.append(link)
    if not replaced:
        updated.append(replacement)
    return updated


def parse_claims(raw: Any) -> list[ParsedClaim]:
    """Turn Lens/EPO claim payloads, prose, or a dumped dict string into claims."""
    value = _coerce_claims_value(raw)
    if value is None:
        return []

    groups = _language_groups(value)
    chosen = _prefer_english(groups)
    if chosen is None:
        if isinstance(value, str) and value.strip():
            return _claims_from_prose(value)
        return []

    claims: list[ParsedClaim] = []
    for index, claim_obj in enumerate(chosen, start=1):
        lines = _claim_lines(claim_obj)
        if not lines and isinstance(claim_obj, str):
            lines = [claim_obj.strip()]
        if not lines:
            continue
        claims.append(_claim_from_lines(lines, fallback_number=str(index)))
    if claims:
        return claims
    if isinstance(value, str) and value.strip():
        return _claims_from_prose(value)
    return []


def claims_plain_text(raw: Any) -> str:
    """Readable claim text for the technical brief, never a dict dump."""
    parsed = parse_claims(raw)
    if not parsed:
        if isinstance(raw, str):
            text = raw.strip()
            if text and not text[:1] in "{[":
                return text
        return ""
    blocks: list[str] = []
    for claim in parsed:
        parts = [claim.preamble, *claim.elements]
        body = "\n".join(part for part in parts if part)
        if body.lstrip().startswith(f"{claim.number}."):
            blocks.append(body)
        else:
            blocks.append(f"{claim.number}. {body}")
    return "\n\n".join(blocks)


def render_claims_html(raw: Any) -> str:
    claims = parse_claims(raw)
    if not claims:
        return ""
    cards: list[str] = []
    for claim in claims:
        independent = claim.kind_label == "Independent"
        modifier = "aether-claim--independent" if independent else "aether-claim--dependent"
        elements = ""
        if claim.elements:
            items = "".join(f"<li>{html.escape(line)}</li>" for line in claim.elements)
            elements = f'<ul class="aether-claim-elements">{items}</ul>'
        cards.append(
            f'<article class="aether-claim {modifier}">'
            f'<header class="aether-claim-head">'
            f'<span class="aether-claim-num">{html.escape(claim.number)}</span>'
            f'<span class="aether-claim-kind">{html.escape(claim.kind_label)}</span>'
            f"</header>"
            f'<p class="aether-claim-preamble">{html.escape(claim.preamble)}</p>'
            f"{elements}"
            f"</article>"
        )
    return f'<div class="aether-claims">{"".join(cards)}</div>'


def document_links(
    *,
    jurisdiction: str,
    doc_number: str,
    kind: str = "",
    provider_record_url: str | None = None,
    lens_id: str | None = None,
) -> list[DocumentLink]:
    """
    One link per source: a direct PDF when this record can form one,
    otherwise that source's landing page.
    """
    country = re.sub(r"\s+", "", (jurisdiction or "")).upper()
    number = re.sub(r"\s+", "", str(doc_number or ""))
    kind_code = re.sub(r"\s+", "", (kind or "")).upper()
    publication = f"{country}{number}{kind_code}" if country and number else ""
    links: list[DocumentLink] = []

    def add(label: str, url: str | None, direct_pdf: bool) -> None:
        if not url or not url.startswith("http"):
            return
        if any(existing.url == url for existing in links):
            return
        links.append(DocumentLink(label=label, url=url, direct_pdf=direct_pdf))

    if country == "US" and number:
        add("USPTO", _uspto_pdf_url(number), True)
    if publication:
        add("Google Patents", f"https://patents.google.com/patent/{quote(publication)}/en", False)
        add(
            "Espacenet",
            f"https://worldwide.espacenet.com/patent/search?q={quote(f'pn={publication}')}",
            False,
        )
    if country == "WO" and publication:
        add(
            "Patentscope",
            f"https://patentscope.wipo.int/search/en/result.jsf?query={quote(publication)}",
            False,
        )

    provider = (provider_record_url or "").strip()
    if provider.startswith("http") and not _is_api_url(provider):
        add("Lens.org" if "lens.org" in provider.lower() else "Provider record", provider, False)
    if lens_id:
        add("Lens.org", f"https://www.lens.org/lens/patent/{quote(str(lens_id))}/frontpage", False)
    return links


def render_document_links_html(links: list[DocumentLink]) -> str:
    if not links:
        return ""
    items: list[str] = []
    for link in links:
        badge = "PDF" if link.direct_pdf else "Page"
        badge_class = "aether-doc-badge" if link.direct_pdf else "aether-doc-badge aether-doc-badge--page"
        size_html = ""
        if link.size_bytes is not None:
            size_html = (
                f'<span class="aether-doc-size">{html.escape(format_kilobytes(link.size_bytes))}</span>'
            )
        items.append(
            f'<a class="aether-doc-link" href="{html.escape(link.url, quote=True)}" '
            f'target="_blank" rel="noopener noreferrer">'
            f'<span class="{badge_class}">{badge}</span>'
            f'<span class="aether-doc-label">{html.escape(link.label)}</span>'
            f'<span class="aether-doc-host">{html.escape(link.host)}</span>'
            f"{size_html}"
            f"</a>"
        )
    return f'<div class="aether-doc-links">{"".join(items)}</div>'


def _coerce_claims_value(raw: Any) -> Any:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text[0] in "{[":
            try:
                return ast.literal_eval(text)
            except (ValueError, SyntaxError):
                return text
        return text
    return raw


def _language_groups(value: Any) -> list[tuple[str | None, list[Any]]]:
    if isinstance(value, list) and value and all(isinstance(item, dict) and "claims" in item for item in value):
        groups: list[tuple[str | None, list[Any]]] = []
        for item in value:
            nested = item.get("claims")
            if isinstance(nested, list):
                groups.append((_lang(item), nested))
        return groups
    if isinstance(value, dict) and isinstance(value.get("claims"), list):
        return [(_lang(value), value["claims"])]
    if isinstance(value, list):
        return [(None, value)]
    if isinstance(value, dict) and ("claim_text" in value or "text" in value):
        return [(None, [value])]
    return []


def _prefer_english(groups: list[tuple[str | None, list[Any]]]) -> list[Any] | None:
    if not groups:
        return None
    for lang, claims in groups:
        if lang == "en" and claims:
            return claims
    for _lang_code, claims in groups:
        if claims:
            return claims
    return None


def _lang(item: dict[str, Any]) -> str | None:
    lang = item.get("lang") or item.get("language")
    if isinstance(lang, str) and lang.strip():
        return lang.strip().lower()
    return None


def _claim_lines(claim_obj: Any) -> list[str]:
    if isinstance(claim_obj, str):
        return [claim_obj.strip()] if claim_obj.strip() else []
    if not isinstance(claim_obj, dict):
        return [str(claim_obj).strip()] if claim_obj else []
    payload = claim_obj.get("claim_text")
    if payload is None:
        payload = claim_obj.get("text")
    return _flatten_text(payload)


def _flatten_text(payload: Any) -> list[str]:
    if isinstance(payload, str):
        return [payload.strip()] if payload.strip() else []
    if isinstance(payload, list):
        lines: list[str] = []
        for part in payload:
            lines.extend(_flatten_text(part if not isinstance(part, dict) else part.get("text") or part.get("claim_text")))
        return lines
    if isinstance(payload, dict):
        return _flatten_text(payload.get("text") or payload.get("claim_text"))
    return []


def _claim_from_lines(lines: list[str], *, fallback_number: str) -> ParsedClaim:
    preamble = lines[0]
    match = _CLAIM_NUMBER.match(preamble)
    number = match.group(1) if match else fallback_number
    if match:
        stripped = preamble[match.end() :].strip()
        preamble = stripped or preamble.strip()
    elements = [line.strip() for line in lines[1:] if line.strip()]
    blob = " ".join([preamble, *elements])
    refs = list(dict.fromkeys(_CLAIM_REF.findall(blob)))
    if not refs:
        kind = "Independent"
    elif len(refs) == 1:
        kind = f"Depends on claim {refs[0]}"
    else:
        kind = "Depends on claims " + ", ".join(refs)
    return ParsedClaim(number=number, kind_label=kind, preamble=preamble, elements=elements)


def _claims_from_prose(text: str) -> list[ParsedClaim]:
    chunks = [chunk.strip() for chunk in _PROSE_CLAIM_SPLIT.split(text) if chunk.strip()]
    if len(chunks) <= 1 and not _CLAIM_NUMBER.match(text):
        return [ParsedClaim(number="1", kind_label="Independent", preamble=text.strip(), elements=[])]
    claims: list[ParsedClaim] = []
    for index, chunk in enumerate(chunks, start=1):
        claims.append(_claim_from_lines([chunk], fallback_number=str(index)))
    return claims


def _uspto_pdf_url(doc_number: str) -> str | None:
    raw = re.sub(r"\s+", "", doc_number).upper()
    raw = re.sub(r"^US", "", raw)
    raw = _KIND_SUFFIX.sub("", raw)
    if raw.startswith("PP"):
        digits = re.sub(r"\D", "", raw)
        token = f"PP{digits.zfill(5)}" if digits else ""
    elif raw.startswith("D"):
        digits = re.sub(r"\D", "", raw)
        token = f"D{digits.zfill(6)}" if digits else ""
    elif raw.startswith("RE"):
        digits = re.sub(r"\D", "", raw)
        token = f"RE{digits}" if digits else ""
    else:
        digits = re.sub(r"\D", "", raw)
        if not digits:
            return None
        if len(digits) >= 10 or len(digits) == 8:
            token = digits
        else:
            token = digits.zfill(7)
    if not token:
        return None
    return f"https://image-ppubs.uspto.gov/dirsearch-public/print/downloadPdf/{token}"


def _is_api_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host.endswith(("ops.epo.org", "api.lens.org"))
