"""Independent, private Search/Fetch credentials and bounded request settings."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from .config import Settings
from .providers.endpoints import normalize_base_url

PRIVATE_SEARCH_CONFIG = Path("api/search.json")
SEARCH_FIELDS = frozenset({"provider", "enabled", "base_url", "api_key", "max_results", "fetch_pages", "timeout_seconds"})


class SearchConfigError(ValueError):
    """Fixed diagnostics: never include the rejected field contents."""


class SearchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["deepseek"] = "deepseek"
    enabled: bool = Field(default=False, strict=True)
    base_url: str = "https://api.deepseek.com/v1"
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""), exclude=True, repr=False)
    max_results: int = Field(default=5, ge=1, le=10, strict=True)
    fetch_pages: int = Field(default=2, ge=0, le=3, strict=True)
    timeout_seconds: float = Field(default=20, ge=1, le=60)

    def key(self) -> str:
        return self.api_key.get_secret_value()


def normalize_search_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise SearchConfigError("搜索 API Host 无效，请填写 HTTPS 地址或本机 HTTP 地址。")
    value = value.strip().rstrip("/")
    for suffix in ("/tools/search", "/tools/fetch"):
        if value.endswith(suffix):
            value = value[:-len(suffix)]
            break
    try:
        return normalize_base_url(value, "openai")
    except ValueError:
        raise SearchConfigError("搜索 API Host 无效，请填写 HTTPS 地址或本机 HTTP 地址，且不要包含密码、查询参数或片段。") from None


def _origin(value: str) -> tuple[str, str | None, int | None]:
    parts = urlsplit(value)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _key(value: Any) -> str:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if not isinstance(value, str):
        raise SearchConfigError("搜索 API Key 必须是文本。")
    value = value.strip()
    if len(value) > 8192 or any(ord(character) < 33 or ord(character) > 126 for character in value):
        raise SearchConfigError("搜索 API Key 无效，请勿包含空格、控制字符或超长内容。")
    return value


def build_search_settings(current: SearchSettings, data: dict[str, Any]) -> SearchSettings:
    if not isinstance(data, dict) or set(data) - SEARCH_FIELDS:
        raise SearchConfigError("搜索配置包含不支持的字段。")
    incoming_url = data.get("base_url", current.base_url)
    if not isinstance(incoming_url, str):
        raise SearchConfigError("搜索 API Host 必须是文本地址。")
    base_url = normalize_search_url(incoming_url)
    incoming_key = data.get("api_key")
    if incoming_key is None or (isinstance(incoming_key, str) and not incoming_key.strip()):
        if _origin(base_url) != _origin(current.base_url):
            raise SearchConfigError("更换搜索 API Host 时，请同时填写该服务的搜索 API Key。")
        key = current.key()
    else:
        key = _key(incoming_key)
        if not key:
            if _origin(base_url) != _origin(current.base_url):
                raise SearchConfigError("更换搜索 API Host 时，请同时填写该服务的搜索 API Key。")
            key = current.key()
    values = {**current.model_dump(), **data, "base_url": base_url, "api_key": SecretStr(key)}
    if isinstance(values.get("timeout_seconds"), bool):
        raise SearchConfigError("搜索超时必须为 1～60 秒。")
    try:
        result = SearchSettings.model_validate(values)
    except (ValidationError, TypeError, ValueError):
        raise SearchConfigError("搜索配置无效：结果数须为 1～10，正文补充数为 0～3，超时为 1～60 秒。") from None
    if result.enabled and not result.key():
        raise SearchConfigError("启用独立搜索前，请填写独立的搜索 API Key。")
    return result


def public_search_settings(value: SearchSettings, *, closed: bool = False) -> dict[str, Any]:
    return {**value.model_dump(), "api_key_configured": bool(value.key()),
            "available": value.enabled and bool(value.key()) and not closed}


def load_search_settings(settings: Settings) -> SearchSettings:
    path = settings.path(PRIVATE_SEARCH_CONFIG)
    if not path.is_file():
        return SearchSettings()
    try:
        if path.stat().st_size > 65536:
            raise ValueError("oversized config")
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or set(raw) != SEARCH_FIELDS:
            raise ValueError("invalid fields")
        # A complete saved file never obtains a key from the LLM configuration.
        value = build_search_settings(SearchSettings(), raw)
        return value
    except (ValueError, OSError, TypeError):
        raise SearchConfigError("独立搜索配置 api/search.json 无法读取或格式无效，请修正该文件。") from None


def save_search_settings(settings: Settings, value: SearchSettings) -> None:
    body = {**value.model_dump(), "api_key": value.key()}
    target = settings.path(PRIVATE_SEARCH_CONFIG)
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, filename = tempfile.mkstemp(prefix=".search-", suffix=".tmp", dir=target.parent)
        temporary = Path(filename)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(body, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    except OSError:
        raise SearchConfigError("搜索配置保存失败，请检查项目 api 目录的写入权限。") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
