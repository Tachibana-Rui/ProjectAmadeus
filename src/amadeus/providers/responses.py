"""Ark Responses SSE normalization; only tool annotations establish web sources.

Protocol reference: volcengine/volcengine-python-sdk, types/responses. Reasoning
events are deliberately ignored. Unknown citation syntax is never guessed.
"""

from __future__ import annotations

from amadeus.providers.errors import known_error

import re
from typing import Any, TypeGuard
from urllib.parse import urlsplit


def _integer(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100_000_000


def _safe_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 33 for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        _ = parsed.port
    except ValueError:
        return None
    return value


def normalize_web_citations(text: str, sources: list[dict[str, Any]]) -> str:
    """Replace only markers with explicit provider offsets, not presumed numbering.

    Ark currently does not guarantee offsets. In that case return the original
    text; the UI still has verified URLs, and the output guard handles unknown IDs.
    """
    replacements: dict[tuple[int, int], str] = {}
    for source in sources:
        citation = source.get("citation_id", "")
        if not isinstance(citation, str) or not re.fullmatch(r"W[1-9]\d*", citation):
            continue
        for span in source.get("spans", []):
            start, end = span.get("start_index"), span.get("end_index")
            if not _integer(start) or not _integer(end) or not 0 <= start < end <= len(text):
                continue
            marker = text[start:end]
            if re.fullmatch(r"\[[^\]\n]{1,100}\]|【[^】\n]{1,100}】|cite[^]{1,500}", marker):
                replacements[(start, end)] = f"[{citation}]"
    last_start = len(text)
    for (start, end), replacement in sorted(replacements.items(), reverse=True):
        if end <= last_start:
            text = text[:start] + replacement + text[end:]
            last_start = start
    return text


class ResponsesState:
    def __init__(self) -> None:
        self.started = False
        self.completed = False
        self.failure: str | None = None
        self.sources: list[dict[str, Any]] = []
        self.web_search_calls = 0
        self._calls: set[str] = set()
        self._call_status: dict[str, str] = {}
        self._text: dict[tuple[int, int], str] = {}
        self._spans: list[tuple[str, tuple[int, int], int, int]] = []

    def _call(self, call_id: Any, status: str, events: list[dict[str, Any]]) -> None:
        if not isinstance(call_id, str) or not re.fullmatch(r"[\w-]{1,200}", call_id):
            return
        if call_id not in self._calls:
            if len(self._calls) >= 100:
                raise ValueError("Too many tool calls")
            self._calls.add(call_id)
        self.web_search_calls = max(self.web_search_calls, len(self._calls))
        if self._call_status.get(call_id) == status:
            return
        self._call_status[call_id] = status
        events.append({"type": "web_search", "status": status, "call_id": call_id})

    def _annotations(self, annotations: Any, events: list[dict[str, Any]], key: tuple[int, int]) -> None:
        if not isinstance(annotations, list):
            return
        changed = False
        for annotation in annotations[:100]:
            if not isinstance(annotation, dict) or annotation.get("type") != "url_citation":
                continue
            url = _safe_url(annotation.get("url"))
            if not url:
                continue
            source = next((s for s in self.sources if s["url"] == url), None)
            if source is None:
                if len(self.sources) >= 50:
                    continue
                title = annotation.get("title")
                source = {
                    "citation_id": f"W{len(self.sources) + 1}",
                    "title": title[:500] if isinstance(title, str) and title else urlsplit(url).hostname,
                    "url": url,
                    "provenance": "ark_url_citation",
                }
                for field, limit in [("summary", 2000), ("site_name", 200), ("publish_time", 100)]:
                    value = annotation.get(field)
                    if isinstance(value, str):
                        source[field] = value[:limit]
                self.sources.append(source)
                changed = True
            start, end = annotation.get("start_index"), annotation.get("end_index")
            if _integer(start) and _integer(end) and start < end:
                span = (url, key, start, end)
                if span not in self._spans and len(self._spans) < 500:
                    self._spans.append(span)
        if changed:
            events.append({"type": "web_sources", "sources": [dict(s) for s in self.sources]})

    def _finalize_spans(self, events: list[dict[str, Any]]) -> None:
        # Annotation offsets are per content block, not offsets into the joined
        # assistant answer. Translate only after all blocks are available.
        offsets: dict[tuple[int, int], int] = {}
        length = 0
        for key, text in self._text.items():
            offsets[key] = length
            length += len(text)
        changed = False
        for url, key, start, end in self._spans:
            if key not in offsets or end > len(self._text[key]):
                continue
            source = next(s for s in self.sources if s["url"] == url)
            span = {"start_index": offsets[key] + start, "end_index": offsets[key] + end}
            spans = source.setdefault("spans", [])
            if span not in spans:
                spans.append(span)
                changed = True
        if changed:
            events.append({"type": "web_sources", "sources": [dict(s) for s in self.sources]})

    def _text_done(self, text: Any, key: tuple[int, int], events: list[dict[str, Any]]) -> None:
        if not isinstance(text, str):
            return
        previous = self._text.get(key, "")
        if not text.startswith(previous):
            raise ValueError("Inconsistent final response text")
        if len(text) > len(previous):
            events.append({"type": "delta", "text": text[len(previous) :]})
        self._text[key] = text

    def _item(self, item: Any, index: int, events: list[dict[str, Any]]) -> None:
        if not isinstance(item, dict):
            return
        if item.get("type") == "web_search_call":
            status = "completed" if item.get("status") == "completed" else "searching"
            self._call(item.get("id"), status, events)
            if item.get("status") == "incomplete":
                self.failure = "web_search_failed"
        elif item.get("type") == "message" and item.get("role", "assistant") == "assistant":
            content = item.get("content", [])
            if not isinstance(content, list):
                raise ValueError("Invalid message content")
            for content_index, part in enumerate(content):
                if isinstance(part, dict) and part.get("type") == "output_text":
                    self._annotations(part.get("annotations"), events, (index, content_index))
                    self._text_done(part.get("text"), (index, content_index), events)

    def _usage(self, response: dict[str, Any], events: list[dict[str, Any]]) -> None:
        usage = response.get("usage")
        if not isinstance(usage, dict):
            return
        normalized = {}
        for native, local in [
            ("input_tokens", "prompt_tokens"),
            ("output_tokens", "completion_tokens"),
            ("total_tokens", "total_tokens"),
        ]:
            if _integer(usage.get(native)):
                normalized[local] = usage[native]
        tool_usage = usage.get("tool_usage")
        if isinstance(tool_usage, dict) and _integer(tool_usage.get("web_search")):
            self.web_search_calls = max(self.web_search_calls, tool_usage["web_search"])
        normalized["web_search_calls"] = self.web_search_calls
        events.append({"type": "usage", "usage": normalized})

    def accept(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        kind = event.get("type")
        if not isinstance(kind, str):
            raise ValueError("Missing event type")
        self.started = True
        events: list[dict[str, Any]] = []
        if kind.startswith("response.web_search_call."):
            status = "completed" if kind.endswith(".completed") else "searching"
            self._call(event.get("item_id"), status, events)
        elif kind in {"response.output_text.annotation.added", "response.annotation.added"}:
            self._annotations(
                [event.get("annotation")],
                events,
                (event.get("output_index", 0), event.get("content_index", 0)),
            )
        elif kind == "response.output_text.delta":
            text = event.get("delta")
            if not isinstance(text, str):
                raise ValueError("Invalid text delta")
            key = (event.get("output_index", 0), event.get("content_index", 0))
            self._text[key] = self._text.get(key, "") + text
            if text:
                events.append({"type": "delta", "text": text})
        elif kind == "response.output_text.done":
            key = (event.get("output_index", 0), event.get("content_index", 0))
            self._annotations(event.get("annotations"), events, key)
            self._text_done(event.get("text"), key, events)
        elif kind in {"response.output_item.added", "response.output_item.done"}:
            self._item(event.get("item"), event.get("output_index", 0), events)
        elif kind in {"response.completed", "response.failed", "response.incomplete"}:
            response = event.get("response")
            if not isinstance(response, dict):
                raise ValueError("Missing response")
            output = response.get("output", [])
            if not isinstance(output, list):
                raise ValueError("Invalid output")
            for index, item in enumerate(output):
                self._item(item, index, events)
            self._usage(response, events)
            error = response.get("error")
            response_status = response.get("status")
            if kind == "response.failed" or response_status == "failed" or error:
                self.failure = known_error(error.get("code") if isinstance(error, dict) else None,
                                           "web_search_failed")
            elif kind == "response.incomplete" or response_status == "incomplete":
                details = response.get("incomplete_details")
                reason = details.get("reason") if isinstance(details, dict) else None
                self.failure = "content_filtered" if reason == "content_filter" else "output_truncated"
            elif response_status not in {None, "completed"}:
                self.failure = "invalid_response"
            elif not self.failure:
                self._finalize_spans(events)
                self.completed = True
        elif kind == "error":
            self.failure = known_error(event.get("code"), "web_search_failed")
        # Reasoning, tool query strings, unrecognized tools, and internal metadata
        # are never exposed as assistant text or promoted into source evidence.
        return events
