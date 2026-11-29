"""Scoped, bounded snapshots of administrator-approved deployed services.

Collectors return data, never instructions. Neither callers nor model tool
arguments can supply a URL, credential, SSH command, or collector options.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import Settings
from .contracts import Principal


ErrorKind = Literal["timeout", "auth", "unreachable", "parse", "unconfigured"]
_ERRORS = frozenset({"timeout", "auth", "unreachable", "parse", "unconfigured"})
_SECRET_KEYS = frozenset({
    "password", "passwd", "apikey", "accesstoken", "refreshtoken", "secret",
    "secretkey", "token", "sessiontoken", "sessionid", "authtoken", "clientsecret",
    "cookie", "authorization", "privatekey",
})
_CREDENTIAL = re.compile(
    r"\b(?:sk|ark)-[A-Za-z0-9_-]{16,}|Bearer\s+\S{16,}|-----BEGIN .*PRIVATE KEY-----",
    re.IGNORECASE,
)


class FeedFetchError(RuntimeError):
    """Only a stable category crosses the collector boundary."""

    def __init__(self, kind: str):
        self.kind: ErrorKind = kind if kind in _ERRORS else "unreachable"  # type: ignore[assignment]
        self.code = "feed_" + self.kind
        super().__init__(self.code)


class Collector(Protocol):
    async def fetch(self) -> dict[str, Any]: ...


class FeedOwner(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tenant_id: str = Field(default="local", min_length=1, max_length=128)
    user_id: str = Field(default="owner", min_length=1, max_length=128)
    agent_id: str = Field(default="local-user", min_length=1, max_length=128)
    task_id: str | None = Field(default=None, min_length=1, max_length=128)


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$")
    title: str = Field(default="", max_length=160)
    kind: Literal["http", "ssh_snapshot", "custom"] = "http"
    enabled: bool = True
    url: str | None = Field(default=None, max_length=2048)
    token_file: str | None = Field(default=None, max_length=2048)
    token_header: str = Field(default="Authorization", pattern=r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
    token_prefix: str = Field(default="Bearer ", max_length=40)
    options: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: float = Field(default=30, ge=1, le=86400)
    poll_seconds: float | None = Field(default=300, ge=30, le=86400)
    timeout_seconds: float = Field(default=10, ge=1, le=60)
    max_response_bytes: int = Field(default=262144, ge=1024, le=1048576)
    allowed_tenants: list[str] = Field(default_factory=lambda: ["local"], min_length=1, max_length=64)
    allowed_users: list[str] = Field(default_factory=lambda: ["owner"], min_length=1, max_length=64)
    allowed_agents: list[str] = Field(default_factory=lambda: ["local-user"], min_length=1, max_length=64)
    allowed_tasks: list[str] | None = Field(default=None, max_length=128)
    owner: FeedOwner = Field(default_factory=FeedOwner)

    @model_validator(mode="after")
    def valid_source(self):
        if "\r" in self.token_prefix or "\n" in self.token_prefix:
            raise ValueError("invalid_feed_token_prefix")
        if len(json.dumps(self.options, allow_nan=False).encode()) > 16384:
            raise ValueError("feed_options_too_large")
        if _inline_credentials(self.options):
            raise ValueError("feed_options_require_credential_files")
        if self.kind == "http":
            parsed = urlsplit(self.url or "")
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username or parsed.password or parsed.fragment):
                raise ValueError("invalid_feed_url")
            if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("feed_requires_https")
            if any(re.sub(r"[_-]", "", key).lower() in _SECRET_KEYS for key, _ in parse_qsl(parsed.query)):
                raise ValueError("feed_url_must_not_contain_credentials")
        if self.poll_seconds is not None:
            if (self.owner.tenant_id not in self.allowed_tenants or self.owner.user_id not in self.allowed_users
                    or self.owner.agent_id not in self.allowed_agents
                    or self.allowed_tasks is not None and self.owner.task_id not in self.allowed_tasks):
                raise ValueError("feed_polling_owner_not_authorized")
        return self


class FeedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sources: list[SourceConfig] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique_sources(self):
        if len({source.name for source in self.sources}) != len(self.sources):
            raise ValueError("feed_source_names_must_be_unique")
        return self


class HTTPCollector:
    """A fixed administrator-supplied GET endpoint; redirects/proxies are disabled."""

    def __init__(self, settings: Settings, source: SourceConfig, *, transport=None):
        self.settings, self.source, self.transport = settings, source, transport

    async def fetch(self) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        token = ""
        if self.source.token_file:
            try:
                path = self.settings.path(self.source.token_file)
                if path.stat().st_size > 8192:
                    raise ValueError("invalid_token")
                token = path.read_text(encoding="utf-8-sig").strip()
                if not token or len(token) > 4096 or "\r" in token or "\n" in token:
                    raise ValueError("invalid_token")
                headers[self.source.token_header] = self.source.token_prefix + token
            except (OSError, ValueError):
                raise FeedFetchError("auth") from None
        try:
            async with httpx.AsyncClient(timeout=self.source.timeout_seconds, transport=self.transport,
                                         follow_redirects=False, trust_env=False) as client:
                async with client.stream("GET", self.source.url or "", headers=headers) as response:
                    if response.status_code in {401, 403}:
                        raise FeedFetchError("auth")
                    if response.status_code in {408, 504}:
                        raise FeedFetchError("timeout")
                    if response.status_code >= 300:
                        raise FeedFetchError("unreachable")
                    output = bytearray()
                    async for chunk in response.aiter_bytes():
                        output.extend(chunk)
                        if len(output) > self.source.max_response_bytes:
                            raise FeedFetchError("parse")
            if token and token.encode() in output:
                raise FeedFetchError("parse")
            value = json.loads(output, parse_constant=_invalid_constant)
            if not isinstance(value, dict):
                raise FeedFetchError("parse")
            return value
        except FeedFetchError:
            raise
        except httpx.TimeoutException:
            raise FeedFetchError("timeout") from None
        except httpx.HTTPError:
            raise FeedFetchError("unreachable") from None
        except (ValueError, TypeError, RecursionError):
            raise FeedFetchError("parse") from None


def _invalid_constant(value):
    raise ValueError("nonfinite_json")


def _inline_credentials(value: Any) -> bool:
    if isinstance(value, dict):
        return any(re.sub(r"[_-]", "", key).lower() in _SECRET_KEYS or _inline_credentials(item)
                   for key, item in value.items())
    if isinstance(value, list):
        return any(_inline_credentials(item) for item in value)
    return False


def _encoded(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _timestamp(value: float | None) -> str | None:
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def _safe_payload(value: dict[str, Any], maximum: int, secrets: tuple[str, ...]) -> dict[str, Any]:
    """Bound structure and redact credential-labelled fields before persistence."""
    nodes = 0
    def visit(item, depth=0):
        nonlocal nodes
        nodes += 1
        if depth > 24 or nodes > 20000:
            raise ValueError("payload_too_complex")
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise ValueError("invalid_keys")
            return {key: "[redacted]" if re.sub(r"[_-]", "", key).lower() in _SECRET_KEYS
                    else visit(child, depth + 1) for key, child in item.items()}
        if isinstance(item, list):
            return [visit(child, depth + 1) for child in item]
        if item is None or type(item) in {str, int, float, bool}:
            return item
        raise ValueError("invalid_payload")
    clean = visit(value)
    raw = _encoded(clean)
    if len(raw.encode("utf-8")) > maximum or _CREDENTIAL.search(raw) or any(key and key in raw for key in secrets):
        raise ValueError("invalid_payload")
    return clean


class MessageFeed:
    def __init__(self, settings: Settings, *, collector_factories: dict[str, Callable[[SourceConfig], Collector]] | None = None,
                 transport=None, config_path: str | Path | None = None,
                 clock: Callable[[], float] = time.time, secrets: Callable[[], tuple[str, ...]] | None = None):
        self.settings, self.clock, self.secrets = settings, clock, secrets or (lambda: ())
        self.config_path = Path(config_path) if config_path is not None else settings.path("config/message_feed.json")
        self.configuration_error = False
        try:
            if self.config_path.is_file() and self.config_path.stat().st_size > 262144:
                raise ValueError("feed_configuration_too_large")
            value = json.loads(self.config_path.read_text(encoding="utf-8-sig")) if self.config_path.is_file() else {"sources": []}
            config = FeedConfig.model_validate(value)
        except (OSError, ValueError):
            config, self.configuration_error = FeedConfig(), True
        self.sources = {source.name: source for source in config.sources}
        self._revisions = {name: hashlib.sha256(_encoded(source.model_dump()).encode()).hexdigest()
                           for name, source in self.sources.items()}
        self._collectors: dict[str, Collector] = {}
        for source in self.sources.values():
            if source.kind == "http":
                self._collectors[source.name] = HTTPCollector(settings, source, transport=transport)
            elif collector_factories and source.kind in collector_factories:
                try:
                    self._collectors[source.name] = collector_factories[source.kind](source)
                except Exception:
                    pass
        self._semaphore = asyncio.Semaphore(4)
        self._locks: dict[tuple[str, ...], asyncio.Lock] = {}
        self._pollers: dict[str, asyncio.Task[None]] = {}
        self._operations: set[asyncio.Task[Any]] = set()
        self._started = self._closed = False
        self._cache: dict[tuple[str, ...], dict[str, Any]] = {}
        self._history: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        self._db: sqlite3.Connection | None = None
        self.persistence_available = False
        try:
            path = settings.path(settings.runtime_dir) / "message-feed.sqlite3"
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.execute("PRAGMA secure_delete=ON")
            self._db.executescript("""
              CREATE TABLE IF NOT EXISTS feed_current(
                tenant TEXT,user TEXT,agent TEXT,task TEXT,source TEXT,payload TEXT NOT NULL,
                PRIMARY KEY(tenant,user,agent,task,source));
              CREATE TABLE IF NOT EXISTS feed_history(
                id INTEGER PRIMARY KEY AUTOINCREMENT,tenant TEXT,user TEXT,agent TEXT,task TEXT,source TEXT,payload TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS feed_history_owner ON feed_history(tenant,user,agent,task,source,id);
            """)
            self._db.commit()
            self.persistence_available = True
        except (OSError, sqlite3.Error):
            if self._db is not None:
                self._db.close()
            self._db = None

    def _authorize(self, principal: Principal, name: str, task_id: str | None) -> SourceConfig:
        principal.require("feed:read", task_id)
        source = self.sources.get(name)
        if source is None or not source.enabled:
            raise PermissionError("Feed source is not enabled")
        if (principal.tenant_id not in source.allowed_tenants or principal.user_id not in source.allowed_users
                or principal.agent_id not in source.allowed_agents
                or source.allowed_tasks is not None and task_id not in source.allowed_tasks):
            raise PermissionError("Caller is not authorized for this feed source")
        return source

    @staticmethod
    def _key(principal: Principal, task_id: str | None, source: str) -> tuple[str, ...]:
        return principal.tenant_id, principal.user_id, principal.agent_id, task_id or "", source

    def _current(self, key: tuple[str, ...]) -> dict[str, Any] | None:
        if key in self._cache:
            value = self._cache[key]
            return deepcopy(value) if value.get("revision") == self._revisions[key[-1]] else None
        if self._db is not None:
            try:
                row = self._db.execute("SELECT payload FROM feed_current WHERE tenant=? AND user=? AND agent=? AND task=? AND source=?", key).fetchone()
            except sqlite3.Error:
                self.persistence_available = False
                return None
            if row:
                value = json.loads(row[0])
                if value.get("revision") == self._revisions[key[-1]]:
                    self._cache[key] = value
                    return deepcopy(value)
        return None

    def _save(self, key: tuple[str, ...], entry: dict[str, Any]):
        entry["revision"] = self._revisions[key[-1]]
        self._cache[key] = deepcopy(entry)
        history = self._history.setdefault(key, [])
        history.append(deepcopy(entry))
        del history[:-64]
        if len(self._cache) > 1024:
            oldest = min(self._cache, key=lambda candidate: self._cache[candidate]["checked"])
            del self._cache[oldest]
            self._history.pop(oldest, None)
            self._locks.pop(oldest, None)
        if self._db is not None:
            try:
                with self._db:
                    raw = _encoded(entry)
                    self._db.execute("INSERT INTO feed_current VALUES(?,?,?,?,?,?) ON CONFLICT(tenant,user,agent,task,source) DO UPDATE SET payload=excluded.payload", (*key, raw))
                    self._db.execute("INSERT INTO feed_history(tenant,user,agent,task,source,payload) VALUES(?,?,?,?,?,?)", (*key, raw))
                    self._db.execute("DELETE FROM feed_history WHERE tenant=? AND user=? AND agent=? AND task=? AND source=? AND id NOT IN (SELECT id FROM feed_history WHERE tenant=? AND user=? AND agent=? AND task=? AND source=? ORDER BY id DESC LIMIT 64)", (*key, *key))
                    self._db.execute("DELETE FROM feed_history WHERE id NOT IN (SELECT id FROM feed_history ORDER BY id DESC LIMIT 4096)")
                    self._db.execute("DELETE FROM feed_current WHERE rowid NOT IN (SELECT rowid FROM feed_current ORDER BY json_extract(payload,'$.checked') DESC,rowid DESC LIMIT 1024)")
            except sqlite3.Error:
                self.persistence_available = False

    def _view(self, entry: dict[str, Any] | None, source: SourceConfig, *, cache_hit: bool) -> dict[str, Any]:
        if entry is None:
            return {"source": source.name, "title": source.title or source.name, "status": "error",
                    "payload": None, "fetched_at": None, "checked_at": None, "last_good_at": None,
                    "stale": False, "cache_hit": cache_hit,
                    "error_kind": None if source.name in self._collectors else "unconfigured", "has_snapshot": False,
                    "trust": "untrusted_service_data"}
        value = deepcopy(entry)
        stale = value["status"] == "stale" or value["status"] == "ok" and value["expires"] <= self.clock()
        return {"source": source.name, "title": source.title or source.name,
                "fetched_at": _timestamp(value.get("fetched")), "checked_at": _timestamp(value["checked"]),
                "last_good_at": _timestamp(value.get("fetched")), "status": "stale" if stale else value["status"],
                "payload": value.get("payload"), "error_kind": value.get("error_kind"),
                "stale": stale, "cache_hit": cache_hit, "has_snapshot": True,
                "source_revision": value.get("revision"), "trust": "untrusted_service_data"}

    async def list_sources(self, principal: Principal, task_id: str | None = None) -> list[dict[str, Any]]:
        principal.require("feed:read", task_id)
        result = []
        for source in self.sources.values():
            try:
                self._authorize(principal, source.name, task_id)
            except PermissionError:
                continue
            view = self._view(self._current(self._key(principal, task_id, source.name)), source, cache_hit=True)
            result.append({"source": source.name, "title": source.title or source.name, "kind": source.kind,
                           "available": source.name in self._collectors, "ttl_seconds": source.ttl_seconds,
                           "poll_seconds": source.poll_seconds, "status": view["status"],
                           "fetched_at": view["fetched_at"], "error_kind": view["error_kind"]})
        return result

    async def get(self, principal: Principal, source: str, *, force: bool = False,
                  task_id: str | None = None) -> dict[str, Any]:
        config = self._authorize(principal, source, task_id)
        if self._closed:
            raise RuntimeError("message_feed_closed")
        if type(force) is not bool:
            raise ValueError("invalid_feed_refresh")
        key = self._key(principal, task_id, source)
        entry = self._current(key)
        if not force and entry is not None and entry["expires"] > self.clock():
            return self._view(entry, config, cache_hit=True)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._current(key)
            if not force and entry is not None and entry["expires"] > self.clock():
                return self._view(entry, config, cache_hit=True)
            task = asyncio.current_task()
            if task is not None:
                self._operations.add(task)
            try:
                try:
                    collector = self._collectors.get(source)
                    if collector is None:
                        raise FeedFetchError("unconfigured")
                    async with asyncio.timeout(config.timeout_seconds):
                        async with self._semaphore:
                            raw = await collector.fetch()
                    if not isinstance(raw, dict):
                        raise FeedFetchError("parse")
                    payload = _safe_payload(raw, config.max_response_bytes, self.secrets())
                    now = self.clock()
                    entry = {"status": "ok", "payload": payload, "fetched": now, "checked": now,
                             "expires": now + config.ttl_seconds, "error_kind": None}
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    kind = "timeout" if isinstance(error, (TimeoutError, httpx.TimeoutException)) else (
                        error.kind if isinstance(error, FeedFetchError) else
                        "parse" if isinstance(error, (ValueError, TypeError, RecursionError)) else "unreachable")
                    now = self.clock()
                    entry = {"status": "stale" if entry and entry.get("payload") is not None else "error",
                             "payload": entry.get("payload") if entry else None, "fetched": entry.get("fetched") if entry else None,
                             "checked": now, "expires": now + min(5, config.ttl_seconds), "error_kind": kind}
                self._save(key, entry)
                return self._view(entry, config, cache_hit=False)
            finally:
                if task is not None:
                    self._operations.discard(task)

    async def refresh(self, principal: Principal, source: str, *, task_id: str | None = None):
        return await self.get(principal, source, force=True, task_id=task_id)

    async def peek(self, principal: Principal, source: str, *, task_id: str | None = None):
        config = self._authorize(principal, source, task_id)
        return self._view(self._current(self._key(principal, task_id, source)), config, cache_hit=True)

    async def history(self, principal: Principal, source: str, *, task_id: str | None = None, limit: int = 20):
        config = self._authorize(principal, source, task_id)
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("invalid_feed_history_limit")
        key = self._key(principal, task_id, source)
        if self._db is not None:
            rows = self._db.execute("SELECT payload FROM feed_history WHERE tenant=? AND user=? AND agent=? AND task=? AND source=? ORDER BY id DESC LIMIT ?", (*key, limit)).fetchall()
            values = [json.loads(row[0]) for row in rows]
        else:
            values = list(reversed(self._history.get(key, [])))[0:limit]
        return [self._view(value, config, cache_hit=True) for value in values
                if value.get("revision") == self._revisions[source]]

    async def _poll(self, source: SourceConfig):
        owner = source.owner
        principal = Principal(tenant_id=owner.tenant_id, user_id=owner.user_id, agent_id=owner.agent_id,
                              scopes=frozenset({"feed:read"}),
                              task_ids=frozenset({owner.task_id}) if owner.task_id else None)
        while not self._closed:
            try:
                await self.get(principal, source.name, force=True, task_id=owner.task_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(source.poll_seconds or 300)

    async def start(self):
        if self._started or self._closed:
            return
        self._started = True
        self._pollers = {source.name: asyncio.create_task(self._poll(source)) for source in self.sources.values()
                         if source.enabled and source.poll_seconds is not None}

    async def close(self):
        if self._closed:
            return
        self._closed = True
        current = asyncio.current_task()
        tasks = set(self._pollers.values()) | {task for task in self._operations if task is not current}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pollers.clear()
        if self._db is not None:
            self._db.close()
            self._db = None
