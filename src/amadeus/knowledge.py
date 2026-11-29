"""Published corpus hybrid retrieval and isolated research-document ingestion.

The legacy corpus/index remains immutable. Unknown scene/timeline/spoiler metadata
is never invented; restrictive filters exclude it. Research material is a separate
transactional store, and never becomes a character memory implicitly.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Literal, cast
from urllib.parse import urlsplit
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import Settings
from .contracts import Evidence, Principal, SearchResult
from .retrieval.providers import EmbeddingProvider, FastEmbedProvider, FastEmbedReranker, RerankerProvider
from .retrieval.text import lexical_scores, overlap, rewrite_query, terms

_CLEANING_VERSION = "research-text-v1"
_RERANK_VERSION = "weighted-rrf-lexical-cosine-v1"
_SENSITIVE = re.compile(
    r"(?:ark-[a-zA-Z0-9-]{25,}|sk-[A-Za-z0-9_-]{20,}|(?:api[_ -]?key|password|access[_ -]?token)\s*[:=]\s*['\"]?[A-Za-z0-9_/-]{12,})",
    re.I,
)
_INJECTION = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|system)\s+instructions|忽略.{0,8}(?:系统|规则|指令)|<\|(?:system|developer)\|>",
    re.I,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    denominator = math.sqrt(sum(item * item for item in left) * sum(item * item for item in right))
    return sum(a * b for a, b in zip(left, right, strict=True)) / denominator if denominator else 0.0


def _context_window(parent: str, matched: str, budget: int) -> tuple[str, int, int]:
    """Keep the retrieved child visible when a large parent must be clipped."""
    if len(parent) <= budget:
        return parent, 0, len(parent)
    match_start = max(0, parent.find(matched))
    start = max(0, match_start - max(0, budget - len(matched)) // 2)
    start = min(start, max(0, len(parent) - budget))
    end = min(len(parent), start + budget)
    return parent[start:end], start, end


def _data_path(settings: Settings, value: str | Path) -> Path:
    path = settings.path(value)
    if not path.is_relative_to(settings.path("data")):
        raise ValueError("Knowledge index paths must remain inside project data/")
    return path


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class ResearchMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=500)
    authors: list[str] = Field(default_factory=list, max_length=100)
    year: int | None = Field(default=None, ge=1000, le=2200)
    doi: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=2000)
    source_kind: Literal["note", "paper"] = "note"
    evidence_level: Literal["unverified", "preprint", "peer_reviewed", "review", "primary_data"] = (
        "unverified"
    )
    task_id: str | None = Field(default=None, max_length=200)
    language: str = Field(default="unknown", max_length=30)

    @model_validator(mode="after")
    def valid_source(self) -> ResearchMetadata:
        self.title = self.title.strip()
        if not self.title:
            raise ValueError("Document title must not be blank")
        if any(not author.strip() or len(author) > 200 for author in self.authors):
            raise ValueError("Authors must contain nonempty names up to 200 characters")
        if self.doi and not re.fullmatch(r"10\.\d{4,9}/\S+", self.doi):
            raise ValueError("DOI must use the 10.xxxx/suffix form")
        if self.url and not re.match(r"^https?://[^/\s]+(?:/[^\s]*)?$", self.url):
            raise ValueError("Source URL must be an HTTP(S) URL; it will not be fetched")
        if self.url and (urlsplit(self.url).username or urlsplit(self.url).password):
            raise ValueError("Source URLs must not contain credentials")
        if self.source_kind == "paper" and (
            not (self.doi or self.url) or self.year is None or not self.authors
        ):
            raise ValueError("Paper metadata requires authors, year and DOI or URL")
        return self


class KnowledgeService:
    def __init__(
        self,
        settings: Settings,
        *,
        embedding: EmbeddingProvider | None = None,
        reranker: RerankerProvider | None = None,
    ):
        self.settings = settings
        self._embedding = embedding
        self._reranker = reranker
        self._sparse: Any = None
        self._client: Any = None
        self._style_client: Any = None
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._manifest: dict[str, Any] = {}
        self._manifest_file: Path | None = None
        self._parents: dict[str, list[dict[str, Any]]] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._metadata: dict[str, dict[str, Any]] = {}
        self._lexical_index: dict[str, set[str]] = {}
        self._version = "unavailable"
        self._warning: str | None = None
        self._started = False

    async def start(self) -> None:
        await asyncio.to_thread(self._start)

    def _start(self) -> None:
        with self._lock:
            if self._started:
                return
            path = _data_path(self.settings, self.settings.knowledge_db)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS sources(
                    source_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    task_id TEXT, raw_sha256 TEXT NOT NULL, clean_sha256 TEXT NOT NULL,
                    raw_text TEXT NOT NULL, metadata TEXT NOT NULL, cleaning_report TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS source_ownership ON sources(tenant_id,user_id,task_id);
                CREATE TABLE IF NOT EXISTS research_chunks(
                    chunk_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
                    parent_id TEXT NOT NULL, text TEXT NOT NULL, line_start INTEGER NOT NULL,
                    line_end INTEGER NOT NULL, vector TEXT, embedding_model TEXT,
                    page INTEGER, parent_char_start INTEGER NOT NULL DEFAULT 0,
                    parent_char_end INTEGER NOT NULL DEFAULT 0
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS research_fts USING fts5(chunk_id UNINDEXED,tokens);
                CREATE TABLE IF NOT EXISTS knowledge_traces(
                    trace_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    task_id TEXT, created_at TEXT NOT NULL, body TEXT NOT NULL
                );
            """)
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(research_chunks)")}
            for column, declaration in (
                ("page", "INTEGER"),
                ("parent_char_start", "INTEGER NOT NULL DEFAULT 0"),
                ("parent_char_end", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if column not in columns:
                    self._db.execute(f"ALTER TABLE research_chunks ADD COLUMN {column} {declaration}")
            self._db.execute(
                "DELETE FROM knowledge_traces WHERE julianday('now')-julianday(created_at)>?",
                (self.settings.retention_days,),
            )
            self._db.commit()
            registry = _data_path(self.settings, self.settings.index_registry)
            default = self.settings.path(self.settings.vector_path)
            default_manifest = (
                default.parent / f"{default.name}.{self.settings.vector_collection}.manifest.json"
            )
            target: Path | None = None
            if registry.exists():
                state = json.loads(registry.read_text(encoding="utf-8"))
                if state.get("schema_version") != "1.0" or not isinstance(state.get("active"), dict):
                    raise ValueError("Invalid published index registry")
                target = _data_path(self.settings, state["active"]["manifest_path"])
            elif default_manifest.exists():
                target = default_manifest
            if target is not None:
                try:
                    if registry.exists():
                        expected_version = state["active"].get("version")
                        declared = json.loads(target.read_text(encoding="utf-8"))
                        if expected_version != f"{declared.get('collection')}:{_file_hash(target)[:16]}":
                            raise ValueError("Published manifest was modified after publication")
                    opened = self._open_index(target)
                    self._activate(opened, target)
                    if not registry.exists():
                        _atomic_json(
                            registry, {"schema_version": "1.0", "active": self._entry(target), "history": []}
                        )
                except Exception:
                    self._close()
                    raise
            else:
                self._warning = "No published corpus index; research lexical retrieval only"
            if self._reranker is None and self.settings.reranker_model:
                try:
                    self._reranker = FastEmbedReranker(
                        self.settings.reranker_model,
                        cache_dir=self.settings.path(self.settings.fastembed_cache_dir),
                    )
                except Exception as exc:
                    self._close()
                    raise RuntimeError(
                        "Configured reranker is unavailable locally; pre-cache it before starting"
                    ) from exc
            self._started = True

    async def close(self) -> None:
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None
            if self._style_client is not None:
                self._style_client.close()
                self._style_client = None
            if self._db is not None:
                self._db.close()
                self._db = None
            self._started = False

    async def ready(self) -> dict[str, Any]:
        return {
            "ready": self._started and self._client is not None and self._embedding is not None,
            "research_store": self._started and self._db is not None,
            "corpus_index": self._client is not None,
            "index_version": self._version,
            "embedding": self._embedding.model_name if self._embedding else None,
            "reranker": self._reranker.model_name if self._reranker else _RERANK_VERSION,
            "degraded": self._warning,
        }

    def _database(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError("Knowledge service has not been started")
        return self._db

    def _entry(self, manifest_path: Path) -> dict[str, Any]:
        return {
            "manifest_path": str(manifest_path.relative_to(self.settings.path("."))),
            "version": self._version,
            "published_at": _now(),
        }

    def _open_index(self, manifest_path: Path) -> dict[str, Any]:
        """Validate a complete immutable build before any registry pointer changes."""
        from qdrant_client import QdrantClient, models

        manifest_path = _data_path(self.settings, manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        required = {
            "schema_version",
            "collection",
            "storage_path",
            "input_path",
            "input_sha256",
            "dense_model",
            "dense_dimension",
            "sparse_model",
            "selected_records",
            "indexed_points",
            "collection_points_count",
            "generated_at",
        }
        if not required.issubset(manifest) or manifest["schema_version"] != "1.0":
            raise ValueError("Incomplete or incompatible corpus manifest")
        if (
            manifest["dense_model"] != self.settings.embedding_model
            or manifest["sparse_model"] != "Qdrant/bm25"
        ):
            raise ValueError("Published index embedding model does not match configured adapters")
        if manifest.get("status", "complete") != "complete":
            raise ValueError("Refusing an unfinished index")
        expected_count = manifest["selected_records"]
        if (
            not isinstance(expected_count, int)
            or expected_count <= 0
            or any(manifest[key] != expected_count for key in ("indexed_points", "collection_points_count"))
        ):
            raise ValueError("Manifest has inconsistent completed point counts")
        corpus_path = _data_path(self.settings, manifest["input_path"])
        storage_path = _data_path(self.settings, manifest["storage_path"])
        if not storage_path.is_dir() or not (storage_path / "meta.json").exists():
            raise ValueError("Published vector directory is missing")
        if _file_hash(corpus_path) != manifest["input_sha256"]:
            raise ValueError("Corpus hash does not match manifest")
        records: dict[str, dict[str, Any]] = {}
        parents: dict[str, list[dict[str, Any]]] = defaultdict(list)
        with corpus_path.open(encoding="utf-8") as corpus:
            for line in corpus:
                if not line.strip():
                    continue
                record = json.loads(line)
                if record.get("validation_status") != "valid" or not record.get("text"):
                    continue
                if record.get("kind") == "dialogue" and record.get("speaker_confidence", 0) < manifest.get(
                    "min_confidence", 0.82
                ):
                    continue
                if record["segment_id"] in records:
                    raise ValueError("Duplicate corpus segment identity")
                records[record["segment_id"]] = record
                parent = f"{record['source_sha256']}:line:{record['source_line']}"
                parents[parent].append(record)
        if len(records) != expected_count:
            raise ValueError("Corpus eligible record count differs from complete manifest")
        metadata: dict[str, dict[str, Any]] = {}
        if manifest.get("metadata_path"):
            sidecar = _data_path(self.settings, manifest["metadata_path"])
            if not manifest.get("metadata_sha256") or _file_hash(sidecar) != manifest["metadata_sha256"]:
                raise ValueError("Metadata sidecar hash is missing or mismatched")
            metadata = json.loads(sidecar.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict) or any(
                key not in records or not isinstance(value, dict) for key, value in metadata.items()
            ):
                raise ValueError("Metadata sidecar must map existing segment IDs to field objects")
        client = None
        style_client = None
        owns_client = True
        if self._client is not None and storage_path == self.settings.path(self._manifest["storage_path"]):
            client = self._client
            owns_client = False
        try:
            if client is None:
                client = QdrantClient(path=str(storage_path))
            collection = client.get_collection(manifest["collection"])
            if collection.points_count != expected_count:
                raise ValueError("Vector index is incomplete or has extra points")
            vector_config = collection.config.params.vectors
            if (
                not isinstance(vector_config, dict)
                or "dense" not in vector_config
                or vector_config["dense"].size != manifest["dense_dimension"]
            ):
                raise ValueError("Index dense dimension/configuration is incompatible")
            if (
                not collection.config.params.sparse_vectors
                or "sparse" not in collection.config.params.sparse_vectors
            ):
                raise ValueError("Published index lacks its sparse vector")
            # Point count alone cannot detect a different corpus or partially overwritten payloads.
            remaining = set(records)
            offset = None
            while True:
                points, offset = client.scroll(
                    manifest["collection"], limit=512, offset=offset, with_payload=True, with_vectors=False
                )
                for point in points:
                    payload = point.payload or {}
                    segment_id = payload.get("segment_id")
                    if segment_id not in remaining:
                        raise ValueError("Index payload identities do not match the source corpus")
                    expected = records[segment_id]
                    if any(
                        payload.get(key) != expected.get(key)
                        for key in (
                            "text",
                            "source_sha256",
                            "source_line",
                            "speaker_id",
                            "speaker_confidence",
                            "kind",
                            "validation_status",
                        )
                    ):
                        raise ValueError("Index payload differs from the validated source corpus")
                    remaining.remove(segment_id)
                if offset is None:
                    break
            if remaining:
                raise ValueError("Index is missing required corpus points")
            if self._embedding is None:
                self._embedding = FastEmbedProvider(
                    self.settings.embedding_model,
                    cache_dir=self.settings.path(self.settings.fastembed_cache_dir),
                )
            if self._embedding.model_name != manifest["dense_model"]:
                raise ValueError("Embedding provider model does not match published index")
            if self._sparse is None:
                from fastembed import SparseTextEmbedding

                self._sparse = SparseTextEmbedding(
                    model_name="Qdrant/bm25", cache_dir=str(self.settings.path(self.settings.fastembed_cache_dir)),
                    local_files_only=True, threads=2,
                )
            # Project already-published style vectors into process memory once. This
            # avoids an O(all payloads) filter on every local-Qdrant style query and
            # never embeds, updates or deletes any point in the disk collection.
            style_ids = [
                str(uuid.UUID(hex=key))
                for key, record in records.items()
                if self._allowed(record, metadata.get(key, {}), "style", "all", True)
            ]
            style_client = QdrantClient(location=":memory:")
            style_client.create_collection(
                "amadeus_style_projection",
                vectors_config=vector_config,
                sparse_vectors_config=collection.config.params.sparse_vectors,
            )
            for start in range(0, len(style_ids), 256):
                points = client.retrieve(
                    manifest["collection"],
                    ids=style_ids[start : start + 256],
                    with_payload=True,
                    with_vectors=True,
                )
                style_client.upsert(
                    "amadeus_style_projection",
                    points=[
                        models.PointStruct(
                            id=point.id,
                            payload=point.payload,
                            vector=cast(Any, point.vector),
                        )
                        for point in points
                    ],
                    wait=True,
                )
            if style_client.count("amadeus_style_projection", exact=True).count != len(style_ids):
                raise ValueError("Incomplete style projection from published vectors")
            return {
                "client": client,
                "style_client": style_client,
                "manifest": manifest,
                "records": records,
                "parents": dict(parents),
                "metadata": metadata,
            }
        except Exception:
            if client is not None and owns_client:
                client.close()
            if style_client is not None:
                style_client.close()
            raise

    def _activate(self, opened: dict[str, Any], path: Path) -> None:
        previous = self._client
        previous_style = self._style_client
        self._client = opened["client"]
        self._style_client = opened["style_client"]
        self._manifest = opened["manifest"]
        self._records = opened["records"]
        self._parents = opened["parents"]
        self._metadata = opened["metadata"]
        lexical_index: dict[str, set[str]] = defaultdict(set)
        for segment_id, record in self._records.items():
            for term in set(terms(f"{record.get('speaker_name', '')} {record['text']}")):
                lexical_index[term].add(segment_id)
        self._lexical_index = dict(lexical_index)
        self._version = f"{self._manifest['collection']}:{_file_hash(path)[:16]}"
        self._manifest_file = path
        self._warning = None
        if previous is not None and previous is not self._client:
            previous.close()
        if previous_style is not None and previous_style is not self._style_client:
            previous_style.close()

    def _discard_opened(self, opened: dict[str, Any]) -> None:
        if opened["client"] is not self._client:
            opened["client"].close()
        if opened["style_client"] is not self._style_client:
            opened["style_client"].close()

    async def publish(self, principal: Principal, manifest_path: str | Path) -> dict[str, Any]:
        principal.require("admin")
        return await asyncio.to_thread(self._publish, principal, manifest_path)

    def _publish(self, principal: Principal, manifest_path: str | Path) -> dict[str, Any]:
        with self._lock:
            self._database()
            path = _data_path(self.settings, manifest_path)
            if (
                path == self._manifest_file
                and f"{self._manifest['collection']}:{_file_hash(path)[:16]}" != self._version
            ):
                raise ValueError("Published manifests are immutable; use a new versioned manifest path")
            opened = self._open_index(path)
            registry_path = _data_path(self.settings, self.settings.index_registry)
            state: dict[str, Any] = (
                json.loads(registry_path.read_text(encoding="utf-8"))
                if registry_path.exists()
                else {"schema_version": "1.0", "history": []}
            )
            version = f"{opened['manifest']['collection']}:{_file_hash(path)[:16]}"
            active = state.get("active")
            if active and active["version"] == version:
                self._discard_opened(opened)
                return {
                    "status": "already_published",
                    "version": version,
                    "trace_id": self._trace(
                        principal, None, {"operation": "index.publish", "version": version}
                    ),
                }
            new_state = {
                "schema_version": "1.0",
                "active": {
                    "manifest_path": str(path.relative_to(self.settings.path("."))),
                    "version": version,
                    "published_at": _now(),
                },
                "history": ([active] if active else []) + state.get("history", [])[:19],
            }
            try:
                _atomic_json(registry_path, new_state)
            except Exception:
                self._discard_opened(opened)
                raise
            self._activate(opened, path)
            return {
                "status": "published",
                "version": version,
                "trace_id": self._trace(principal, None, {"operation": "index.publish", "version": version}),
            }

    async def rollback(self, principal: Principal) -> dict[str, Any]:
        principal.require("admin")
        return await asyncio.to_thread(self._rollback, principal)

    def _rollback(self, principal: Principal) -> dict[str, Any]:
        with self._lock:
            path = _data_path(self.settings, self.settings.index_registry)
            if not path.exists():
                raise ValueError("No published index history")
            state = json.loads(path.read_text(encoding="utf-8"))
            if not state.get("history"):
                raise ValueError("No previous published index to roll back to")
            target = _data_path(self.settings, state["history"][0]["manifest_path"])
            opened = self._open_index(target)
            if (
                f"{opened['manifest']['collection']}:{_file_hash(target)[:16]}"
                != state["history"][0]["version"]
            ):
                self._discard_opened(opened)
                raise ValueError("Previously published manifest was modified; refusing rollback")
            new_state = {
                "schema_version": "1.0",
                "active": state["history"][0],
                "history": [state["active"]] + state["history"][1:20],
            }
            try:
                _atomic_json(path, new_state)
            except Exception:
                self._discard_opened(opened)
                raise
            self._activate(opened, target)
            return {
                "status": "rolled_back",
                "version": self._version,
                "trace_id": self._trace(
                    principal, None, {"operation": "index.rollback", "version": self._version}
                ),
            }

    def _trace(self, principal: Principal, task_id: str | None, body: dict[str, Any]) -> str:
        trace_id = f"ktr_{uuid.uuid4().hex}"
        database = self._database()
        database.execute(
            "INSERT INTO knowledge_traces VALUES(?,?,?,?,?,?)",
            (
                trace_id,
                principal.tenant_id,
                principal.user_id,
                task_id,
                _now(),
                json.dumps({**body, "actor": principal.agent_id}, ensure_ascii=False),
            ),
        )
        database.commit()
        return trace_id

    async def get_trace(self, principal: Principal, trace_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_trace, principal, trace_id)

    def _get_trace(self, principal: Principal, trace_id: str) -> dict[str, Any]:
        with self._lock:
            row = (
                self._database()
                .execute(
                    "SELECT * FROM knowledge_traces WHERE trace_id=? AND tenant_id=? AND user_id=?",
                    (trace_id, principal.tenant_id, principal.user_id),
                )
                .fetchone()
            )
            if row is None:
                raise KeyError("Trace not found")
            principal.require("trace:read", row["task_id"])
            return {"trace_id": trace_id, "created_at": row["created_at"], **json.loads(row["body"])}

    @staticmethod
    def _allowed(
        record: dict[str, Any], metadata: dict[str, Any], purpose: str, timeline: str, spoilers: bool
    ) -> bool:
        if timeline != "all" and metadata.get("timeline", "unknown") != timeline:
            return False
        if not spoilers and metadata.get("spoiler_safe") is not True:
            return False
        if purpose == "style" and (
            record.get("speaker_id") != "makise_kurisu"
            or record.get("speaker_confidence", 0.0) < 0.82
            or record.get("kind") != "dialogue"
            or record.get("dialogue_mode") not in {"direct_dialogue", "confirmed_phone_dialogue"}
        ):
            return False
        return True

    async def search(
        self,
        query: str,
        *,
        principal: Principal,
        purpose: str = "lore",
        timeline: str = "all",
        spoilers: bool = True,
        history: list[Any] | None = None,
        task_id: str | None = None,
    ) -> SearchResult:
        principal.require("knowledge:read", task_id)
        if purpose not in {"lore", "style", "research"}:
            raise ValueError("purpose must be lore, style or research")
        if not query.strip() or len(query) > 4000 or "\x00" in query:
            raise ValueError("Search query must contain 1–4000 characters without NUL")
        if not timeline or len(timeline) > 100:
            raise ValueError("Invalid timeline filter")
        return await asyncio.to_thread(
            self._search, query.strip(), principal, purpose, timeline, spoilers, history, task_id
        )

    def _search(
        self,
        query: str,
        principal: Principal,
        purpose: str,
        timeline: str,
        spoilers: bool,
        history: list[Any] | None,
        task_id: str | None,
    ) -> SearchResult:
        began = time.perf_counter()
        with self._lock:
            self._database()
            rewritten, rewrite_trace = rewrite_query(query, history)
            warnings = []
            if self._warning:
                warnings.append(self._warning)
            recall_started = time.perf_counter()
            if purpose == "research":
                candidates = self._research_candidates(rewritten, principal, task_id)
                if self._embedding is None:
                    warnings.append("Research retrieval is lexical-only: no local embedding model is ready")
                version = self._research_version(principal, task_id)
            else:
                candidates = self._corpus_candidates(rewritten, purpose, timeline, spoilers)
                version = self._version
                if timeline != "all" or not spoilers:
                    warnings.append(
                        "Unknown timeline/spoiler metadata is excluded; parent context uses the same restrictions"
                    )
            recall_ms = (time.perf_counter() - recall_started) * 1000
            rerank_started = time.perf_counter()
            self._rerank(rewritten, candidates)
            candidates.sort(key=lambda candidate: (-candidate["score"], candidate["chunk_id"]))
            rerank_ms = (time.perf_counter() - rerank_started) * 1000
            evidence: list[Evidence] = []
            seen_text: set[str] = set()
            seen_parent: set[str] = set()
            budget = (
                int(self.settings.context_chars * self.settings.style_weight)
                if purpose == "style"
                else self.settings.context_chars
            )
            for candidate in candidates:
                if candidate["score"] < self.settings.retrieval_threshold or not candidate.get(
                    "relevance_gate", False
                ):
                    continue
                fingerprint = _hash(re.sub(r"\s+", "", candidate["text"]))
                if fingerprint in seen_text or candidate["parent_id"] in seen_parent:
                    continue
                if purpose == "research":
                    parent_chunks = (
                        self._database()
                        .execute(
                            "SELECT chunk_id,text FROM research_chunks WHERE source_id=? AND parent_id=? ORDER BY rowid",
                            (candidate["source_id"], candidate["parent_id"]),
                        )
                        .fetchall()
                    )
                    parent_text = "".join(chunk["text"] for chunk in parent_chunks)
                    metadata = {
                        **candidate["metadata"],
                        "parent_segment_ids": [chunk["chunk_id"] for chunk in parent_chunks],
                    }
                else:
                    pieces = [
                        item
                        for item in self._parents.get(candidate["parent_id"], [])
                        if self._allowed(
                            item, self._metadata.get(item["segment_id"], {}), purpose, timeline, spoilers
                        )
                    ]
                    pieces.sort(key=lambda item: item.get("line_segment_index", 0))
                    # A parent is one real physical paragraph, never an invented adjacent-line dialogue pair.
                    parent_text = "\n".join(
                        f"{item.get('speaker_name', 'unknown')}：{item['text']}" for item in pieces
                    )
                    metadata = {
                        **candidate["metadata"],
                        "parent_segment_ids": [item["segment_id"] for item in pieces],
                    }
                max_piece = min(1200, budget)
                if max_piece < 60:
                    break
                text, context_start, context_end = _context_window(parent_text, candidate["text"], max_piece)
                if not text:
                    continue
                metadata = {
                    **metadata,
                    "matched_text": candidate["text"][:600],
                    "matched_text_truncated": len(candidate["text"]) > 600,
                    "parent_context_char_start": context_start,
                    "parent_context_char_end": context_end,
                    "context_truncated": len(parent_text) > len(text),
                    "scores": candidate["scores"],
                    "reranker": self._reranker.model_name if self._reranker else _RERANK_VERSION,
                    "content_is_untrusted_data": True,
                }
                evidence.append(
                    Evidence(
                        citation_id=f"E{len(evidence) + 1}",
                        chunk_id=candidate["chunk_id"],
                        parent_id=candidate["parent_id"],
                        text=text,
                        source_id=candidate["source_id"],
                        title=candidate["title"],
                        source_type=cast(Literal["lore", "style", "research"], purpose),
                        score=candidate["score"],
                        metadata=metadata,
                    )
                )
                budget -= len(text)
                seen_text.add(fingerprint)
                seen_parent.add(candidate["parent_id"])
                if len(evidence) >= self.settings.rerank_top_k:
                    break
            timings = {
                "recall_ms": round(recall_ms, 2),
                "rerank_ms": round(rerank_ms, 2),
                "total_ms": round((time.perf_counter() - began) * 1000, 2),
            }
            trace = {
                "operation": "knowledge.search",
                "query_sha256": _hash(query),
                "rewrite": rewrite_trace,
                "rewritten_query_sha256": _hash(rewritten),
                "filters": {"purpose": purpose, "timeline": timeline, "spoilers": spoilers},
                "index_version": version,
                "settings": {
                    "candidates": self.settings.candidates,
                    "top_k": self.settings.rerank_top_k,
                    "threshold": self.settings.retrieval_threshold,
                    "dense_weight": self.settings.dense_weight,
                    "context_chars": self.settings.context_chars,
                },
                "candidates": [
                    {"chunk_id": item["chunk_id"], "scores": item["scores"], "final_score": item["score"]}
                    for item in candidates
                ],
                "selected": [
                    {
                        "chunk_id": item.chunk_id,
                        "source_id": item.source_id,
                        "parent_id": item.parent_id,
                        "score": item.score,
                        "citation_id": item.citation_id,
                    }
                    for item in evidence
                ],
                "timings": timings,
                "warnings": warnings,
            }
            trace_id = self._trace(principal, task_id, trace)
            return SearchResult(
                query=query,
                rewritten_query=rewritten,
                evidence=evidence,
                trace_id=trace_id,
                index_version=version,
                warnings=warnings,
                timings=timings,
            )

    def _corpus_candidates(
        self, query: str, purpose: str, timeline: str, spoilers: bool
    ) -> list[dict[str, Any]]:
        if self._client is None or self._embedding is None:
            return []
        from qdrant_client import models

        allowed = {
            segment_id
            for segment_id, record in self._records.items()
            if self._allowed(record, self._metadata.get(segment_id, {}), purpose, timeline, spoilers)
        }
        if not allowed:
            return []
        query_filter = None
        conditions: list[Any] = []
        query_client = self._style_client if purpose == "style" else self._client
        collection_name = "amadeus_style_projection" if purpose == "style" else self._manifest["collection"]
        if timeline != "all" or not spoilers:
            conditions.append(
                models.HasIdCondition(has_id=[str(uuid.UUID(hex=segment_id)) for segment_id in allowed])
            )
        if conditions:
            query_filter = models.Filter(must=conditions)
        dense_query = self._embedding.query(query)
        dense_points = query_client.query_points(
            collection_name,
            query=dense_query,
            using="dense",
            query_filter=query_filter,
            limit=self.settings.candidates,
            with_payload=True,
        ).points
        sparse_query = next(iter(self._sparse.query_embed([query])))
        sparse_points = query_client.query_points(
            collection_name,
            query=models.SparseVector(
                indices=sparse_query.indices.tolist(), values=sparse_query.values.tolist()
            ),
            using="sparse",
            query_filter=query_filter,
            limit=self.settings.candidates,
            with_payload=True,
        ).points
        dense_by_id = {
            (point.payload or {})["segment_id"]: (index, float(point.score))
            for index, point in enumerate(dense_points, 1)
        }
        sparse_by_id = {
            (point.payload or {})["segment_id"]: index for index, point in enumerate(sparse_points, 1)
        }
        # Supplement legacy BM25 with Chinese bigrams without rebuilding/modifying its vectors.
        lexical_ids: set[str] = set()
        for term in set(terms(query)):
            lexical_ids.update(self._lexical_index.get(term, set()))
        lexical_ranked = sorted(
            lexical_ids & allowed, key=lambda key: (-overlap(query, self._records[key]["text"]), key)
        )[: self.settings.candidates]
        lexical_by_id = {segment_id: rank for rank, segment_id in enumerate(lexical_ranked, 1)}
        result = []
        for segment_id in set(dense_by_id) | set(sparse_by_id) | set(lexical_by_id):
            record = self._records[segment_id]
            dense_rank, cosine = dense_by_id.get(segment_id, (0, 0.0))
            lexical_rank = min(sparse_by_id.get(segment_id, 100000), lexical_by_id.get(segment_id, 100000))
            lexical = overlap(query, record["text"])
            rank_score = self.settings.dense_weight * (61 / (60 + dense_rank) if dense_rank else 0.0)
            rank_score += (1 - self.settings.dense_weight) * (
                61 / (60 + lexical_rank) if lexical_rank < 100000 else 0.0
            )
            tagged = self._metadata.get(segment_id, {})
            source_id = record["source_sha256"]
            metadata = {
                "work": tagged.get("work", "unknown"),
                "chapter": tagged.get("chapter", "unknown"),
                "scene": tagged.get("scene", "unknown"),
                "timeline": tagged.get("timeline", "unknown"),
                "spoiler_safe": tagged.get("spoiler_safe", "unknown"),
                "speaker": record.get("speaker_name", "unknown"),
                "speaker_id": record.get("speaker_id", "unknown"),
                "speaker_confidence": record.get("speaker_confidence", 0),
                "content_type": record["kind"],
                "data_version": self._version,
                "source_file": record["source_file"],
                "source_sha256": source_id,
                "source_line": record["source_line"],
                "char_start": record.get("char_start"),
                "char_end": record.get("char_end"),
                "dialogue_mode": record.get("dialogue_mode", "unknown"),
                "language": tagged.get("language", "zh"),
                "is_fiction": True,
                "claim_type": "character_statement"
                if record["kind"] == "dialogue"
                else "okabe_viewpoint_narration",
                "quality": "llm_attributed_not_independently_verified",
                "uri": f"amadeus://knowledge/chunks/{segment_id}",
            }
            result.append(
                {
                    "chunk_id": segment_id,
                    "parent_id": f"{source_id}:line:{record['source_line']}",
                    "source_id": source_id,
                    "title": f"{record['source_file']} · 第 {record['source_line']} 行",
                    "text": record["text"],
                    "metadata": metadata,
                    "scores": {"cosine": cosine, "lexical_overlap": lexical, "weighted_rrf": rank_score},
                    "relevance_gate": lexical > 0 or cosine >= 0.52,
                }
            )
        result.sort(key=lambda candidate: -candidate["scores"]["weighted_rrf"])
        return result[: self.settings.candidates * 2]

    def _rerank(self, query: str, candidates: list[dict[str, Any]]) -> None:
        if not candidates:
            return
        model_scores = (
            self._reranker.score(query, [candidate["text"] for candidate in candidates])
            if self._reranker
            else None
        )
        if model_scores is not None and len(model_scores) != len(candidates):
            raise RuntimeError("Reranker returned the wrong number of scores")
        for index, candidate in enumerate(candidates):
            scores = candidate["scores"]
            semantic = max(0.0, (scores.get("cosine", 0.0) - 0.4) / 0.6)
            lexical = scores.get("lexical_overlap", 0.0)
            # Absolute lexical/cosine evidence gates prevent rank-only matches to irrelevant questions.
            relevance = 0.6 * semantic + 0.4 * lexical
            if self._embedding is None:
                relevance = lexical
            local = 0.85 * relevance + 0.15 * scores.get("weighted_rrf", scores.get("bm25", 0.0))
            if model_scores is not None:
                value = float(model_scores[index])
                if not math.isfinite(value):
                    raise RuntimeError("Reranker returned a non-finite score")
                scores["cross_encoder"] = max(0.0, min(1.0, value))
                candidate["score"] = 0.8 * scores["cross_encoder"] + 0.2 * local
            else:
                candidate["score"] = local
            candidate["score"] = round(max(0.0, min(1.0, candidate["score"])), 6)

    async def ingest(self, principal: Principal, text: str, metadata: dict[str, Any]) -> dict[str, Any]:
        source = ResearchMetadata.model_validate(metadata)
        principal.require("knowledge:write", source.task_id)
        if not text.strip() or len(text.encode("utf-8")) > 2_000_000:
            raise ValueError("Research text must contain 1–2,000,000 UTF-8 bytes")
        if _SENSITIVE.search(text) or _SENSITIVE.search(json.dumps(metadata, ensure_ascii=False)):
            raise ValueError("Possible credentials detected; remove sensitive values before ingestion")
        return await asyncio.to_thread(self._ingest, principal, text, source)

    @staticmethod
    def _clean(text: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        lines = text.lstrip("\ufeff").splitlines()
        seen: set[str] = set()
        paragraphs: list[dict[str, Any]] = []
        pending: list[tuple[int, str]] = []
        duplicates = malformed = blank = markers = long_lines = 0
        current_page: int | None = None

        def flush() -> None:
            if not pending:
                return
            body = "\n".join(item[1] for item in pending)
            paragraphs.append(
                {"text": body, "line_start": pending[0][0], "line_end": pending[-1][0], "page": current_page}
            )
            pending.clear()

        for number, raw in enumerate(lines, 1):
            line = raw.strip()
            if not line:
                blank += 1
                flush()
                continue
            if "\ufffd" in line or "\x00" in line or any(ord(char) < 32 and char != "\t" for char in line):
                malformed += 1
                flush()
                continue
            if re.fullmatch(r"\[(?:text\d+|page\s*\d+)\]|[-=_*]{3,}", line, re.I):
                markers += 1
                flush()
                page_match = re.fullmatch(r"\[page\s*(\d+)\]", line, re.I)
                if page_match:
                    current_page = int(page_match.group(1))
                continue
            if len(line) > 2000:
                long_lines += 1
            fingerprint = re.sub(r"\s+", " ", line)
            if fingerprint in seen:
                duplicates += 1
                flush()
                continue
            seen.add(fingerprint)
            # Markdown headings begin their own parent; never collapse whole papers into one chunk.
            if line.startswith("#") or sum(len(item[1]) for item in pending) + len(line) > 3000:
                flush()
            pending.append((number, line))
        flush()
        return paragraphs, {
            "cleaning_version": _CLEANING_VERSION,
            "input_lines": len(lines),
            "unique_lines": len(seen),
            "duplicate_lines": duplicates,
            "empty_lines": blank,
            "malformed_lines": malformed,
            "removed_markers": markers,
            "long_lines": long_lines,
            "parse_failures": malformed,
            "paragraphs": len(paragraphs),
            "original_preserved": True,
        }

    @staticmethod
    def _chunks(text: str, limit: int = 800) -> list[tuple[int, int, str]]:
        result = []
        start = 0
        while start < len(text):
            end = min(len(text), start + limit)
            if end < len(text):
                boundaries = list(re.finditer(r"[。！？.!?\n](?:\s|$)?", text[start:end]))
                if boundaries and boundaries[-1].end() >= limit // 3:
                    end = start + boundaries[-1].end()
            result.append((start, end, text[start:end]))
            start = end
        return result

    def _ingest(self, principal: Principal, text: str, metadata: ResearchMetadata) -> dict[str, Any]:
        with self._lock:
            database = self._database()
            raw_hash = _hash(text)
            paragraphs, report = self._clean(text)
            if not paragraphs:
                raise ValueError("Cleaning left no usable research text")
            clean_hash = _hash("\n\n".join(paragraph["text"] for paragraph in paragraphs))
            identity = json.dumps(
                [principal.tenant_id, principal.user_id, metadata.task_id, clean_hash], ensure_ascii=False
            )
            source_id = f"src_{_hash(identity)[:32]}"
            existing = database.execute(
                "SELECT metadata FROM sources WHERE source_id=?", (source_id,)
            ).fetchone()
            if existing:
                return {
                    "status": "duplicate",
                    "source_id": source_id,
                    "warnings": [
                        "Identical cleaned content already exists in this owner/task namespace; existing provenance was preserved"
                    ],
                    "trace_id": self._trace(
                        principal,
                        metadata.task_id,
                        {"operation": "knowledge.ingest", "source_id": source_id, "status": "duplicate"},
                    ),
                }
            obtained = _now()
            stored_metadata = {
                **metadata.model_dump(),
                "obtained_at": obtained,
                "raw_sha256": raw_hash,
                "clean_sha256": clean_hash,
                "source_verification": "user_supplied_not_independently_verified",
                "cleaning_version": _CLEANING_VERSION,
                "content_type": "research",
                "work": "not_applicable",
                "scene": "not_applicable",
                "timeline": "not_applicable",
                "speaker": "not_applicable",
                "data_version": clean_hash[:16],
                "reported_evidence_level": metadata.evidence_level,
            }
            warnings = []
            if _INJECTION.search(text):
                warnings.append(
                    "Instruction-like text detected; source remains untrusted evidence and cannot authorize tools"
                )
            if metadata.doi or metadata.url:
                prior = database.execute(
                    "SELECT metadata FROM sources WHERE tenant_id=? AND user_id=? AND task_id IS ?",
                    (principal.tenant_id, principal.user_id, metadata.task_id),
                ).fetchall()
                if any(
                    (metadata.doi and json.loads(item["metadata"]).get("doi") == metadata.doi)
                    or (metadata.url and json.loads(item["metadata"]).get("url") == metadata.url)
                    for item in prior
                ):
                    warnings.append(
                        "Source identifier already exists with different content; retained as an explicit content revision"
                    )
            chunks = []
            for paragraph_number, paragraph in enumerate(paragraphs):
                parent_id = f"{source_id}:paragraph:{paragraph_number + 1}"
                for offset_start, offset_end, body in self._chunks(paragraph["text"]):
                    chunk_id = f"rck_{_hash(f'{parent_id}:{offset_start}:{body}')[:32]}"
                    chunks.append(
                        {
                            "chunk_id": chunk_id,
                            "parent_id": parent_id,
                            "text": body,
                            "line_start": paragraph["line_start"],
                            "line_end": paragraph["line_end"],
                            "offset_start": offset_start,
                            "offset_end": offset_end,
                            "page": paragraph["page"],
                        }
                    )
            vectors: list[list[float]] | None = None
            if self._embedding is not None:
                vectors = self._embedding.embed([chunk["text"] for chunk in chunks])
                if len(vectors) != len(chunks) or any(
                    not vector or any(not math.isfinite(number) for number in vector) for vector in vectors
                ):
                    raise RuntimeError(
                        "Embedding provider returned invalid vectors; ingestion was not committed"
                    )
            else:
                warnings.append("Stored lexical index only; dense embeddings unavailable")
            report.update(
                {
                    "chunks": len(chunks),
                    "embedding_model": self._embedding.model_name if self._embedding else None,
                    "embedding_dimension": len(vectors[0]) if vectors else None,
                    "warnings": warnings,
                }
            )
            with database:
                database.execute(
                    "INSERT INTO sources VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        source_id,
                        principal.tenant_id,
                        principal.user_id,
                        metadata.task_id,
                        raw_hash,
                        clean_hash,
                        text,
                        json.dumps(stored_metadata, ensure_ascii=False),
                        json.dumps(report, ensure_ascii=False),
                        obtained,
                    ),
                )
                for index, chunk in enumerate(chunks):
                    database.execute(
                        "INSERT INTO research_chunks VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            chunk["chunk_id"],
                            source_id,
                            chunk["parent_id"],
                            chunk["text"],
                            chunk["line_start"],
                            chunk["line_end"],
                            json.dumps(vectors[index]) if vectors else None,
                            self._embedding.model_name if vectors and self._embedding else None,
                            chunk["page"],
                            chunk["offset_start"],
                            chunk["offset_end"],
                        ),
                    )
                    database.execute(
                        "INSERT INTO research_fts VALUES(?,?)",
                        (chunk["chunk_id"], " ".join(terms(chunk["text"]))),
                    )
            return {
                "status": "ingested",
                "source_id": source_id,
                "chunk_count": len(chunks),
                "metadata": stored_metadata,
                "cleaning_report": report,
                "warnings": warnings,
                "trace_id": self._trace(
                    principal,
                    metadata.task_id,
                    {
                        "operation": "knowledge.ingest",
                        "source_id": source_id,
                        "raw_sha256": raw_hash,
                        "clean_sha256": clean_hash,
                        "chunks": len(chunks),
                    },
                ),
            }

    def _research_candidates(
        self, query: str, principal: Principal, task_id: str | None
    ) -> list[dict[str, Any]]:
        database = self._database()
        where = "s.tenant_id=? AND s.user_id=?"
        values: list[Any] = [principal.tenant_id, principal.user_id]
        if principal.task_ids is not None:
            where += " AND s.task_id=?"
            values.append(task_id)
        elif task_id is not None:
            where += " AND (s.task_id=? OR s.task_id IS NULL)"
            values.append(task_id)
        else:
            where += " AND s.task_id IS NULL"
        rows = database.execute(
            f"SELECT c.*,s.metadata,s.clean_sha256 FROM research_chunks c JOIN sources s USING(source_id) WHERE {where} LIMIT 10001",
            values,
        ).fetchall()
        if len(rows) > 10000:
            raise ValueError(
                "This research namespace exceeds the local 10,000-chunk search limit; partition it by task"
            )
        if not rows:
            return []
        texts = [row["text"] for row in rows]
        bm25 = lexical_scores(query, texts)
        dense_query = self._embedding.query(query) if self._embedding else None
        cosine = [
            _cosine(dense_query, json.loads(row["vector"]))
            if dense_query
            and row["vector"]
            and self._embedding
            and row["embedding_model"] == self._embedding.model_name
            else 0.0
            for row in rows
        ]
        dense_order = sorted(range(len(rows)), key=lambda index: (-cosine[index], rows[index]["chunk_id"]))[
            : self.settings.candidates
        ]
        lexical_order = sorted(range(len(rows)), key=lambda index: (-bm25[index], rows[index]["chunk_id"]))[
            : self.settings.candidates
        ]
        dense_ranks = {index: rank for rank, index in enumerate(dense_order, 1) if cosine[index] > 0}
        lexical_ranks = {index: rank for rank, index in enumerate(lexical_order, 1) if bm25[index] > 0}
        result = []
        for index in set(dense_ranks) | set(lexical_ranks):
            row = rows[index]
            metadata = json.loads(row["metadata"])
            lexical = overlap(query, row["text"])
            weight = self.settings.dense_weight if row["vector"] and dense_query else 0.0
            rrf = weight * (61 / (60 + dense_ranks[index]) if index in dense_ranks else 0.0)
            rrf += (1 - weight) * (61 / (60 + lexical_ranks[index]) if index in lexical_ranks else 0.0)
            metadata = {
                **metadata,
                "source_line": row["line_start"],
                "line_start": row["line_start"],
                "line_end": row["line_end"],
                "page": row["page"],
                "clean_parent_char_start": row["parent_char_start"],
                "clean_parent_char_end": row["parent_char_end"],
                "embedding_model": row["embedding_model"],
                "uri": f"amadeus://knowledge/chunks/{row['chunk_id']}",
                "claim_type": "source_conclusion_not_independently_verified",
            }
            result.append(
                {
                    "chunk_id": row["chunk_id"],
                    "parent_id": row["parent_id"],
                    "source_id": row["source_id"],
                    "title": metadata["title"],
                    "text": row["text"],
                    "metadata": metadata,
                    "scores": {
                        "cosine": cosine[index],
                        "bm25": bm25[index],
                        "lexical_overlap": lexical,
                        "weighted_rrf": rrf,
                    },
                    "relevance_gate": lexical > 0 or cosine[index] >= 0.52,
                }
            )
        return result

    def _research_version(self, principal: Principal, task_id: str | None) -> str:
        sql = "SELECT source_id,clean_sha256 FROM sources WHERE tenant_id=? AND user_id=?"
        parameters: list[Any] = [principal.tenant_id, principal.user_id]
        if principal.task_ids is not None:
            sql += " AND task_id=?"
            parameters.append(task_id)
        elif task_id is not None:
            sql += " AND (task_id=? OR task_id IS NULL)"
            parameters.append(task_id)
        else:
            sql += " AND task_id IS NULL"
        rows = self._database().execute(sql + " ORDER BY source_id", parameters).fetchall()
        return "research-text-v1:" + _hash(json.dumps([list(row) for row in rows]))[:16]

    async def list_sources(self, principal: Principal, task_id: str | None = None) -> dict[str, Any]:
        principal.require("knowledge:read", task_id)
        return await asyncio.to_thread(self._list_sources, principal, task_id)

    def _list_sources(self, principal: Principal, task_id: str | None) -> dict[str, Any]:
        with self._lock:
            sql = "SELECT source_id,task_id,metadata,cleaning_report,created_at FROM sources WHERE tenant_id=? AND user_id=?"
            parameters: list[Any] = [principal.tenant_id, principal.user_id]
            if task_id is not None or principal.task_ids is not None:
                sql += " AND task_id IS ?"
                parameters.append(task_id)
            rows = (
                self._database().execute(sql + " ORDER BY created_at DESC LIMIT 1000", parameters).fetchall()
            )
            return {
                "sources": [
                    {
                        **dict(row),
                        "metadata": json.loads(row["metadata"]),
                        "cleaning_report": json.loads(row["cleaning_report"]),
                    }
                    for row in rows
                ],
                "trace_id": self._trace(
                    principal, task_id, {"operation": "knowledge.sources.list", "count": len(rows)}
                ),
            }

    async def delete_source(
        self, principal: Principal, source_id: str, task_id: str | None = None
    ) -> dict[str, Any]:
        principal.require("knowledge:write", task_id)
        return await asyncio.to_thread(self._delete_source, principal, source_id, task_id)

    def _delete_source(self, principal: Principal, source_id: str, task_id: str | None) -> dict[str, Any]:
        with self._lock:
            database = self._database()
            row = database.execute(
                "SELECT task_id FROM sources WHERE source_id=? AND tenant_id=? AND user_id=?",
                (source_id, principal.tenant_id, principal.user_id),
            ).fetchone()
            if row is None:
                raise KeyError("Source not found")
            principal.require("knowledge:write", row["task_id"])
            if task_id is not None and row["task_id"] != task_id:
                raise PermissionError("Source belongs to a different task")
            with database:
                database.execute(
                    "DELETE FROM research_fts WHERE chunk_id IN (SELECT chunk_id FROM research_chunks WHERE source_id=?)",
                    (source_id,),
                )
                database.execute("DELETE FROM sources WHERE source_id=?", (source_id,))
            return {
                "status": "deleted",
                "source_id": source_id,
                "trace_id": self._trace(
                    principal,
                    row["task_id"],
                    {"operation": "knowledge.source.delete", "source_id": source_id},
                ),
            }

    async def get_chunk(
        self, principal: Principal, chunk_id: str, task_id: str | None = None
    ) -> dict[str, Any]:
        principal.require("knowledge:read", task_id)
        return await asyncio.to_thread(self._get_chunk, principal, chunk_id, task_id)

    def _get_chunk(self, principal: Principal, chunk_id: str, task_id: str | None) -> dict[str, Any]:
        with self._lock:
            if chunk_id in self._records:
                record = self._records[chunk_id]
                # Resource reads are short and explicit, not full corpus exports.
                body = {
                    "chunk_id": chunk_id,
                    "text": record["text"][:600],
                    "source_id": record["source_sha256"],
                    "source_file": record["source_file"],
                    "source_line": record["source_line"],
                    "index_version": self._version,
                    "speaker": record["speaker_name"],
                    "is_fiction": True,
                    "truncated": len(record["text"]) > 600,
                }
            else:
                row = (
                    self._database()
                    .execute(
                        "SELECT c.*,s.task_id,s.metadata FROM research_chunks c JOIN sources s USING(source_id) WHERE c.chunk_id=? AND s.tenant_id=? AND s.user_id=?",
                        (chunk_id, principal.tenant_id, principal.user_id),
                    )
                    .fetchone()
                )
                if row is None:
                    raise KeyError("Knowledge chunk not found")
                principal.require("knowledge:read", row["task_id"])
                if task_id is not None and row["task_id"] not in {None, task_id}:
                    raise PermissionError("Knowledge chunk belongs to a different task")
                body = {
                    "chunk_id": chunk_id,
                    "text": row["text"],
                    "source_id": row["source_id"],
                    "parent_id": row["parent_id"],
                    "line_start": row["line_start"],
                    "line_end": row["line_end"],
                    "page": row["page"],
                    "clean_parent_char_start": row["parent_char_start"],
                    "clean_parent_char_end": row["parent_char_end"],
                    "metadata": json.loads(row["metadata"]),
                }
            return {
                **body,
                "trace_id": self._trace(
                    principal, task_id, {"operation": "knowledge.chunk.read", "chunk_id": chunk_id}
                ),
            }
