"""Bounded, cancellable Ark chat transport with redacted error categories."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx

from amadeus.config import Settings
from amadeus.providers.endpoints import normalize_base_url
from amadeus.providers.errors import known_error
from amadeus.providers.responses import ResponsesState, normalize_web_citations


class ProviderError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class ChatProvider(Protocol):
    model: str

    def stream(
        self, messages: list[dict[str, Any]], *, json_mode: bool = False, web_search: bool = False,
        max_output_tokens: int | None = None, tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]: ...

    async def complete(
        self, messages: list[dict[str, Any]], *, json_mode: bool = False, web_search: bool = False,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class ArkProvider:
    """Ark and standard OpenAI-compatible transport with bounded pre-output retries."""

    supports_output_token_limit = True
    supports_function_tools = True

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.model = settings.model
        self.provider_type = getattr(settings, "llm_provider", "ark")
        self.base_url = normalize_base_url(settings.base_url, self.provider_type)
        self.supports_web_search = self.provider_type == "ark"
        self.client = httpx.AsyncClient(
            timeout=settings.timeout_seconds, transport=transport, follow_redirects=False
        )

    async def close(self) -> None:
        await self.client.aclose()

    def ready(self) -> bool:
        return bool(self.settings.key())

    @staticmethod
    def _error_code(error: object, fallback: str) -> str:
        if not isinstance(error, dict):
            return fallback
        code = known_error(error.get("code"), fallback)
        if code != fallback:
            return code
        aliases = {
            "insufficient_quota": "quota_exceeded",
            "quota_exceeded": "quota_exceeded",
            "insufficient_user_quota": "quota_exceeded",
            "insufficient_balance": "billing_error",
            "billing_hard_limit_reached": "billing_error",
            "invalid_api_key": "authentication",
            "model_not_found": "model_unavailable",
            "model_not_available": "model_unavailable",
            "context_length_exceeded": "context_length_exceeded",
        }
        for value in (error.get("code"), error.get("type")):
            if isinstance(value, str) and value in aliases:
                return aliases[value]
        return fallback

    @staticmethod
    async def _http_error(response: httpx.Response) -> ProviderError:
        status = response.status_code
        fallback = (
            "authentication" if status in {401, 403}
            else "billing_error" if status == 402
            else "rate_limit" if status == 429
            else "upstream" if status >= 500
            else "invalid_request"
        )
        # Interpret only allowlisted machine-readable codes. Never propagate an
        # upstream body, echoed credentials, request details, or HTML to the UI.
        raw = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=4096):
            raw.extend(chunk)
            if len(raw) > 16384:
                break
        code = fallback
        if len(raw) <= 16384:
            try:
                body = json.loads(raw)
                error = body.get("error") if isinstance(body, dict) else None
                code = ArkProvider._error_code(error, fallback)
            except (ValueError, UnicodeError):
                pass
        return ProviderError(code, retryable=code == fallback and (status == 429 or status >= 500))

    def _output_token_limit(self, max_output_tokens: int | None) -> int:
        if max_output_tokens is None:
            return self.settings.max_output_tokens
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 8192:
            raise ProviderError("invalid_output_token_limit")
        return max_output_tokens

    @staticmethod
    def _tool_names(tools: list[dict[str, Any]] | None) -> set[str]:
        if tools is None:
            return set()
        if not isinstance(tools, list) or len(tools) > 64:
            raise ProviderError("invalid_tools")
        names: set[str] = set()
        for tool in tools:
            if not isinstance(tool, dict) or tool.get("type") != "function":
                raise ProviderError("invalid_tools")
            function = tool.get("function")
            if not isinstance(function, dict):
                raise ProviderError("invalid_tools")
            name = function.get("name")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name) or name in names:
                raise ProviderError("invalid_tools")
            if not isinstance(function.get("parameters"), dict):
                raise ProviderError("invalid_tools")
            names.add(name)
        return names

    @staticmethod
    def _tool_fragment(calls: dict[int, dict[str, str]], fragments: Any) -> None:
        """Accumulate bounded native deltas without exposing executable arguments."""
        if not isinstance(fragments, list) or len(fragments) > 8:
            raise ProviderError("invalid_tool_call")
        for fragment in fragments:
            if not isinstance(fragment, dict):
                raise ProviderError("invalid_tool_call")
            index = fragment.get("index")
            if type(index) is not int or not 0 <= index < 8:
                raise ProviderError("invalid_tool_call")
            if fragment.get("type") is not None and fragment.get("type") != "function":
                raise ProviderError("invalid_tool_call")
            call = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            identity = fragment.get("id")
            if identity is not None:
                if not isinstance(identity, str):
                    raise ProviderError("invalid_tool_call")
                call["id"] += identity
            function = fragment.get("function")
            if function is not None:
                if not isinstance(function, dict):
                    raise ProviderError("invalid_tool_call")
                for field in ("name", "arguments"):
                    value = function.get(field)
                    if value is not None:
                        if not isinstance(value, str):
                            raise ProviderError("invalid_tool_call")
                        call[field] += value
            try:
                oversized = len(call["arguments"].encode("utf-8")) > 32768
            except UnicodeError:
                raise ProviderError("invalid_tool_call") from None
            if len(call["id"]) > 128 or len(call["name"]) > 128 or oversized:
                raise ProviderError("invalid_tool_call")

    @staticmethod
    def _completed_tools(calls: dict[int, dict[str, str]], names: set[str], finish_reason: Any) -> list[dict[str, str]]:
        if not calls:
            if finish_reason == "tool_calls":
                raise ProviderError("invalid_tool_call")
            return []
        if finish_reason != "tool_calls" or sorted(calls) != list(range(len(calls))):
            raise ProviderError("invalid_tool_call")

        def finite_constant(value: str) -> Any:
            raise ValueError("invalid_json_constant")

        def finite_float(value: str) -> float:
            result = float(value)
            if not math.isfinite(result):
                raise ValueError("invalid_json_number")
            return result

        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            value: dict[str, Any] = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("duplicate_json_key")
                value[key] = item
            return value

        result: list[dict[str, str]] = []
        identifiers: set[str] = set()
        for index in sorted(calls):
            call = calls[index]
            if (call["name"] not in names or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", call["id"])
                    or call["id"] in identifiers):
                raise ProviderError("invalid_tool_call")
            try:
                arguments = json.loads(call["arguments"], parse_constant=finite_constant,
                                       parse_float=finite_float, object_pairs_hook=unique_object)
                if not isinstance(arguments, dict):
                    raise ValueError("arguments_must_be_object")
            except (ValueError, TypeError, RecursionError):
                raise ProviderError("invalid_tool_call") from None
            identifiers.add(call["id"])
            result.append({"type": "tool_call", **call})
        return result

    def _payload(self, messages: list[dict[str, Any]], json_mode: bool,
                 *, max_output_tokens: int | None = None, tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.settings.temperature,
            "max_tokens": self._output_token_limit(max_output_tokens),
            "stream": True,
        }
        if self.provider_type == "ark":
            payload["stream_options"] = {"include_usage": True}
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if tools:
            payload.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
        return payload

    async def stream(
        self, messages: list[dict[str, Any]], *, json_mode: bool = False, web_search: bool = False,
        max_output_tokens: int | None = None, tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        self._output_token_limit(max_output_tokens)
        tool_names = self._tool_names(tools)
        if tool_names and web_search:
            raise ProviderError("tool_web_search_conflict")
        if web_search:
            if not self.supports_web_search:
                raise ProviderError("web_search_unsupported")
            options: dict[str, Any] = {"json_mode": json_mode}
            if max_output_tokens is not None:
                options["max_output_tokens"] = max_output_tokens
            async for event in self._responses_stream(messages, **options):
                yield event
            return
        key = self.settings.key()
        if not key:
            raise ProviderError("not_configured")
        started = time.monotonic()
        for attempt in range(self.settings.max_retries + 1):
            delivered = False
            completed = False
            finish_reason = None
            tool_calls: dict[int, dict[str, str]] = {}
            try:
                async with asyncio.timeout(self.settings.timeout_seconds):
                    async with self.client.stream(
                        "POST",
                        self.base_url + "/chat/completions",
                        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                        json=self._payload(messages, json_mode, max_output_tokens=max_output_tokens, tools=tools),
                    ) as response:
                        status = response.status_code
                        if status >= 300:
                            raise await self._http_error(response)
                        size = 0
                        async for line in response.aiter_lines():
                            size += len(line)
                            if size > 2_000_000 or len(line) > 200_000:
                                raise ProviderError("response_too_large")
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                completed = True
                                break
                            try:
                                chunk = json.loads(data)
                            except (TypeError, ValueError) as exc:
                                raise ProviderError("invalid_response") from exc
                            if not isinstance(chunk, dict):
                                raise ProviderError("invalid_response")
                            if "error" in chunk:
                                raise ProviderError(self._error_code(chunk["error"], "invalid_response"))
                            usage = chunk.get("usage")
                            if isinstance(usage, dict):
                                clean = {
                                    k: v
                                    for k, v in usage.items()
                                    if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
                                    and isinstance(v, int)
                                    and v >= 0
                                }
                                yield {
                                    "type": "usage",
                                    "usage": clean,
                                    "model": self.model,
                                    "attempt": attempt + 1,
                                }
                            choices = chunk.get("choices") or []
                            if not isinstance(choices, list):
                                raise ProviderError("invalid_response")
                            if choices:
                                choice = choices[0]
                                if not isinstance(choice, dict) or not isinstance(choice.get("delta", {}), dict):
                                    raise ProviderError("invalid_response")
                                terminal = choice.get("finish_reason")
                                if terminal is not None and not isinstance(terminal, str):
                                    raise ProviderError("invalid_response")
                                finish_reason = terminal or finish_reason
                                value = choice.get("delta", {}).get("content")
                                if isinstance(value, str) and value:
                                    delivered = True
                                    yield {"type": "delta", "text": value}
                                fragments = choice.get("delta", {}).get("tool_calls")
                                if fragments is not None:
                                    # Once model tool output begins, retrying the
                                    # turn can repeat an action in an upstream
                                    # proxy even before any text is delivered.
                                    delivered = delivered or bool(fragments)
                                    self._tool_fragment(tool_calls, fragments)
                        if not completed and self.provider_type == "openai" and finish_reason in {
                            "stop", "length", "content_filter", "tool_calls",
                        }:
                            completed = True
                        if not completed:
                            raise ProviderError("stream_interrupted")
                        if finish_reason in {"length", "content_filter"}:
                            raise ProviderError(
                                "output_truncated" if finish_reason == "length" else "content_filtered"
                            )
                        completed_calls = self._completed_tools(tool_calls, tool_names, finish_reason)
                # Validate the whole batch before releasing its first call.
                # Malformed later calls must not leave an earlier call runnable.
                for call in completed_calls:
                    yield call
                yield {
                    "type": "provider_done",
                    "model": self.model,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                    "attempts": attempt + 1,
                }
                return
            except asyncio.CancelledError:
                raise
            except (TimeoutError, httpx.TimeoutException) as exc:
                failure = ProviderError("timeout", retryable=True)
                failure.__cause__ = exc
            except httpx.TransportError as exc:
                failure = ProviderError("network", retryable=True)
                failure.__cause__ = exc
            except ProviderError as exc:
                failure = exc
            if delivered or not failure.retryable or attempt == self.settings.max_retries:
                raise failure
            await asyncio.sleep(min(0.5 * 2**attempt, 4.0))

    @staticmethod
    def _responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert only our chat text/image parts to the native Responses schema."""
        result: list[dict[str, Any]] = []
        for message in messages:
            content = message["content"]
            if isinstance(content, list):
                parts = []
                for part in content:
                    if part.get("type") == "text":
                        parts.append({"type": "input_text", "text": part["text"]})
                    elif part.get("type") == "image_url":
                        parts.append({"type": "input_image", "image_url": part["image_url"]["url"]})
                    else:
                        raise ProviderError("unsupported_input_type")
                content = parts
            result.append({"role": message["role"], "content": content})
        return result

    async def _responses_stream(
        self, messages: list[dict[str, Any]], *, json_mode: bool,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if not self.supports_web_search:
            raise ProviderError("web_search_unsupported")
        if not self.settings.web_search_enabled:
            raise ProviderError("web_search_disabled")
        key = self.settings.key()
        if not key:
            raise ProviderError("not_configured")
        payload: dict[str, Any] = {
            "model": self.model,
            "input": self._responses_input(messages),
            "temperature": self.settings.temperature,
            "max_output_tokens": self._output_token_limit(max_output_tokens),
            "stream": True,
            "store": False,
            "tools": [{"type": "web_search", "sources": ["search_engine"]}],
            "max_tool_calls": self.settings.web_search_max_tool_calls,
        }
        if json_mode:
            payload["text"] = {"format": {"type": "json_object"}}
        started = time.monotonic()
        for attempt in range(self.settings.max_retries + 1):
            state = ResponsesState()
            try:
                async with asyncio.timeout(self.settings.web_search_timeout_seconds):
                    async with self.client.stream(
                        "POST",
                        self.base_url + "/responses",
                        headers={
                            "Authorization": "Bearer " + key,
                            "Content-Type": "application/json",
                            "ark-beta-web-search": "true",
                        },
                        json=payload,
                        timeout=self.settings.web_search_timeout_seconds,
                    ) as response:
                        status = response.status_code
                        if status >= 300:
                            raise await self._http_error(response)
                        if "text/event-stream" not in response.headers.get("content-type", ""):
                            raise ProviderError("invalid_response")
                        size = 0
                        async for line in response.aiter_lines():
                            size += len(line)
                            if size > 2_000_000 or len(line) > 200_000:
                                raise ProviderError("response_too_large")
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data)
                                if not isinstance(chunk, dict):
                                    raise ValueError("Expected event object")
                                events = state.accept(chunk)
                            except (TypeError, ValueError, KeyError) as exc:
                                raise ProviderError("invalid_response") from exc
                            for event in events:
                                yield event
                            if state.failure:
                                raise ProviderError(state.failure)
                            if state.completed:
                                break
                        if not state.completed:
                            raise ProviderError("stream_interrupted")
                yield {
                    "type": "provider_done",
                    "model": self.model,
                    "api": "responses",
                    "web_search_calls": state.web_search_calls,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                    "attempts": attempt + 1,
                }
                return
            except asyncio.CancelledError:
                raise
            except (TimeoutError, httpx.TimeoutException) as exc:
                failure = ProviderError("timeout", retryable=True)
                failure.__cause__ = exc
            except httpx.TransportError as exc:
                failure = ProviderError("network", retryable=True)
                failure.__cause__ = exc
            except ProviderError as exc:
                failure = exc
            # Once a response has started, retrying can execute/bill tools twice even
            # if no answer text has reached the user yet.
            if state.started or not failure.retryable or attempt == self.settings.max_retries:
                raise failure
            await asyncio.sleep(min(0.5 * 2**attempt, 4.0))

    async def complete(
        self, messages: list[dict[str, Any]], *, json_mode: bool = False, web_search: bool = False,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        parts: list[str] = []
        usage: dict[str, Any] = {}
        metadata: dict[str, Any] = {}
        sources: list[dict[str, Any]] = []
        options: dict[str, Any] = {"json_mode": json_mode, "web_search": web_search}
        if max_output_tokens is not None:
            options["max_output_tokens"] = max_output_tokens
        async for event in self.stream(messages, **options):
            if event["type"] == "delta":
                parts.append(event["text"])
            elif event["type"] == "usage":
                usage = event["usage"]
            elif event["type"] == "provider_done":
                metadata = event
            elif event["type"] == "web_sources":
                sources = event["sources"]
        answer = "".join(parts)
        if web_search:
            answer = normalize_web_citations(answer, sources)
        return {"text": answer, "usage": usage, "web_sources": sources, **metadata}

    async def test_connection(self) -> dict[str, Any]:
        """One short non-streaming probe; no history, tools, retries, or settings writes."""
        key = self.settings.key()
        if not key:
            raise ProviderError("not_configured")
        started = time.monotonic()
        try:
            async with asyncio.timeout(min(self.settings.timeout_seconds, 30)):
                async with self.client.stream(
                    "POST", self.base_url + "/chat/completions",
                    headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                    json={"model": self.model, "messages": [{"role": "user", "content": "Reply only OK."}],
                          "max_tokens": 16, "stream": False},
                ) as response:
                    if response.status_code >= 300:
                        raise await self._http_error(response)
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        raw.extend(chunk)
                        if len(raw) > 131072:
                            raise ProviderError("response_too_large")
                    try:
                        data = json.loads(raw)
                        choice = data["choices"][0]
                        content = choice["message"]["content"]
                        if not isinstance(content, str) or not content.strip():
                            raise ValueError("Missing answer")
                    except (ValueError, TypeError, KeyError, IndexError) as exc:
                        raise ProviderError("invalid_response") from exc
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ProviderError("timeout") from exc
        except httpx.TransportError as exc:
            raise ProviderError("network") from exc
        return {"ok": True, "model": self.model,
                "latency_ms": round((time.monotonic() - started) * 1000, 2),
                "message": "连接成功，当前模型已返回响应。"}
