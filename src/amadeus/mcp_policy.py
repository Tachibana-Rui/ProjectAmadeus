"""Local MCP policies. Server configuration is an administrator-owned allowlist."""

import hashlib
import json
import os
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    transport: Literal["stdio", "streamable-http"]
    enabled: bool = False
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    url: str | None = None
    token_file: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    allowed_tenants: list[str] = Field(default_factory=lambda: ["local"])
    allowed_users: list[str] = Field(default_factory=lambda: ["owner"])
    allowed_agents: list[str] = Field(default_factory=lambda: ["local-user"])
    allowed_tasks: list[str] | None = None
    allowed_tools: list[str] = Field(default_factory=list)
    read_only_tools: list[str] = Field(default_factory=list)
    allowed_resources: list[str] = Field(default_factory=list)
    allowed_prompts: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=20, gt=0, le=180)
    max_concurrency: int = Field(default=2, ge=1, le=16)
    max_response_bytes: int = Field(default=262144, ge=1024, le=1048576)

    @model_validator(mode="after")
    def valid_transport(self) -> "ServerConfig":
        if self.transport == "stdio" and not self.command:
            raise ValueError("stdio needs an explicit command")
        if self.transport == "streamable-http":
            parsed = urlsplit(self.url or "")
            if parsed.scheme not in {"https", "http"} or not parsed.hostname:
                raise ValueError("An HTTP(S) URL is required")
            if parsed.username or parsed.password or parsed.fragment:
                raise ValueError("Credentials and fragments must not occur in server URLs")
            if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("Non-loopback MCP endpoints require HTTPS")
        if not set(self.read_only_tools).issubset(self.allowed_tools):
            raise ValueError("Read-only tools must also be allowed tools")
        for name in self.env:
            if re.search(r"key|token|secret|password|credential|authorization", name, re.I):
                raise ValueError("Do not put credentials in stdio environment configuration")
        return self


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def minimal_environment(extra: dict[str, str]) -> dict[str, str]:
    """Explicit process essentials only; no ARK or other provider credentials."""
    names = {
        "APPDATA",
        "LOCALAPPDATA",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "WINDIR",
        "LANG",
        "LC_ALL",
        "HOMEDRIVE",
        "HOMEPATH",
        "USERNAME",
        "USERPROFILE",
        "HOME",
    }
    result = {name: value for name in names if (value := os.environ.get(name)) and not value.startswith("()")}
    result.update(extra)
    return result


def reject_sensitive(value: Any) -> None:
    text = canonical(value).decode("utf-8")
    if re.search(
        r"(?:ark-[a-zA-Z0-9-]{20,}|sk-[a-zA-Z0-9_-]{20,}|Bearer\s+[a-zA-Z0-9._-]{20,}|-----BEGIN .*PRIVATE KEY-----)",
        text,
    ):
        raise ValueError("Potential credentials are not allowed in external MCP data")
