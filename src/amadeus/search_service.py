"""Bounded external DeepSeek Search/Fetch; never use model credentials or history."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import math
import re
import time
from typing import Any
import unicodedata
from urllib.parse import unquote, urlsplit, urlunsplit

import anyio
import httpx

from .config import Settings
from .search_config import (
    SearchSettings, build_search_settings, load_search_settings, public_search_settings,
    save_search_settings,
)

MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class SearchError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class SearchConfigBusy(RuntimeError):
    pass


def _text(value: Any, key: str, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    value = "".join(character for character in value[:limit * 2]
                    if not unicodedata.category(character).startswith("C") or character in "\n\t")
    if key:
        value = value.replace(key, "[REDACTED]")
    return value.strip()[:limit]


def public_result_url(value: Any, key: str = "") -> str | None:
    """Only cite public HTTP(S) resources; Fetch remains on the provider server."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(character.isspace() or unicodedata.category(character).startswith("C") for character in value):
        return None
    if any(character in value for character in '\\<>"'):
        return None
    decoded = value
    for _ in range(4):
        if key and key in decoded:
            return None
        if any(unicodedata.category(character).startswith("C") for character in decoded):
            return None
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    else:
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        hostname = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        try:
            if not ipaddress.ip_address(hostname).is_global:
                return None
        except ValueError:
            if "." not in hostname or hostname.endswith((".localhost", ".local", ".internal", ".lan")):
                return None
            if all(re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", label) for label in hostname.split(".")):
                return None  # Reject ambiguous IPv4 shorthand/octal/hex spellings.
            if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                   for label in hostname.split(".")):
                return None
        port = parts.port
        host = f"[{hostname}]" if ":" in hostname else hostname
        if port and (parts.scheme, port) not in {("https", 443), ("http", 80)}:
            host += f":{port}"
        return urlunsplit((parts.scheme, host, parts.path or "/", parts.query, ""))
    except (ValueError, UnicodeError):
        return None


