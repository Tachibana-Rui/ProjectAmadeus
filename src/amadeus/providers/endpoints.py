"""Canonical API prefixes shared by settings and provider transports."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit


def normalize_base_url(base_url: str, provider: str) -> str:
    """Accept a host, API prefix, or pasted endpoint without duplicating paths."""
    if provider not in {"ark", "openai"}:
        raise ValueError("Unsupported model API provider")
    value = base_url.strip()
    if not value or any(character.isspace() or ord(character) < 32 for character in value) or "\\" in value:
        raise ValueError("API Host must be a valid HTTP(S) URL")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("API Host must be a valid HTTP(S) URL") from None
    if not hostname or (port is not None and not 1 <= port <= 65535):
        raise ValueError("API Host must include a valid hostname and port")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("API Host must not contain credentials, query, or fragment")
    local = hostname.lower() == "localhost"
    try:
        local = local or ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        pass
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ValueError("API Host requires HTTPS except explicit loopback services")
    path = re.sub(r"/{2,}", "/", parsed.path).rstrip("/")
    for endpoint in ("/chat/completions", "/responses", "/models"):
        if path.endswith(endpoint):
            path = path[: -len(endpoint)].rstrip("/")
            break
    if not path and provider == "openai":
        path = "/v1"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
