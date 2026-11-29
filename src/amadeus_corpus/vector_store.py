"""Local Qdrant hybrid vector store for validated corpus segments."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Iterable
from typing import Callable
import uuid

from .models import CorpusSegment, SegmentKind, ValidationStatus


DENSE_MODEL_NAME = "BAAI/bge-small-zh-v1.5"
SPARSE_MODEL_NAME = "Qdrant/bm25"
DENSE_VECTOR_NAME = "dense"
SPARSE_VECTOR_NAME = "sparse"


def _dependency_error(exc: ImportError) -> RuntimeError:
    return RuntimeError(
        "Vector dependencies are not installed. Run: "
        'python -m pip install --editable ".[vector]"'
    )


def _load_records(path: Path) -> list[CorpusSegment]:
    records: list[CorpusSegment] = []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            if line.strip():
                records.append(CorpusSegment.model_validate_json(line))
    return records


def eligible_records(
    records: Iterable[CorpusSegment], min_confidence: float
) -> list[CorpusSegment]:
    result: list[CorpusSegment] = []
    for record in records:
        if record.validation_status is not ValidationStatus.VALID or not record.text:
            continue
        if (
            record.kind is SegmentKind.DIALOGUE
            and record.speaker_confidence < min_confidence
        ):
            continue
        result.append(record)
    return result


def retrieval_document(record: CorpusSegment) -> str:
    if record.kind is SegmentKind.DIALOGUE:
        return f"角色：{record.speaker_name}\n台词：{record.text}"
    return f"冈部伦太郎视角旁白：{record.text}"


def _point_id(segment_id: str) -> str:
    return str(uuid.UUID(hex=segment_id))


def _manifest_path(storage_path: Path, collection_name: str) -> Path:
    safe_collection = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in collection_name
    )
    return storage_path.parent / f"{storage_path.name}.{safe_collection}.manifest.json"


def _model_cache_dir() -> str:
    from amadeus.retrieval.providers import model_cache_dir

    return str(model_cache_dir())


def build_vector_store(
    input_path: Path,
    storage_path: Path,
    collection_name: str,
    min_confidence: float = 0.82,
    batch_size: int = 128,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, object]:
    if not 0.0 <= min_confidence <= 1.0:
        raise ValueError("min_confidence must be between 0 and 1")
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    try:
        from fastembed import SparseTextEmbedding, TextEmbedding
        from qdrant_client import QdrantClient, models
    except ImportError as exc:  # pragma: no cover - depends on optional install
        raise _dependency_error(exc) from exc

    input_path = input_path.resolve()
    storage_path = storage_path.resolve()
    storage_path.parent.mkdir(parents=True, exist_ok=True)
    records = _load_records(input_path)
    selected = eligible_records(records, min_confidence)
    if not selected:
        raise ValueError("No validated records are eligible for vector indexing")

    dense_model = TextEmbedding(model_name=DENSE_MODEL_NAME, cache_dir=_model_cache_dir())
    sparse_model = SparseTextEmbedding(model_name=SPARSE_MODEL_NAME, cache_dir=_model_cache_dir())
    first_vector = next(iter(dense_model.embed([retrieval_document(selected[0])])))
    vector_size = len(first_vector)
    client = QdrantClient(path=str(storage_path))
    manifest_path = _manifest_path(storage_path, collection_name)
    input_hash = hashlib.sha256(input_path.read_bytes()).hexdigest()
    source_hashes = sorted({record.source_sha256 for record in selected})

    if client.collection_exists(collection_name):
        if not manifest_path.exists():
            client.close()
            raise RuntimeError(
                "Collection already exists without an Amadeus manifest; refusing to overwrite"
            )
        old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected = {
            "input_sha256": input_hash,
            "dense_model": DENSE_MODEL_NAME,
            "sparse_model": SPARSE_MODEL_NAME,
            "min_confidence": min_confidence,
        }
        mismatches = {
            key: (old_manifest.get(key), value)
            for key, value in expected.items()
            if old_manifest.get(key) != value
        }
        if mismatches:
            client.close()
            raise RuntimeError(
                f"Existing collection configuration differs; use a new collection/path: {mismatches}"
            )
    else:
        client.create_collection(
            collection_name=collection_name,
            vectors_config={
                DENSE_VECTOR_NAME: models.VectorParams(
                    size=vector_size, distance=models.Distance.COSINE
                )
            },
            sparse_vectors_config={
                SPARSE_VECTOR_NAME: models.SparseVectorParams(
                    modifier=models.Modifier.IDF
                )
            },
        )

    indexed = 0
    for start in range(0, len(selected), batch_size):
        batch = selected[start : start + batch_size]
        documents = [retrieval_document(record) for record in batch]
        dense_vectors = list(dense_model.embed(documents))
        sparse_vectors = list(sparse_model.embed(documents))
        points = []
        for record, document, dense, sparse in zip(
            batch, documents, dense_vectors, sparse_vectors, strict=True
        ):
            points.append(
                models.PointStruct(
                    id=_point_id(record.segment_id),
                    vector={
                        DENSE_VECTOR_NAME: dense.tolist(),
                        SPARSE_VECTOR_NAME: models.SparseVector(
                            indices=sparse.indices.tolist(),
                            values=sparse.values.tolist(),
                        ),
                    },
                    payload={
                        "segment_id": record.segment_id,
                        "source_file": record.source_file,
                        "source_sha256": record.source_sha256,
                        "source_line": record.source_line,
                        "line_segment_index": record.line_segment_index,
                        "kind": record.kind.value,
                        "speaker_id": record.speaker_id,
                        "speaker_name": record.speaker_name,
                        "speaker_confidence": record.speaker_confidence,
                        "dialogue_mode": record.dialogue_mode,
                        "attribution_model": record.attribution_model,
                        "attribution_method": record.attribution_method,
                        "text": record.text,
                        "document": document,
                        "validation_status": record.validation_status.value,
                    },
                )
            )
        client.upsert(collection_name=collection_name, points=points, wait=True)
        indexed += len(points)
        if progress:
            progress(indexed, len(selected))

    collection = client.get_collection(collection_name)
    points_count = collection.points_count
    client.close()
    manifest = {
        "schema_version": "1.0",
        "collection": collection_name,
        "storage_path": str(storage_path),
        "input_path": str(input_path),
        "input_sha256": input_hash,
        "source_sha256": source_hashes,
        "dense_model": DENSE_MODEL_NAME,
        "dense_dimension": vector_size,
        "sparse_model": SPARSE_MODEL_NAME,
        "fusion": "rrf",
        "min_confidence": min_confidence,
        "selected_records": len(selected),
        "dialogue_records": sum(
            record.kind is SegmentKind.DIALOGUE for record in selected
        ),
        "narration_records": sum(
            record.kind is SegmentKind.NARRATION for record in selected
        ),
        "excluded_records": len(records) - len(selected),
        "indexed_points": indexed,
        "collection_points_count": points_count,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {**manifest, "manifest_path": str(manifest_path)}


def hybrid_search(
    query: str,
    storage_path: Path,
    collection_name: str,
    limit: int = 8,
    speaker_id: str | None = None,
) -> dict[str, object]:
    if not query.strip():
        raise ValueError("query must not be empty")
    if limit <= 0 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    try:
        from fastembed import SparseTextEmbedding, TextEmbedding
        from qdrant_client import QdrantClient, models
    except ImportError as exc:  # pragma: no cover - depends on optional install
        raise _dependency_error(exc) from exc

    dense_model = TextEmbedding(model_name=DENSE_MODEL_NAME, cache_dir=_model_cache_dir(), local_files_only=True)
    sparse_model = SparseTextEmbedding(model_name=SPARSE_MODEL_NAME, cache_dir=_model_cache_dir(), local_files_only=True)
    dense = next(iter(dense_model.query_embed([query])))
    sparse = next(iter(sparse_model.query_embed([query])))
    query_filter = None
    if speaker_id:
        query_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="speaker_id", match=models.MatchValue(value=speaker_id)
                )
            ]
        )
    client = QdrantClient(path=str(storage_path.resolve()))
    response = client.query_points(
        collection_name=collection_name,
        prefetch=[
            models.Prefetch(
                query=models.SparseVector(
                    indices=sparse.indices.tolist(), values=sparse.values.tolist()
                ),
                using=SPARSE_VECTOR_NAME,
                limit=max(limit * 4, 20),
                filter=query_filter,
            ),
            models.Prefetch(
                query=dense.tolist(),
                using=DENSE_VECTOR_NAME,
                limit=max(limit * 4, 20),
                filter=query_filter,
            ),
        ],
        query=models.RrfQuery(rrf=models.Rrf()),
        query_filter=query_filter,
        limit=limit,
        with_payload=True,
    )
    results = [
        {"score": point.score, "point_id": str(point.id), **(point.payload or {})}
        for point in response.points
    ]
    client.close()
    return {
        "query": query,
        "collection": collection_name,
        "speaker_id": speaker_id,
        "result_count": len(results),
        "results": results,
    }
