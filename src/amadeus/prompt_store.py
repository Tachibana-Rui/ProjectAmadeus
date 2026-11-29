"""User-editable persona prompt overrides stored as local JSON.

Only the character prompt core is editable. Every turn still appends the fixed
safety boundary plus mode/tool/search/memory/host policy blocks composed by the
runtime, so an override cannot silently grant tools or credentials.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from .config import Settings
from .persona import persona_core

LOGGER = logging.getLogger(__name__)
MODES = ("research", "immersive")
MODE_LABELS = {"research": "科研助手", "immersive": "角色沉浸"}
MAX_PROMPT_CHARS = 20000


class PromptStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.path = settings.path(Path("api/prompts.json"))
        self._lock = threading.Lock()
        self._custom: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(value, dict):
            return
        for mode in MODES:
            text = value.get(mode)
            if self._valid(text):
                self._custom[mode] = self._normalize(text)

    @staticmethod
    def _normalize(text: str) -> str:
        return text.replace("\r\n", "\n").replace("\r", "\n")

    @staticmethod
    def _valid(text: Any) -> bool:
        return (
            isinstance(text, str)
            and bool(text.strip())
            and len(text) <= MAX_PROMPT_CHARS
            and not any(ord(char) < 32 and char not in "\n\t" for char in text)
        )

    def core(self, mode: str) -> str:
        return self._custom.get(mode) or persona_core(mode)

    def is_custom(self, mode: str) -> bool:
        return mode in self._custom

    def snapshot(self, *, can_write: bool = False) -> dict[str, Any]:
        with self._lock:
            custom = dict(self._custom)
        modes = {}
        for mode in MODES:
            builtin = persona_core(mode)
            value = custom.get(mode)
            modes[mode] = {
                "label": MODE_LABELS[mode],
                "builtin": builtin,
                "custom": value or "",
                "effective": value or builtin,
                "custom_active": value is not None,
            }
        return {
            "modes": modes,
            "max_chars": MAX_PROMPT_CHARS,
            "can_write": can_write,
            "fixed_note": (
                "每轮还会按实际情况追加：固定安全边界、联网策略、记忆协议、"
                "工具权限、宿主环境与来源资料。这些追加块不在编辑范围内。"
            ),
        }

    def save(self, mode: str, text: str, *, secret: str | None = None) -> dict[str, Any]:
        if mode not in MODES:
            raise ValueError("Unknown prompt mode")
        if not isinstance(text, str) or len(text) > MAX_PROMPT_CHARS:
            raise ValueError(f"Prompt must be a string of at most {MAX_PROMPT_CHARS} characters")
        normalized = self._normalize(text)
        if any(ord(char) < 32 and char not in "\n\t" for char in normalized):
            raise ValueError("Prompt contains control characters")
        if normalized.strip() and secret:
            from .core.safety import contains_secret

            if contains_secret(normalized, secret):
                raise ValueError("Remove credentials from the prompt before saving")
        with self._lock:
            if normalized.strip() and normalized.strip() != persona_core(mode).strip():
                self._custom[mode] = normalized
            else:
                # An empty text or a copy of the current built-in means
                # "use built-in", so future built-in updates still apply.
                self._custom.pop(mode, None)
            self._write_locked()
        return self.snapshot(can_write=True)

    def _write_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self._custom, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.path)
        except OSError as exc:
            LOGGER.warning("prompt_store_write_failed error=%s", type(exc).__name__)
            raise ValueError("Prompt settings could not be saved") from None
