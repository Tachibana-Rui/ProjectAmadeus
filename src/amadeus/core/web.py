"""Bounded provenance records from Ark search annotations, never model prose."""

import hashlib
import ipaddress
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from amadeus.contracts import Evidence
from amadeus.core.safety import contains_secret, redact

MAX_WEB_SOURCES = 20
_CITATION = re.compile(r"W[1-9][0-9]{0,2}\Z")


def _url(value: Any, secret: str) -> tuple[str, str] | None:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(char.isspace() or unicodedata.category(char).startswith("C") for char in value):
        return None
    if any(char in value for char in '\\<>"'):
        return None
    decoded = value
    for _ in range(4):
        if contains_secret(decoded, secret):
            return None
        if any(unicodedata.category(char).startswith("C") for char in decoded):
            return None
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    else:
        # Excessively nested encoding is unnecessary for a public citation and
        # must not bypass credential/control-character checks.
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        hostname = parts.hostname.encode("idna").decode("ascii").lower()
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            if len(hostname) > 253 or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in hostname.rstrip(".").split(".")
            ):
                return None
        port = parts.port  # Access validates malformed/out-of-range port numbers.
        host = f"[{hostname}]" if ":" in hostname else hostname
        if port is not None and (parts.scheme.lower(), port) not in {("https", 443), ("http", 80)}:
            host += f":{port}"
        canonical = urlunsplit((parts.scheme.lower(), host, parts.path or "/", parts.query, ""))
    except (ValueError, UnicodeError):
        return None
    # Preserve the actual annotation URL for exact output verification; use the
    # canonical spelling only for stable IDs and duplicate detection.
    return value, canonical


def _text(value: Any, secret: str, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = "".join(" " if unicodedata.category(char).startswith("C") else char for char in value[: limit * 2])
    return redact(" ".join(text.split()), secret)[:limit]


def web_evidence(sources: list[Any], existing: list[Evidence], secret: str = "") -> list[Evidence]:
    """Return new safe web records; callers must pass native tool annotations.

    Model-written links and references are not proof of a search and must never
    be passed here. Search titles/snippets remain untrusted reference data.
    """
    room = max(0, MAX_WEB_SOURCES - sum(item.source_type == "web" for item in existing))
    if not room:
        return []
    used_ids = {item.citation_id for item in existing}
    used_urls: set[str] = set()
    for item in existing:
        parsed = _url(item.metadata.get("url"), secret)
        if parsed is not None:
            used_urls.add(parsed[1])

    result: list[Evidence] = []
    retrieved_at = datetime.now(timezone.utc).isoformat()
    # The provider is already bounded; cap independently at this trust boundary.
    for source in sources[:200]:
        if not isinstance(source, dict):
            continue
        citation_id = source.get("citation_id")
        if (
            not isinstance(citation_id, str)
            or not _CITATION.fullmatch(citation_id)
            or citation_id in used_ids
        ):
            continue
        parsed = _url(source.get("url"), secret)
        if parsed is None:
            continue
        url, canonical_url = parsed
        if canonical_url in used_urls:
            continue
        title = _text(source.get("title"), secret, 300) or (urlsplit(url).hostname or "联网来源")
        snippet = (
            _text(source.get("summary"), secret, 2000)
            or _text(source.get("snippet"), secret, 2000)
            or _text(source.get("text"), secret, 2000)
        )
        source_id = "web:" + hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:24]
        result.append(
            Evidence(
                citation_id=citation_id,
                chunk_id=source_id,
                parent_id=source_id,
                source_id=source_id,
                title=title,
                text=snippet or title,
                source_type="web",
                metadata={
                    "url": url,
                    "title": title,
                    "origin": "ark_web_search",
                    "retrieved_at": retrieved_at,
                    "trust_level": "untrusted_web",
                    "excerpt_kind": "search_summary" if snippet else "title_only",
                },
            )
        )
        used_ids.add(citation_id)
        used_urls.add(canonical_url)
        if len(result) >= room:
            break
    return result


def external_web_evidence(sources: list[Any], existing: list[Evidence], secret: str = "") -> list[Evidence]:
    """Admit only structured Search/Fetch output, with distinct page/snippet lineage."""
    prepared = []
    originals: dict[str, dict[str, Any]] = {}
    used = {item.citation_id for item in existing}
    next_id = 1
    for source in sources[:MAX_WEB_SOURCES]:
        if not isinstance(source, dict) or source.get("provenance") != "deepseek_search":
            continue
        while f"W{next_id}" in used:
            next_id += 1
        identifier = f"W{next_id}"
        used.add(identifier)
        next_id += 1
        prepared.append({**source, "citation_id": identifier})
        originals[identifier] = source
    records = web_evidence(prepared, existing, secret)
    for record in records:
        original = originals[record.citation_id]
        content = _text(original.get("content"), secret, 6000)
        if content:
            record.text = content
            record.metadata["excerpt_kind"] = "page_content"
            record.metadata["content_truncated"] = len(str(original.get("content", ""))) > 6000
        record.metadata["origin"] = "deepseek_search"
        published = _text(original.get("date"), secret, 100)
        if published:
            record.metadata["published_at"] = published
        record.metadata["content_source"] = (
            original.get("content_source") if original.get("content_source") in {"search", "fetch"} else "search"
        )
        summary = _text(original.get("summary"), secret, 1000)
        if summary and content:
            record.metadata["search_summary"] = summary
    return records
