"""Small transactional store. Content namespaces never share implicit retrieval."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from amadeus.contracts import Principal


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS entities (
          kind TEXT NOT NULL, id TEXT NOT NULL, tenant TEXT NOT NULL, user TEXT NOT NULL,
          agent TEXT NOT NULL, task TEXT, session TEXT, dedup TEXT,
          payload TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
          PRIMARY KEY(kind,id), UNIQUE(kind,tenant,user,agent,dedup)
        );
        CREATE INDEX IF NOT EXISTS entity_owner ON entities(kind,tenant,user,task);

        -- Session-list metadata lives beside the generic entity payload so a
        -- chat turn and an asynchronous title/pin update never overwrite each
        -- other. Existing sessions simply have no row and receive computed
        -- defaults on read; no payload backfill is required.
        CREATE TABLE IF NOT EXISTS session_metadata (
          session_id TEXT NOT NULL,
          tenant TEXT NOT NULL,
          user TEXT NOT NULL,
          agent TEXT NOT NULL,
          title TEXT NOT NULL,
          title_source TEXT NOT NULL DEFAULT 'fallback',
          pinned INTEGER NOT NULL DEFAULT 0,
          archived INTEGER NOT NULL DEFAULT 0,
          category TEXT NOT NULL DEFAULT '科研',
          project TEXT NOT NULL DEFAULT '未归类',
          category_manual INTEGER NOT NULL DEFAULT 0,
          project_manual INTEGER NOT NULL DEFAULT 0,
          title_generated_at TEXT,
          updated TEXT NOT NULL,
          PRIMARY KEY(session_id,tenant,user)
        );
        CREATE INDEX IF NOT EXISTS session_metadata_owner
          ON session_metadata(tenant,user,agent,archived,pinned);

        -- "Remember this conversation" is a durable local note library. It is
        -- deliberately separate from preference memories and from the chat
        -- payload so it can be read, searched and deleted independently.
        CREATE TABLE IF NOT EXISTS session_notes (
          note_id TEXT NOT NULL PRIMARY KEY,
          tenant TEXT NOT NULL,
          user TEXT NOT NULL,
          agent TEXT NOT NULL,
          session_id TEXT NOT NULL,
          title TEXT NOT NULL,
          category TEXT NOT NULL,
          project TEXT NOT NULL,
          note TEXT NOT NULL,
          excerpt TEXT NOT NULL,
          message_count INTEGER NOT NULL,
          created TEXT NOT NULL,
          updated TEXT NOT NULL,
          UNIQUE(tenant,user,agent,session_id)
        );
        CREATE INDEX IF NOT EXISTS session_notes_owner
          ON session_notes(tenant,user,agent,updated);
        """)
        columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(session_metadata)")
        }
        for column in ("category_manual", "project_manual"):
            if column not in columns:
                # Idempotent upgrade for a table created by an earlier
                # uncommitted build.
                self.db.execute(
                    f"ALTER TABLE session_metadata ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                )
        # "user" was the earlier spelling of a manually chosen title.
        self.db.execute(
            "UPDATE session_metadata SET title_source='manual' WHERE title_source='user'"
        )
        self.db.commit()

    def close(self) -> None:
        with self.lock:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.close()

    def put(
        self,
        kind: str,
        record_id: str,
        principal: Principal,
        payload: dict[str, Any],
        *,
        task: str | None = None,
        session: str | None = None,
        dedup: str | None = None,
    ) -> None:
        now = time.time()
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO entities VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    record_id,
                    principal.tenant_id,
                    principal.user_id,
                    principal.agent_id,
                    task,
                    session,
                    dedup,
                    json.dumps(payload, ensure_ascii=False, allow_nan=False),
                    now,
                    now,
                ),
            )

    @staticmethod
    def unpack(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["payload"] = json.loads(result["payload"])
        return result

    def get(self, kind: str, record_id: str, principal: Principal) -> dict[str, Any]:
        with self.lock:
            result = self.unpack(
                self.db.execute(
                    "SELECT * FROM entities WHERE kind=? AND id=? AND tenant=? AND user=?",
                    (kind, record_id, principal.tenant_id, principal.user_id),
                ).fetchone()
            )
        if result is None:
            raise LookupError("Resource not found or not authorized")
        return result

    def list(
        self, kind: str, principal: Principal, *, task: str | None = None, own_agent: bool = False
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM entities WHERE kind=? AND tenant=? AND user=?"
        args: list[Any] = [kind, principal.tenant_id, principal.user_id]
        if task is not None:
            sql += " AND task=?"
            args.append(task)
        if own_agent:
            sql += " AND agent=?"
            args.append(principal.agent_id)
        sql += " ORDER BY created DESC LIMIT 1000"
        with self.lock:
            return [
                item
                for row in self.db.execute(sql, args).fetchall()
                if (item := self.unpack(row)) is not None
            ]

    def find_dedup(self, kind: str, principal: Principal, dedup: str) -> dict[str, Any] | None:
        with self.lock:
            return self.unpack(
                self.db.execute(
                    "SELECT * FROM entities WHERE kind=? AND tenant=? AND user=? AND agent=? AND dedup=?",
                    (kind, principal.tenant_id, principal.user_id, principal.agent_id, dedup),
                ).fetchone()
            )

    def update(self, kind: str, record_id: str, payload: dict[str, Any]) -> None:
        with self.lock, self.db:
            changed = self.db.execute(
                "UPDATE entities SET payload=?,updated=? WHERE kind=? AND id=?",
                (json.dumps(payload, ensure_ascii=False, allow_nan=False), time.time(), kind, record_id),
            ).rowcount
            if changed != 1:
                raise LookupError("Resource was deleted")

    def delete(self, kind: str, record_id: str, principal: Principal) -> None:
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM entities WHERE kind=? AND id=? AND tenant=? AND user=?",
                (kind, record_id, principal.tenant_id, principal.user_id),
            )

    @staticmethod
    def _session_metadata_row(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["pinned"] = bool(value["pinned"])
        value["archived"] = bool(value["archived"])
        return value

    def get_session_metadata(self, session_id: str, principal: Principal) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM session_metadata WHERE session_id=? AND tenant=? AND user=?",
                (session_id, principal.tenant_id, principal.user_id),
            ).fetchone()
        return self._session_metadata_row(row) if row is not None else None

    def list_session_metadata(self, principal: Principal) -> dict[str, dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM session_metadata WHERE tenant=? AND user=?",
                (principal.tenant_id, principal.user_id),
            ).fetchall()
        return {row["session_id"]: self._session_metadata_row(row) for row in rows}

    def put_session_metadata(self, session_id: str, principal: Principal, value: dict[str, Any]) -> None:
        with self.lock, self.db:
            self.db.execute(
                """INSERT INTO session_metadata
                   (session_id,tenant,user,agent,title,title_source,pinned,archived,
                    category,project,title_generated_at,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(session_id,tenant,user) DO UPDATE SET
                     agent=excluded.agent, title=excluded.title, title_source=excluded.title_source,
                     pinned=excluded.pinned, archived=excluded.archived, category=excluded.category,
                     project=excluded.project, title_generated_at=excluded.title_generated_at,
                     updated=excluded.updated""",
                (
                    session_id,
                    principal.tenant_id,
                    principal.user_id,
                    principal.agent_id,
                    value["title"],
                    value["title_source"],
                    int(bool(value.get("pinned"))),
                    int(bool(value.get("archived"))),
                    value["category"],
                    value["project"],
                    value.get("title_generated_at"),
                    value["updated"],
                ),
            )

    def patch_session_metadata(
        self,
        session_id: str,
        principal: Principal,
        defaults: dict[str, Any],
        changes: dict[str, Any],
    ) -> None:
        """Field-wise upsert so pinning a session cannot revert a new title."""
        fields = {
            "title", "title_source", "pinned", "archived", "category",
            "project", "category_manual", "project_manual",
            "title_generated_at", "updated",
        }
        if not set(changes) <= fields:
            raise ValueError("Unknown session metadata field")
        with self.lock, self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO session_metadata
                   (session_id,tenant,user,agent,title,title_source,pinned,archived,
                    category,project,title_generated_at,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    session_id,
                    principal.tenant_id,
                    principal.user_id,
                    principal.agent_id,
                    defaults["title"],
                    defaults["title_source"],
                    int(bool(defaults.get("pinned"))),
                    int(bool(defaults.get("archived"))),
                    defaults["category"],
                    defaults["project"],
                    defaults.get("title_generated_at"),
                    defaults["updated"],
                ),
            )
            if changes:
                assignments = ", ".join(f"{field}=?" for field in changes)
                self.db.execute(
                    f"UPDATE session_metadata SET {assignments} "
                    "WHERE session_id=? AND tenant=? AND user=?",
                    (*changes.values(), session_id, principal.tenant_id, principal.user_id),
                )

    def apply_generated_session_metadata(
        self, session_id: str, principal: Principal, value: dict[str, Any]
    ) -> None:
        """Write generated metadata without ever replacing a user title.

        The CASE expressions make the rename-in-flight guarantee atomic rather
        than a read-modify-write check in Python.
        """
        with self.lock, self.db:
            self.db.execute(
                """INSERT INTO session_metadata
                   (session_id,tenant,user,agent,title,title_source,pinned,archived,
                    category,project,title_generated_at,updated)
                   VALUES(?,?,?,?,?,?,0,0,?,?,?,?)
                   ON CONFLICT(session_id,tenant,user) DO UPDATE SET
                     category=CASE WHEN session_metadata.category_manual=1
                                THEN session_metadata.category ELSE excluded.category END,
                     project=CASE WHEN session_metadata.project_manual=1
                                THEN session_metadata.project ELSE excluded.project END,
                     title=CASE WHEN session_metadata.title_source='manual'
                                THEN session_metadata.title ELSE excluded.title END,
                     title_source=CASE WHEN session_metadata.title_source='manual'
                                THEN 'manual' ELSE excluded.title_source END,
                     title_generated_at=CASE WHEN session_metadata.title_source='manual'
                                THEN session_metadata.title_generated_at
                                ELSE excluded.title_generated_at END,
                     updated=excluded.updated""",
                (
                    session_id,
                    principal.tenant_id,
                    principal.user_id,
                    principal.agent_id,
                    value["title"],
                    value["title_source"],
                    value["category"],
                    value["project"],
                    value.get("title_generated_at"),
                    value["updated"],
                ),
            )

    def get_session_note(self, session_id: str, principal: Principal) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(
                """SELECT * FROM session_notes
                   WHERE session_id=? AND tenant=? AND user=? AND agent=?""",
                (session_id, principal.tenant_id, principal.user_id, principal.agent_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_session_notes(
        self, principal: Principal, *, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM session_notes WHERE tenant=? AND user=? AND agent=?"
        args: list[Any] = [principal.tenant_id, principal.user_id, principal.agent_id]
        if session_id is not None:
            sql += " AND session_id=?"
            args.append(session_id)
        sql += " ORDER BY updated DESC, created DESC LIMIT 1000"
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def put_session_note(self, value: dict[str, Any]) -> None:
        with self.lock, self.db:
            self.db.execute(
                """INSERT INTO session_notes
                   (note_id,tenant,user,agent,session_id,title,category,project,
                    note,excerpt,message_count,created,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(tenant,user,agent,session_id) DO UPDATE SET
                     title=excluded.title, category=excluded.category,
                     project=excluded.project, note=excluded.note,
                     excerpt=excluded.excerpt, message_count=excluded.message_count,
                     updated=excluded.updated""",
                (
                    value["note_id"],
                    value["tenant"],
                    value["user"],
                    value["agent"],
                    value["session_id"],
                    value["title"],
                    value["category"],
                    value["project"],
                    value["note"],
                    value["excerpt"],
                    value["message_count"],
                    value["created"],
                    value["updated"],
                ),
            )

    def delete_session_note(self, note_id: str, principal: Principal) -> int:
        with self.lock, self.db:
            return self.db.execute(
                "DELETE FROM session_notes WHERE note_id=? AND tenant=? AND user=? AND agent=?",
                (note_id, principal.tenant_id, principal.user_id, principal.agent_id),
            ).rowcount

    def delete_session(self, session_id: str, principal: Principal) -> None:
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM entities WHERE tenant=? AND user=? AND (session=? OR (kind='session' AND id=?))",
                (principal.tenant_id, principal.user_id, session_id, session_id),
            )
            self.db.execute(
                "DELETE FROM session_metadata WHERE session_id=? AND tenant=? AND user=?",
                (session_id, principal.tenant_id, principal.user_id),
            )
            # Session notes are an intentional memory library, not part of the
            # conversation payload: deleting a chat must not erase a memory the
            # user explicitly saved. Notes are deleted only through their own
            # DELETE endpoint.

    def purge(self, retention_days: int) -> None:
        cutoff = time.time() - retention_days * 86400
        with self.lock, self.db:
            self.db.execute("DELETE FROM entities WHERE updated<?", (cutoff,))
            # Notes are an intentional memory library and survive session
            # retention; orphaned metadata rows have no reader and are removed.
            self.db.execute(
                """DELETE FROM session_metadata WHERE NOT EXISTS (
                     SELECT 1 FROM entities e
                     WHERE e.kind='session' AND e.id=session_metadata.session_id
                       AND e.tenant=session_metadata.tenant AND e.user=session_metadata.user
                   )"""
            )
