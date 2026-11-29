"""Transport authentication. Request bodies never establish an identity."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import secrets
import time
from collections import OrderedDict, deque
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Settings
from .contracts import LOCAL_PRINCIPAL, Principal
from .mobile import COOKIE, DEVICE_PRINCIPAL, FRAME_BYTES, Devices


def loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_clients(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("clients"), list):
        raise ValueError("Invalid authentication configuration")
    for client in value["clients"]:
        if len(client.get("token_sha256", "")) != 64:
            raise ValueError("Client credentials must be SHA256 hashes")
        Principal.model_validate(client["principal"])
    return value["clients"]


class SecurityMiddleware:
    """Bounded, streaming-safe ASGI guard shared by REST and MCP HTTP."""

    def __init__(self, app: ASGIApp, settings: Settings, devices: Devices | None = None):
        self.app = app
        self.settings = settings
        self.clients = load_clients(settings.path(settings.auth_file))
        self.devices = devices
        self.mobile_origins = settings.mobile_endpoints
        self.mobile_authorities = {
            (parsed.hostname, parsed.port or 443): origin
            for origin in self.mobile_origins if (parsed := urlsplit(origin)).hostname
        }
        self.mobile_hosts = {host for host, _ in self.mobile_authorities}
        self.rates: OrderedDict[str, deque[float]] = OrderedDict()
        self.semaphore = asyncio.Semaphore(settings.max_concurrent_requests)

    def authenticate(self, scope: Scope, headers: dict[str, str]) -> Principal:
        authorization = headers.get("authorization", "")
        if authorization:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer" or not token or len(token) > 2048:
                raise PermissionError("Invalid credentials")
            digest = hashlib.sha256(token.encode()).hexdigest()
            for client in self.clients:
                if secrets.compare_digest(digest, client["token_sha256"]):
                    return Principal.model_validate(client["principal"])
            raise PermissionError("Invalid credentials")
        client_host = (scope.get("client") or ("", 0))[0]
        host = urlsplit("//" + headers.get("host", "")).hostname or ""
        if loopback(client_host) and loopback(host) and self.settings.allow_local_unauthenticated:
            return LOCAL_PRINCIPAL
        raise PermissionError("Bearer authentication required")

    def limited(self, key: str, limit: int) -> bool:
        now = time.monotonic()
        entries = self.rates.setdefault(key, deque())
        self.rates.move_to_end(key)
        while entries and entries[0] <= now - 60:
            entries.popleft()
        if len(self.rates) > 4096:
            self.rates.popitem(last=False)
        if len(entries) >= limit:
            return True
        entries.append(now)
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope["headers"]}
        origin = headers.get("origin")
        path, method = scope["path"], scope["method"]
        peer = str((scope.get("client") or ("", 0))[0])
        limit = self.settings.requests_per_minute

        async def reject(status: int, message: str) -> None:
            await JSONResponse({"error": message}, status_code=status)(scope, receive, send)

        if origin and origin not in self.settings.allowed_origins and origin not in self.mobile_origins:
            await reject(403, "Origin is not allowed")
            return
        try:
            authority = urlsplit("//" + headers.get("host", ""))
            host, port = authority.hostname, authority.port
            if host and ":" in host:
                host = ipaddress.IPv6Address(host).compressed
        except ValueError:
            host, port = None, None
        if host not in self.settings.allowed_hosts and host not in self.mobile_hosts:
            await reject(400, "Host is not allowed")
            return
        mobile_origin = self.mobile_authorities.get((host, port or 443)) if scope.get("scheme") == "https" else None
        mobile_https = self.devices is not None and mobile_origin is not None
        pairing = path == "/mobile" or path in {
            "/api/mobile/status", "/api/mobile/claim", "/api/mobile/complete",
        }
        if pairing and not mobile_https:
            await reject(404, "Mobile pairing is unavailable at this origin")
            return
        mobile_write = headers.get("x-amadeus-client") == "mobile" and (
            origin is None or origin == mobile_origin
        )
        if pairing and method == "POST" and (
            not mobile_write or origin != mobile_origin
        ):
            await reject(403, "Mobile pairing requires a same-origin request")
            return
        device_id = None
        if mobile_https and self.devices is not None and not headers.get("authorization") and headers.get("cookie"):
            try:
                credential = SimpleCookie(headers["cookie"]).get(COOKIE)
            except CookieError:
                credential = None
            if credential is not None and len(credential.value) == 43:
                if self.limited(f"mobile-auth:{peer}", max(limit, 600)):
                    await reject(429, "Rate limit reached; retry later")
                    return
                device_id = await asyncio.to_thread(self.devices.authenticate, credential.value)

        try:
            public_static = method in {"GET", "HEAD"} and (path in {
                "/health",
                "/",
                "/app.js",
                "/markdown.js",
                "/message-feed.js",
                "/work-tools.js",
                "/style.css",
                "/live2d.js",
                "/avatar-cubism.js",
                "/avatar-cubism2.js",
                "/live2d-settings.js",
                "/avatar-rig.js",
                "/media-ui.js",
                "/mobile.js",
                "/mobile-pair.js",
            } or path.startswith(("/assets/", "/vendor/")))
            if device_id is not None:
                if not public_static and method not in {"GET", "HEAD"} and not mobile_write:
                    await reject(403, "Mobile requests require the same-origin client header")
                    return
                scope.setdefault("state", {}).update(principal=DEVICE_PRINCIPAL, device_id=device_id)
                key = f"device:{device_id}"
            elif not public_static and not pairing:
                if mobile_https and not headers.get("authorization"):
                    raise PermissionError("Mobile origin requires explicit authentication")
                principal = self.authenticate(scope, headers)
                scope.setdefault("state", {})["principal"] = principal
                key = f"{principal.tenant_id}:{principal.user_id}:{principal.agent_id}"
            else:
                key = f"public:{peer}"
                if pairing:
                    key, limit = (f"claim:{peer}", 5) if path.endswith("/claim") else (f"pair:{peer}", 90)
            if path.startswith("/api/mobile/calls/") and path.endswith("/frame"):
                key, limit = f"frame:{key}", 400
        except (PermissionError, ValueError):
            await reject(401, "Valid credentials or local loopback access required")
            return
        if self.limited(key, limit):
            await reject(429, "Rate limit reached; retry later")
            return
        try:
            content_length = int(headers.get("content-length", "0"))
        except ValueError:
            await reject(400, "Invalid Content-Length")
            return
        body_limit = self.settings.max_request_bytes
        if scope["method"] == "POST" and path == "/api/media":
            body_limit = self.settings.media_upload_max_bytes
        elif scope["method"] == "POST" and path == "/api/speech/transcribe":
            body_limit = self.settings.audio_upload_max_bytes
        elif method == "PUT" and path.startswith("/api/mobile/calls/") and path.endswith("/frame"):
            body_limit = FRAME_BYTES
        if content_length < 0 or content_length > body_limit:
            await reject(413, "Request body too large")
            return
        # Preflight unknown/chunked bodies before downstream can cause side effects.
        chunks: list[bytes] = []
        total = 0
        if scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
            try:
                async with asyncio.timeout(15):
                    while True:
                        event = await receive()
                        if event["type"] == "http.disconnect":
                            return
                        body = event.get("body", b"")
                        total += len(body)
                        if total > body_limit:
                            await reject(413, "Request body too large")
                            return
                        chunks.append(body)
                        if not event.get("more_body", False):
                            break
            except TimeoutError:
                await reject(408, "Request body timed out")
                return
        consumed = not chunks

        async def bounded_receive() -> Message:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        async def safe_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend(
                    [
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"cache-control", b"no-store"),
                        (
                            b"content-security-policy",
                            b"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
                        ),
                        (b"permissions-policy", b"microphone=(self), camera=(self), geolocation=()"
                         if device_id else b"microphone=(self), camera=(), geolocation=()"),
                    ]
                )
            await send(message)

        try:
            await asyncio.wait_for(self.semaphore.acquire(), timeout=0.1)
        except TimeoutError:
            await reject(503, "Concurrent request limit reached")
            return
        try:
            await self.app(scope, bounded_receive, safe_send)
        finally:
            self.semaphore.release()
