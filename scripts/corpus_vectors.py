"""Export reusable numerical vectors or install them with a locally supplied corpus."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import tempfile
import uuid

from qdrant_client import QdrantClient, models

from amadeus.config import load_settings
from amadeus_corpus.models import CorpusSegment, ValidationStatus
from amadeus_corpus.parser import parse_corpus
from amadeus_corpus.roster import DISPLAY_NAME_BY_ID
from amadeus_corpus.vector_store import (
    DENSE_MODEL_NAME, SPARSE_MODEL_NAME, _load_records, _manifest_path, eligible_records,
    point_payload, retrieval_document,
)


FORMAT = "amadeus-corpus-vectors-v1"
ATTRIBUTION = ("speaker_id", "speaker_confidence", "dialogue_mode")
DENSE = struct.Struct("<512f")


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def export_vectors(manifest_path: Path, output: Path) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    settings = load_settings()
    storage = settings.path(manifest["storage_path"])
    header = {
        "format": FORMAT,
        **{key: manifest[key] for key in (
            "collection", "source_sha256", "input_sha256", "selected_records",
            "dense_model", "dense_dimension", "sparse_model", "min_confidence",
        )},
    }
    validate_header(header)
    if output.exists():
        raise ValueError("Output archive already exists")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        staging = Path(directory)
        snapshot = staging / "qdrant"
        snapshot.mkdir()
        shutil.copyfile(storage / "meta.json", snapshot / "meta.json")
        for source in storage.glob("collection/*/storage.sqlite"):
            target = snapshot / source.relative_to(storage)
            target.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as reader:
                with sqlite3.connect(target) as writer:
                    reader.backup(writer)
        client = QdrantClient(path=str(snapshot))
        packed = staging / "vectors.jsonl.gz"
        try:
            with gzip.open(packed, "wt", encoding="utf-8", newline="\n", compresslevel=3) as file:
                write_row(file, header)
                offset, count = None, 0
                while True:
                    points, offset = client.scroll(
                        header["collection"], limit=512, offset=offset,
                        with_vectors=True, with_payload=list(ATTRIBUTION),
                    )
                    for point in points:
                        sparse = point.vector["sparse"]
                        write_row(file, {
                            "id": uuid.UUID(str(point.id)).hex,
                            "dense_f32": base64.b64encode(DENSE.pack(*point.vector["dense"])).decode("ascii"),
                            "indices": sparse.indices, "values": sparse.values,
                            "speaker": {key: point.payload.get(key) for key in ATTRIBUTION},
                        })
                    count += len(points)
                    if offset is None:
                        break
                if count != header["selected_records"]:
                    raise ValueError("Source collection count does not match its manifest")
        finally:
            client.close()
        packed.rename(output)


def write_row(file, value: dict) -> None:
    file.write(json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n")


def validate_header(header: dict) -> None:
    if (
        header["format"] != FORMAT
        or header["dense_model"] != DENSE_MODEL_NAME or header["sparse_model"] != SPARSE_MODEL_NAME
        or header["dense_dimension"] != 512 or not 0 < header["selected_records"] <= 100_000
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", header["collection"])
        or not 0.0 <= header["min_confidence"] <= 1.0
    ):
        raise ValueError("Incompatible vector archive")


def restore_record(record: CorpusSegment, speaker: dict, confidence: float) -> CorpusSegment:
    values = record.model_dump()
    values.update({key: speaker[key] for key in ATTRIBUTION})
    values.update(
        speaker_name=DISPLAY_NAME_BY_ID[values["speaker_id"]],
        attribution_method="published_vector_metadata", validation_status=ValidationStatus.VALID,
    )
    result = CorpusSegment.model_validate(values)
    if not eligible_records([result], confidence):
        raise ValueError("Restored corpus segment is not eligible for indexing")
    return result


def install_vectors(archive: Path, storage: Path, source: Path | None, segments: Path | None) -> Path:
    settings = load_settings()
    data = settings.path("data")
    storage = storage.resolve()
    if not storage.is_relative_to(data) or storage == data:
        raise ValueError("Choose a new index directory under the project's data/")
    if storage.exists():
        raise ValueError("Index directory already exists")
    data.mkdir(exist_ok=True)
    storage.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(archive, "rt", encoding="utf-8") as file:
        header = json.loads(file.readline(64_000))
        validate_header(header)
        target_manifest = _manifest_path(storage, header["collection"])
        if target_manifest.exists():
            raise ValueError("Index manifest already exists")
        confidence = header["min_confidence"]
        if source is not None:
            if sha256(source) not in header["source_sha256"]:
                raise ValueError("Source text SHA-256 differs from the precomputed corpus; build a local index instead")
            records = parse_corpus(source)
        else:
            if sha256(segments) != header["input_sha256"]:
                raise ValueError("Annotated segments SHA-256 differs from the precomputed corpus")
            records = eligible_records(_load_records(segments), confidence)
        remaining = {record.segment_id: record for record in records}
        count = header["selected_records"]
        with tempfile.TemporaryDirectory(dir=storage.parent) as directory:
            staged = Path(directory) / "index"
            staged.mkdir()
            corpus = staged / "segments.jsonl"
            client = QdrantClient(path=str(staged / "qdrant"))
            collection = header["collection"]
            try:
                client.create_collection(
                    collection,
                    vectors_config={"dense": models.VectorParams(size=512, distance=models.Distance.COSINE)},
                    sparse_vectors_config={"sparse": models.SparseVectorParams(modifier=models.Modifier.IDF)},
                )
                with corpus.open("w", encoding="utf-8", newline="\n") as output:
                    batch = []
                    for i in range(count):
                        row = json.loads(file.readline(1_000_000))
                        record = remaining.pop(row["id"])
                        if source is not None:
                            record = restore_record(record, row["speaker"], confidence)
                        dense = list(DENSE.unpack(base64.b64decode(row["dense_f32"], validate=True)))
                        values = row["values"]
                        if not all(map(math.isfinite, dense + values)):
                            raise ValueError("Invalid numeric vector data")
                        output.write(record.model_dump_json() + "\n")
                        batch.append(models.PointStruct(
                            id=str(uuid.UUID(hex=record.segment_id)),
                            vector={"dense": dense, "sparse": models.SparseVector(indices=row["indices"], values=values)},
                            payload=point_payload(record, retrieval_document(record)),
                        ))
                        if len(batch) == 256 or i == count - 1:
                            client.upsert(collection, batch)
                            batch.clear()
                if file.read(1) or client.count(collection, exact=True).count != count or (segments and remaining):
                    raise ValueError("Incomplete or inconsistent vector archive")
            finally:
                client.close()
            manifest = {
                **{key: value for key, value in header.items() if key != "format"},
                "schema_version": "1.0", "storage_path": (storage / "qdrant").relative_to(settings.root).as_posix(),
                "input_path": (storage / corpus.name).relative_to(settings.root).as_posix(),
                "input_sha256": sha256(corpus), "indexed_points": count, "collection_points_count": count,
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }
            staged.rename(storage)
            with target_manifest.open("x", encoding="utf-8") as output:
                json.dump(manifest, output, ensure_ascii=False, indent=2)
    return target_manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export")
    export.add_argument("manifest", type=Path)
    export.add_argument("archive", type=Path)
    install = commands.add_parser("install")
    install.add_argument("archive", type=Path)
    install.add_argument("--storage", type=Path, default=Path("data/steins-gate-index"))
    install.add_argument("--sha256", required=True)
    corpora = install.add_mutually_exclusive_group(required=True)
    corpora.add_argument("--source", type=Path, help="Original UTF-8 text with the SHA-256 listed in the archive")
    corpora.add_argument("--segments", type=Path, help="Matching annotated segments.jsonl")
    args = parser.parse_args()
    if args.command == "export":
        export_vectors(args.manifest, args.archive.resolve())
        print(sha256(args.archive))
    else:
        if sha256(args.archive) != args.sha256.lower():
            parser.error("Vector archive SHA-256 mismatch")
        print(install_vectors(args.archive, args.storage, args.source, args.segments))


if __name__ == "__main__":
    main()
