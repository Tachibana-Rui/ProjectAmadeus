"""Private, atomic LLM configuration; public projections never include API keys."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any
from urllib.parse import urlsplit

from pydantic import SecretStr

from .config import Settings
from .providers.endpoints import normalize_base_url

CONFIG_FIELDS = frozenset({"provider", "base_url", "model", "api_key", "web_search_enabled"})
PRIVATE_CONFIG = Path("api/llm.json")


class LLMConfigError(ValueError):
    """Only application-authored diagnostics, without untrusted values."""


def _candidate(current: Settings, data: dict[str, Any]) -> Settings:
    if not isinstance(data, dict) or set(data) - CONFIG_FIELDS:
        raise LLMConfigError("模型配置包含不支持的字段。")
    provider = data.get("provider", current.llm_provider)
    if not isinstance(provider, str) or provider not in {"ark", "openai"}:
        raise LLMConfigError("请选择方舟或 OpenAI 兼容接口。")
    base_url = data.get("base_url", current.base_url)
    if not isinstance(base_url, str) or len(base_url) > 2048:
        raise LLMConfigError("API Host 必须是有效地址。")
    try:
        normalized = normalize_base_url(base_url, provider)
    except ValueError:
        raise LLMConfigError("API Host 无效：请填写 HTTPS 地址，或本机 HTTP 地址；不要包含账号、密码或查询参数。") from None
    model = data.get("model", current.model)
    if not isinstance(model, str) or not 1 <= len(model.strip()) <= 200 or any(ord(char) < 32 or ord(char) == 127 for char in model):
        raise LLMConfigError("模型名称必须为 1～200 个字符，且不能包含控制字符。")
    web_search = data.get("web_search_enabled", current.web_search_enabled)
    if not isinstance(web_search, bool):
        raise LLMConfigError("联网搜索配置必须是布尔值。")
    candidate = Settings.model_validate({
        **current.model_dump(), "llm_provider": provider, "base_url": normalized,
        "model": model.strip(), "web_search_enabled": web_search if provider == "ark" else False,
    })
    return candidate


def _key_value(value: object, *, allow_empty: bool = False) -> str:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if not isinstance(value, str):
        raise LLMConfigError("API Key 必须是文本。")
    value = value.strip()
    if not value and allow_empty:
        return value
    if not 1 <= len(value) <= 8192 or any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise LLMConfigError("API Key 必须为有效的可见字符，且不能包含空格或控制字符。")
    return value


def _origin(base_url: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(base_url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def build_llm_settings(current: Settings, data: dict[str, Any]) -> Settings:
    """Validate an unsaved candidate; blank keys keep the same endpoint's key."""
    candidate = _candidate(current, data)
    incoming = data.get("api_key")
    if isinstance(incoming, SecretStr):
        incoming = incoming.get_secret_value()
    if incoming is None or (isinstance(incoming, str) and not incoming.strip()):
        try:
            original = normalize_base_url(current.base_url, current.llm_provider)
        except ValueError:
            original = current.base_url
        if _origin(original) != _origin(candidate.base_url):
            raise LLMConfigError("更换 API Host 时，请同时填写该服务的 API Key。")
        value = _key_value(current.key(), allow_empty=True)
    else:
        value = _key_value(incoming)
    candidate._llm_key_override = value
    candidate._llm_key_source = "custom"
    return candidate


def public_llm_settings(settings: Settings) -> dict[str, Any]:
    configured = bool(settings.key())
    source = settings._llm_key_source
    if source is None:
        source = "environment" if os.environ.get("ARK_API_KEY", "").strip() else "file" if configured else "none"
    return {
        "provider": settings.llm_provider, "base_url": settings.base_url, "model": settings.model,
        "api_key_configured": configured, "key_source": source,
        "web_search_supported": settings.llm_provider == "ark",
        "web_search_enabled": settings.web_search_enabled and settings.llm_provider == "ark",
    }


def save_llm_settings(current: Settings, candidate: Settings) -> None:
    """Atomic private-file replacement; current settings and old Ark key stay intact."""
    data = {
        "provider": candidate.llm_provider, "base_url": candidate.base_url,
        "model": candidate.model, "api_key": candidate.key(),
        "web_search_enabled": candidate.web_search_enabled,
    }
    # Validate again before any filesystem writes. No input key enters validation errors.
    verified = build_llm_settings(current, data)
    data["base_url"] = verified.base_url
    data["model"] = verified.model
    data["api_key"] = verified.key()
    data["web_search_enabled"] = verified.web_search_enabled
    target = current.path(PRIVATE_CONFIG)
    temporary: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, filename = tempfile.mkstemp(prefix=".llm-", suffix=".tmp", dir=target.parent)
        temporary = Path(filename)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except OSError:
        raise LLMConfigError("无法保存模型配置，请检查项目 api 目录的写入权限后重试。") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def apply_saved_llm_settings(current: Settings) -> Settings:
    """Private UI settings override LLM env values without mutating the environment."""
    target = current.path(PRIVATE_CONFIG)
    if not target.is_file():
        return current
    try:
        if target.stat().st_size > 65536:
            raise ValueError("oversized private config")
        data = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or set(data) != CONFIG_FIELDS:
            raise ValueError("invalid private config fields")
        candidate = _candidate(current, data)
        candidate._llm_key_override = _key_value(data["api_key"], allow_empty=True)
        candidate._llm_key_source = "custom"
        return candidate
    except (ValueError, OSError):
        raise LLMConfigError("本地模型配置 api/llm.json 无法读取或格式无效，请修正该文件后重新启动。") from None
