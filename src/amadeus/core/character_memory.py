"""Bounded, application-internal long-term memories belonging to the character.

This separate local SQLite file is deliberately outside Store.entities. Its
contents have no API, MCP, search-index, logging or trace integration; the API
only exposes metadata and controls. It is plaintext local
storage, not encryption or protection from an administrator who can read the
service's files. Callers must only supply short final facts and experiences,
never provider reasoning tokens, hidden chain-of-thought or credentials.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from amadeus.contracts import Principal

from .safety import INJECTION_PATTERN, canonical, contains_secret

_REASONING = re.compile(
    r"<\s*/?\s*(?:think|analysis|reasoning)\b|\b(?:chain[- ]of[- ]thought|hidden reasoning)\b"
    r"|隐藏(?:思考|推理)|内部(?:思考|推理)|思维链|私密推理|逐步推理过程",
    re.IGNORECASE,
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?:密码|口令|访问令牌|会话密钥|登录凭据|API\s*密钥)\s*(?:[=：:]|就是|是|为)\s*\S+"
    r"|\b(?:password|api[_ -]?key|access[_ -]?token|secret|cookie|authorization|session[_ -]?(?:id|token))"
    r"\s*(?:[=：:]|\bis\b|是|为)\s*\S+",
    re.IGNORECASE,
)


class CharacterMemoryError(ValueError):
    """Static diagnostic categories; exception text never includes memory content."""


class CharacterMemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False)

    key: str = Field(min_length=1, max_length=80, pattern=r"^[\w.:-]+$")
    kind: Literal["fact", "experience", "preference"]
    text: str = Field(min_length=1, max_length=300)
    source: Literal["conversation", "user_requested", "character_reflection"]
    source_session_id: str | None = Field(default=None, max_length=128, pattern=r"^[\w.:-]+$")
    ttl_days: int | None = Field(default=None, ge=1, le=365)

    @field_validator("text")
    @classmethod
    def concise_final_content(cls, value: str) -> str:
        if any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise ValueError("control_characters")
        if _REASONING.search(value) or INJECTION_PATTERN.search(value):
            raise ValueError("instruction_or_hidden_reasoning")
        return value


class CharacterMemoryStore:
    """Every operation is scoped to the exact tenant/user/agent triple.

    No admin/owner wildcard bypasses this boundary. This class is an internal
    dependency, not a capability exposed to callers by memory:read/write scopes.
    Integrators decide which completed dialogue events may create memories and
    which private, non-search prompt may recall them.
    """

    def __init__(self, path: Path, *, secrets: Callable[[], Iterable[str]] | None = None,
                 max_entries: int = 64, max_total_entries: int = 4096,
                 clock: Callable[[], float] = time.time):
        if not 1 <= max_entries <= 256 or not max_entries <= max_total_entries <= 65536:
            raise ValueError("invalid_character_memory_capacity")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.secrets = secrets or (lambda: ())
        self.max_entries, self.max_total_entries = max_entries, max_total_entries
        self.clock = clock
        self.lock = threading.RLock()
        self.closed = False
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS character_memories (
          tenant TEXT NOT NULL, user TEXT NOT NULL, agent TEXT NOT NULL,
          key TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, source TEXT NOT NULL,
          source_session_id TEXT, created REAL NOT NULL, updated REAL NOT NULL, expires REAL,
          PRIMARY KEY (tenant,user,agent,key)
        );
        CREATE INDEX IF NOT EXISTS character_memory_expiry ON character_memories(expires);
        CREATE TABLE IF NOT EXISTS character_memory_settings (
          tenant TEXT NOT NULL, user TEXT NOT NULL, agent TEXT NOT NULL, enabled INTEGER NOT NULL,
          revision INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (tenant,user,agent)
        );
        """)
        if "revision" not in {row["name"] for row in self.db.execute("PRAGMA table_info(character_memory_settings)")}:
            self.db.execute("ALTER TABLE character_memory_settings ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        self.db.commit()

    @staticmethod
    def _identity(principal: Principal) -> tuple[str, str, str]:
        result = principal.tenant_id, principal.user_id, principal.agent_id
        if any(not item.strip() or len(item) > 200 for item in result):
            raise CharacterMemoryError("invalid_character_memory_identity")
        return result

    def _open(self):
        if self.closed:
            raise RuntimeError("character_memory_store_closed")

    @staticmethod
    def _timestamp(value: float | None) -> str | None:
        return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None

    def _view(self, row: sqlite3.Row) -> dict[str, Any]:
        return {"key": row["key"], "kind": row["kind"], "text": row["text"], "source": row["source"],
                "updated_at": self._timestamp(row["updated"]), "expires_at": self._timestamp(row["expires"])}

    def remember(self, principal: Principal, payload: dict[str, Any], *, revision: int | None = None) -> dict[str, Any]:
        identity = self._identity(principal)
        try:
            memory = CharacterMemoryInput.model_validate(payload)
        except ValidationError:
            raise CharacterMemoryError("invalid_character_memory") from None
        encoded = canonical(memory.model_dump())
        if (contains_secret(encoded) or any(secret and contains_secret(encoded, secret) for secret in self.secrets())
                or _CREDENTIAL_ASSIGNMENT.search(memory.text)):
            raise CharacterMemoryError("character_memory_contains_credentials")
        now = self.clock()
        expires = now + memory.ttl_days * 86400 if memory.ttl_days is not None else None
        with self.lock, self.db:
            self._open()
            # Fence clear/toggle operations from other SQLite connections too.
            # A deferred transaction would leave the revision SELECT outside
            # the write transaction and allow an old reply to undo a clear.
            self.db.execute("BEGIN IMMEDIATE")
            status = self.status(principal)
            if not status["enabled"]:
                raise CharacterMemoryError("character_memory_disabled")
            if revision is not None and revision != status["revision"]:
                raise CharacterMemoryError("character_memory_update_expired")
            self.db.execute("DELETE FROM character_memories WHERE expires IS NOT NULL AND expires<=?", (now,))
            existing = self.db.execute(
                "SELECT 1 FROM character_memories WHERE tenant=? AND user=? AND agent=? AND key=?",
                (*identity, memory.key),
            ).fetchone()
            if not existing:
                own_count = self.db.execute(
                    "SELECT COUNT(*) FROM character_memories WHERE tenant=? AND user=? AND agent=?", identity,
                ).fetchone()[0]
                if own_count >= self.max_entries:
                    self.db.execute(
                        "DELETE FROM character_memories WHERE tenant=? AND user=? AND agent=? AND key IN "
                        "(SELECT key FROM character_memories WHERE tenant=? AND user=? AND agent=? "
                        "ORDER BY updated,created,key LIMIT ?)",
                        (*identity, *identity, own_count - self.max_entries + 1),
                    )
                elif self.db.execute("SELECT COUNT(*) FROM character_memories").fetchone()[0] >= self.max_total_entries:
                    raise CharacterMemoryError("character_memory_capacity_reached")
            self.db.execute(
                "INSERT INTO character_memories VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(tenant,user,agent,key) DO UPDATE SET kind=excluded.kind,text=excluded.text,"
                "source=excluded.source,source_session_id=excluded.source_session_id,updated=excluded.updated,expires=excluded.expires",
                (*identity, memory.key, memory.kind, memory.text, memory.source,
                 memory.source_session_id, now, now, expires),
            )
            row = self.db.execute(
                "SELECT * FROM character_memories WHERE tenant=? AND user=? AND agent=? AND key=?",
                (*identity, memory.key),
            ).fetchone()
            return self._view(row)

    def recall(self, principal: Principal, *, limit: int = 12, char_budget: int = 2400) -> list[dict[str, Any]]:
        identity = self._identity(principal)
        if type(limit) is not int or not 1 <= limit <= 64 or type(char_budget) is not int or not 1 <= char_budget <= 20000:
            raise CharacterMemoryError("invalid_character_memory_budget")
        with self.lock:
            self._open()
            if not self.status(principal)["enabled"]:
                return []
            rows = self.db.execute(
                "SELECT * FROM character_memories WHERE tenant=? AND user=? AND agent=? "
                "AND (expires IS NULL OR expires>?) ORDER BY updated DESC,created DESC,key LIMIT ?",
                (*identity, self.clock(), limit),
            ).fetchall()
        result = []
        for row in rows:
            view = self._view(row)
            size = len(canonical(view))
            if size <= char_budget:
                result.append(view)
                char_budget -= size
        return result

    def forget(self, principal: Principal, key: str) -> bool:
        identity = self._identity(principal)
        if not isinstance(key, str) or not key or len(key) > 80:
            raise CharacterMemoryError("invalid_character_memory_key")
        with self.lock, self.db:
            self._open()
            return self.db.execute(
                "DELETE FROM character_memories WHERE tenant=? AND user=? AND agent=? AND key=?", (*identity, key),
            ).rowcount > 0

    def purge_expired(self) -> int:
        with self.lock, self.db:
            self._open()
            return self.db.execute(
                "DELETE FROM character_memories WHERE expires IS NOT NULL AND expires<=?", (self.clock(),),
            ).rowcount

    def status(self, principal: Principal) -> dict[str, Any]:
        identity = self._identity(principal)
        with self.lock:
            self._open()
            setting = self.db.execute(
                "SELECT enabled,revision FROM character_memory_settings WHERE tenant=? AND user=? AND agent=?", identity,
            ).fetchone()
            count = self.db.execute(
                "SELECT COUNT(*) FROM character_memories WHERE tenant=? AND user=? AND agent=? "
                "AND (expires IS NULL OR expires>?)", (*identity, self.clock()),
            ).fetchone()[0]
        return {"available": True, "enabled": setting is None or bool(setting["enabled"]),
                "entry_count": count, "capacity": self.max_entries, "storage": "local_sqlite",
                "encrypted": False, "scope": "tenant_user_agent", "body_exposed": False,
                "revision": setting["revision"] if setting else 0}

    def set_enabled(self, principal: Principal, enabled: bool) -> dict[str, Any]:
        identity = self._identity(principal)
        if type(enabled) is not bool:
            raise CharacterMemoryError("invalid_character_memory_setting")
        with self.lock, self.db:
            self._open()
            self.db.execute(
                "INSERT INTO character_memory_settings(tenant,user,agent,enabled,revision) VALUES(?,?,?,?,1) "
                "ON CONFLICT(tenant,user,agent) DO UPDATE SET enabled=excluded.enabled,revision=revision+1",
                (*identity, int(enabled)),
            )
        return self.status(principal)

    def clear(self, principal: Principal) -> dict[str, Any]:
        identity = self._identity(principal)
        with self.lock, self.db:
            self._open()
            self.db.execute("DELETE FROM character_memories WHERE tenant=? AND user=? AND agent=?", identity)
            self.db.execute(
                "INSERT INTO character_memory_settings(tenant,user,agent,enabled,revision) VALUES(?,?,?,1,1) "
                "ON CONFLICT(tenant,user,agent) DO UPDATE SET revision=revision+1", identity,
            )
        return self.status(principal)

    def close(self) -> None:
        with self.lock:
            if not self.closed:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.db.close()
                self.closed = True
