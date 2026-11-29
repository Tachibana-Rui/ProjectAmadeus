"""Hot model connection changes without replacing conversation or retrieval state."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import inspect
import logging
from typing import Any

import anyio

from .config import Settings
from .llm_config import build_llm_settings, public_llm_settings, save_llm_settings
from .providers import ArkProvider, ProviderError

LOGGER = logging.getLogger(__name__)


class ModelSettingsBusy(RuntimeError):
    pass


async def close_provider(provider: Any) -> None:
    close = getattr(provider, "close", None)
    if close:
        result = close()
        if inspect.isawaitable(result):
            await result


class ManagedProvider:
    """Stable reference for chat, research, MCP and Japanese translation."""

    def __init__(self, delegate: Any):
        self.delegate = delegate
        self.active = 0
        self.updating = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)

    def ready(self):
        check = getattr(self.delegate, "ready", None)
        return check() if check else True

    async def stream(self, messages, **kwargs) -> AsyncIterator[dict[str, Any]]:
        if self.updating:
            raise ProviderError("configuration_updating")
        self.active += 1
        delegate = self.delegate
        try:
            async for event in delegate.stream(messages, **kwargs):
                yield event
        finally:
            self.active -= 1

    async def complete(self, messages, **kwargs) -> dict[str, Any]:
        if self.updating:
            raise ProviderError("configuration_updating")
        self.active += 1
        delegate = self.delegate
        try:
            return await delegate.complete(messages, **kwargs)
        finally:
            self.active -= 1

    async def close(self) -> None:
        await close_provider(self.delegate)


class ModelSettingsManager:
    def __init__(self, settings: Settings, runtime: Any,
                 factory: Callable[[Settings], Any] = ArkProvider):
        self.settings, self.runtime, self.factory = settings, runtime, factory
        self.lock = asyncio.Lock()
        self.proxy: ManagedProvider | None = None
        if hasattr(runtime, "provider"):
            self.proxy = ManagedProvider(runtime.provider)
            runtime.provider = self.proxy

    def public(self) -> dict[str, Any]:
        return public_llm_settings(self.settings)

    def busy(self) -> bool:
        if self.proxy is None:
            return True
        return bool(
            self.proxy.active or self.proxy.updating
            or getattr(self.runtime, "_running", {})
            or any(lock.locked() for lock in getattr(self.runtime, "_session_locks", {}).values())
        )

    async def save(self, data: dict[str, Any]) -> dict[str, Any]:
        async with self.lock:
            if self.busy() or self.proxy is None:
                raise ModelSettingsBusy("模型仍在生成回答或准备语音，请等待完成或停止后再保存。")
            self.proxy.updating = True
            self.runtime._model_config_updating = True
            candidate_provider = None
            old_provider = None
            applied = False
            try:
                candidate = build_llm_settings(self.settings, data)
                candidate_provider = self.factory(candidate)
                # A saved file and the active provider commit together from the
                # application's perspective, even if the HTTP client disconnects.
                with anyio.CancelScope(shield=True):
                    await asyncio.to_thread(save_llm_settings, self.settings, candidate)
                    old_provider = self.proxy.delegate
                    for name in ("llm_provider", "base_url", "model", "web_search_enabled"):
                        setattr(self.settings, name, getattr(candidate, name))
                    self.settings._llm_key_override = candidate.key()
                    self.settings._llm_key_source = candidate._llm_key_source
                    self.proxy.delegate = candidate_provider
                    applied = True
            finally:
                self.proxy.updating = False
                self.runtime._model_config_updating = False
                cleanup = old_provider if applied else candidate_provider
                if cleanup is not None:
                    with anyio.CancelScope(shield=True):
                        try:
                            await close_provider(cleanup)
                        except Exception:
                            LOGGER.warning("Previous model connection cleanup did not complete")
            return {**self.public(), "message": "已保存并应用。聊天、科研和语音翻译将使用新连接。"}

    async def test(self, data: dict[str, Any]) -> dict[str, Any]:
        candidate = build_llm_settings(self.settings, data)
        provider = self.factory(candidate)
        try:
            return await provider.test_connection()
        finally:
            with anyio.CancelScope(shield=True):
                await close_provider(provider)