class ExternalSearchManager:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.config = load_search_settings(settings)
        self.transport = transport
        self._lock = asyncio.Lock()
        self._active = 0
        self._updating = False
        self._closed = False
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def available(self) -> bool:
        return self.config.enabled and bool(self.config.key()) and not self._closed

    def public(self) -> dict[str, Any]:
        return public_search_settings(self.config, closed=self._closed)

    def secrets(self) -> tuple[str, ...]:
        return (self.config.key(),) if self.config.key() else ()

    async def save(self, data: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            if self._active or self._closed:
                raise SearchConfigBusy("独立搜索正在执行，请等待完成后再保存搜索配置。")
            self._updating = True
            try:
                candidate = build_search_settings(self.config, data)
                with anyio.CancelScope(shield=True):
                    await asyncio.to_thread(save_search_settings, self.settings, candidate)
                    self.config = candidate
            finally:
                self._updating = False
            return {**self.public(), "message": "独立搜索配置已保存并立即生效。"}

    async def test(self, data: dict[str, Any]) -> dict[str, Any]:
        candidate = build_search_settings(self.config, data)
        if not candidate.key():
            raise SearchError("search_not_configured")
        candidate = candidate.model_copy(update={"enabled": True, "fetch_pages": 0})
        started = time.monotonic()
        result = await self._run(candidate, "DeepSeek official API documentation")
        return {"ok": True, "latency_ms": round((time.monotonic() - started) * 1000, 2),
                "results_count": len(result["sources"]), "search_calls": result["search_calls"],
                "fetch_calls": 0, "message": "搜索连接成功，当前配置未保存。"}

    async def search(self, query: str) -> dict[str, Any]:
        if not self.available:
            raise SearchError("search_not_configured")
        return await self._run(self.config, query)

    @staticmethod
    async def _post(client: httpx.AsyncClient, config: SearchSettings,
                    path: str, payload: dict[str, Any]) -> dict[str, Any]:
        async with client.stream("POST", config.base_url + path,
            headers={"Authorization": "Bearer " + config.key(), "Content-Type": "application/json"},
            json=payload) as response:
            status = response.status_code
            if status >= 300:
                code = ("search_authentication" if status == 401 else "search_billing_error" if status == 402
                        else "search_forbidden" if status == 403 else "search_endpoint_unavailable" if status == 404
                        else "search_rate_limit" if status == 429 else "search_upstream" if status >= 500
                        else "search_invalid_request")
                raise SearchError(code)
            raw = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16384):
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise SearchError("search_response_too_large")
            try:
                value = json.loads(raw)
            except (ValueError, UnicodeError):
                raise SearchError("search_invalid_response") from None
            if not isinstance(value, dict) or "error" in value:
                raise SearchError("search_invalid_response")
            return value

    async def _run(self, config: SearchSettings, question: str) -> dict[str, Any]:
        if self._closed or self._updating:
            raise SearchError("search_unavailable")
        if not isinstance(question, str) or not question.strip():
            raise SearchError("search_invalid_query")
        clean_query = " ".join(question.split())
        if config.key() and config.key() in clean_query:
            raise SearchError("search_sensitive_input")
        query = clean_query[:128]
        warnings = ["search_query_truncated"] if len(clean_query) > 128 else []
        self._active += 1
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            async with asyncio.timeout(config.timeout_seconds):
                async with httpx.AsyncClient(transport=self.transport, timeout=config.timeout_seconds,
                                             follow_redirects=False) as client:
                    result = await self._post(client, config, "/tools/search", {
                        "query": query, "ori_question": query, "count": config.max_results, "need_content": True,
                    })
                    values = result.get("results")
                    if not isinstance(values, list):
                        raise SearchError("search_invalid_response")
                    sources: list[dict[str, Any]] = []
                    used_urls: set[str] = set()
                    fetched = 0
                    retrieved = datetime.now(timezone.utc).isoformat()
                    for item in values[:100]:
                        if len(sources) >= config.max_results:
                            break
                        if not isinstance(item, dict):
                            continue
                        url = public_result_url(item.get("url"), config.key())
                        if url is None or url in used_urls:
                            warnings.append("search_result_filtered")
                            continue
                        used_urls.add(url)
                        summary = _text(item.get("summary"), config.key(), 2000)
                        snippet = _text(item.get("snippet"), config.key(), 1000)
                        content = _text(item.get("content"), config.key(), 6000)
                        title = _text(item.get("title"), config.key(), 500) or urlsplit(url).hostname or "网页"
                        content_source = "search" if content else "none"
                        if not content and fetched < config.fetch_pages:
                            fetched += 1
                            try:
                                page = await self._post(client, config, "/tools/fetch", {"url": url})
                                content = _text(page.get("content"), config.key(), 6000)
                                if content:
                                    content_source = "fetch"
                                    title = _text(page.get("title"), config.key(), 500) or title
                                else:
                                    warnings.append("search_fetch_empty")
                            except SearchError as exc:
                                # A missing page should not discard other valid search results.
                                if exc.code not in {"search_endpoint_unavailable", "search_forbidden", "search_invalid_response"}:
                                    raise
                                warnings.append("search_fetch_unavailable")
                        score = item.get("rerank_score", 0)
                        score = (float(score) if isinstance(score, (float, int)) and not isinstance(score, bool)
                                 and math.isfinite(score) else 0.0)
                        sources.append({"citation_id": f"W{len(sources) + 1}", "title": title,
                            "url": url, "summary": summary or snippet, "snippet": snippet, "content": content,
                            "provenance": "deepseek_search", "content_source": content_source,
                            "retrieved_at": retrieved, "rerank_score": max(0.0, min(3.0, score)),
                            "date": _text(item.get("date"), config.key(), 100)})
                    if not sources:
                        warnings.append("search_no_results")
                    return {"sources": sources, "query": query, "search_calls": 1,
                            "fetch_calls": fetched, "warnings": list(dict.fromkeys(warnings))}
        except (TimeoutError, httpx.TimeoutException):
            raise SearchError("search_timeout") from None
        except httpx.TransportError:
            raise SearchError("search_network") from None
        finally:
            self._active -= 1
            if task is not None:
                self._tasks.discard(task)

    async def close(self) -> None:
        self._closed = True
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
