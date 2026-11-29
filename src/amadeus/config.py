"""Versioned settings; relative paths are resolved against project root."""

import ipaddress
import json
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

_SOURCE_ROOT = Path(__file__).resolve().parents[2]
ROOT = Path(
    os.environ.get(
        "AMADEUS_ROOT", str(_SOURCE_ROOT if (_SOURCE_ROOT / "pyproject.toml").is_file() else Path.cwd())
    )
).resolve()


def https_origin(value: str) -> str:
    parsed = urlsplit(value.strip())
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or not host or parsed.username is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("Mobile addresses must be HTTPS origins")
    if ":" in host:
        if "%" in host:
            raise ValueError("Use an IPv6 address without a zone identifier")
        address = ipaddress.IPv6Address(host)
        if address.ipv4_mapped:
            raise ValueError("Use the IPv4 address directly instead of an IPv4-mapped IPv6 address")
        netloc = f"[{address.compressed}]"
    else:
        try:
            netloc = str(ipaddress.IPv4Address(host))
        except ValueError:
            labels = host.split(".")
            if (len(host) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                       for part in labels)
                    or re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", labels[-1])):
                raise ValueError("Mobile addresses require a valid IPv4, IPv6 or DNS name") from None
            netloc = host
    port = parsed.port
    if port == 0:
        raise ValueError("Mobile addresses require a valid HTTPS port")
    return f"https://{netloc}" + (f":{port}" if port and port != 443 else "")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _llm_key_override: str | None = PrivateAttr(default=None)
    _llm_key_source: str | None = PrivateAttr(default=None)
    root: Path = ROOT
    runtime_dir: Path = Path("data/runtime")
    corpus_path: Path = Path("data/corpus_llm_v1/segments.jsonl")
    vector_path: Path = Path("data/vector_db_llm_v1")
    vector_collection: str = "steins_gate_corpus_llm_v1"
    index_registry: Path = Path("data/index_registry.json")
    knowledge_db: Path = Path("data/research/knowledge.sqlite3")
    model: str = "doubao-seed-character-260628"
    llm_provider: Literal["ark", "openai"] = "ark"
    base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    api_key_file: Path = Path("api/apikey")
    timeout_seconds: float = Field(default=60, gt=0, le=300)
    web_search_enabled: bool = True
    web_search_max_tool_calls: int = Field(default=3, ge=1, le=10)
    web_search_timeout_seconds: float = Field(default=120, gt=0, le=300)
    max_retries: int = Field(default=2, ge=0, le=3)
    temperature: float = Field(default=0.6, ge=0, le=2)
    max_output_tokens: int = Field(default=1800, ge=100, le=8192)
    research_max_output_tokens: int = Field(default=4096, ge=100, le=8192)
    review_max_output_tokens: int = Field(default=6144, ge=100, le=8192)
    research_max_search_queries: int = Field(default=6, ge=1, le=6)
    history_turns: int = Field(default=12, ge=1, le=50)
    history_chars: int = Field(default=16000, ge=1000, le=64000)
    context_chars: int = Field(default=14000, ge=1000, le=64000)
    context_ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    max_handoff_bytes: int = Field(default=65536, ge=1000, le=262144)
    max_context_handles: int = Field(default=5, ge=1, le=20)
    retention_days: int = Field(default=30, ge=1, le=365)
    candidates: int = Field(default=30, ge=5, le=100)
    rerank_top_k: int = Field(default=6, ge=1, le=20)
    retrieval_threshold: float = Field(default=0.1, ge=0, le=1)
    dense_weight: float = Field(default=0.7, ge=0, le=1)
    style_weight: float = Field(default=0.2, ge=0, le=1)
    reranker_model: str | None = None
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    fastembed_cache_dir: Path = Path("models/fastembed")
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://127.0.0.1:8765", "http://localhost:8765"]
    )
    auth_file: Path = Path("api/clients.json")
    requests_per_minute: int = Field(default=60, ge=1, le=1000)
    max_request_bytes: int = Field(default=262144, ge=1024, le=1048576)
    media_upload_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)
    audio_upload_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=10 * 1024 * 1024)
    external_servers_file: Path = Path("config/mcp_servers.json")
    debug: bool = False
    allowed_hosts: list[str] = Field(default_factory=lambda: ["127.0.0.1", "localhost", "::1"])
    allow_local_unauthenticated: bool = True
    mobile_origin: str = ""
    mobile_origins: list[str] = Field(default_factory=list, max_length=12)
    max_concurrent_requests: int = Field(default=8, ge=1, le=64)
    context_tokens: int = Field(default=16000, ge=1000, le=64000)
    max_prompt_tokens: int = Field(default=32000, ge=4000, le=128000)

    @field_validator("mobile_origin")
    @classmethod
    def validate_mobile_origin(cls, value: str) -> str:
        return https_origin(value) if value else ""

    @field_validator("mobile_origins")
    @classmethod
    def validate_mobile_origins(cls, values: list[str]) -> list[str]:
        return [https_origin(value) for value in values]

    @property
    def mobile_endpoints(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(origin for origin in (*self.mobile_origins, self.mobile_origin) if origin))

    def path(self, value: str | Path) -> Path:
        path = Path(value)
        return path.resolve() if path.is_absolute() else (self.root / path).resolve()

    def key(self) -> str:
        if self._llm_key_override is not None:
            return self._llm_key_override
        value = os.environ.get("ARK_API_KEY", "").strip()
        if not value:
            path = Path(os.environ.get("ARK_API_KEY_FILE", str(self.path(self.api_key_file))))
            if path.is_file():
                value = path.read_text(encoding="utf-8-sig").strip()
        return value


def load_settings(path: str | Path | None = None) -> Settings:
    target = Path(path) if path else ROOT / "config/settings.json"
    values = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
    for name, variable in [("model", "ARK_MODEL"), ("base_url", "ARK_BASE_URL"), ("host", "AMADEUS_HOST")]:
        if variable in os.environ:
            values[name] = os.environ[variable]
    if "AMADEUS_PORT" in os.environ:
        values["port"] = int(os.environ["AMADEUS_PORT"])
    settings = Settings.model_validate(values)
    from .llm_config import apply_saved_llm_settings

    return apply_saved_llm_settings(settings)
