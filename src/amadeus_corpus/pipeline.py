"""End-to-end corpus analysis pipeline and durable outputs."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Iterable

from pydantic import ValidationError

from . import __version__
from .attribution import apply_overrides, attribute_speakers
from .models import CorpusManifest, CorpusSegment, SegmentKind, ValidationStatus
from .parser import parse_corpus
from .validation import validate_records


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as target:
            target.write(text)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
    )


def _write_jsonl(path: Path, payloads: Iterable[Any]) -> int:
    lines: list[str] = []
    for payload in payloads:
        if hasattr(payload, "model_dump"):
            payload = payload.model_dump(mode="json")
        lines.append(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    _atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))
    return len(lines)


def _minimal_utterance(record: CorpusSegment) -> dict[str, object]:
    return {
        "segment_id": record.segment_id,
        "source_line": record.source_line,
        "line_segment_index": record.line_segment_index,
        "kind": record.kind.value,
        "speaker_id": record.speaker_id,
        "speaker_name": record.speaker_name,
        "utterance": record.text,
        "confidence": record.speaker_confidence,
        "attribution_method": record.attribution_method,
        "attribution_model": record.attribution_model,
        "dialogue_mode": record.dialogue_mode,
        "attribution_reasons": [e.detail for e in record.evidence if e.evidence_type == "llm_paragraph_review"],
        "validation_status": record.validation_status.value,
    }


def _review_record(
    records: list[CorpusSegment], index: int, radius: int = 3
) -> dict[str, object]:
    record = records[index]
    context = []
    for neighbour in records[max(0, index - radius) : index + radius + 1]:
        context.append(
            {
                "segment_id": neighbour.segment_id,
                "source_line": neighbour.source_line,
                "kind": neighbour.kind.value,
                "speaker_id": neighbour.speaker_id,
                "speaker_name": neighbour.speaker_name,
                "text": neighbour.text,
                "is_target": neighbour.segment_id == record.segment_id,
            }
        )
    return {
        "target": _minimal_utterance(record),
        "candidates": [candidate.model_dump(mode="json") for candidate in record.candidates],
        "evidence": [item.model_dump(mode="json") for item in record.evidence],
        "issues": [issue.model_dump(mode="json") for issue in record.issues],
        "context": context,
    }


def validate_jsonl_artifact(path: Path) -> dict[str, object]:
    count = 0
    errors: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            count += 1
            try:
                CorpusSegment.model_validate_json(line)
            except ValidationError as exc:
                errors.append(
                    {
                        "line": line_number,
                        "errors": exc.errors(include_url=False),
                    }
                )
    return {"path": str(path), "record_count": count, "valid": not errors, "errors": errors}


def run_analysis(
    source_path: Path,
    output_dir: Path,
    override_path: Path | None = None,
) -> dict[str, object]:
    source_path = source_path.resolve()
    output_dir = output_dir.resolve()
    records = parse_corpus(source_path)
    records = attribute_speakers(records)
    records = apply_overrides(records, override_path.resolve() if override_path else None)
    return write_corpus_artifacts(records, source_path, output_dir)


def write_corpus_artifacts(
    records: list[CorpusSegment], source_path: Path, output_dir: Path,
) -> dict[str, object]:
    """Publish an already attributed corpus without rerunning heuristic attribution."""
    source_path, output_dir = source_path.resolve(), output_dir.resolve()
    validation = validate_records(records)
    if not validation["schema_valid"]:
        raise ValueError(f"Corpus validation failed: {validation['errors'][:5]}")

    output_dir.mkdir(parents=True, exist_ok=True)
    records_path = output_dir / "segments.jsonl"
    dialogues_path = output_dir / "dialogues.jsonl"
    utterances_path = output_dir / "utterances.jsonl"
    review_path = output_dir / "speaker_review.jsonl"
    invalid_path = output_dir / "invalid_records.jsonl"

    _write_jsonl(records_path, records)
    _write_jsonl(
        dialogues_path,
        (record for record in records if record.kind is SegmentKind.DIALOGUE),
    )
    _write_jsonl(utterances_path, (_minimal_utterance(record) for record in records))
    _write_jsonl(
        review_path,
        (
            _review_record(records, index)
            for index, record in enumerate(records)
            if record.kind is SegmentKind.DIALOGUE
            and record.validation_status is ValidationStatus.NEEDS_REVIEW
        ),
    )
    _write_jsonl(
        invalid_path,
        (
            record
            for record in records
            if record.validation_status is ValidationStatus.INVALID
        ),
    )

    artifact_validation = validate_jsonl_artifact(records_path)
    validation["jsonl_artifact"] = artifact_validation
    validation["schema_valid"] = bool(validation["schema_valid"]) and bool(
        artifact_validation["valid"]
    )
    _write_json(output_dir / "validation_report.json", validation)
    _write_json(output_dir / "corpus_segment.schema.json", CorpusSegment.model_json_schema())

    statuses = Counter(record.validation_status.value for record in records)
    kinds = Counter(record.kind.value for record in records)
    manifest = CorpusManifest(
        source_file=source_path.name,
        source_sha256=records[0].source_sha256 if records else "0" * 64,
        source_bytes=source_path.stat().st_size,
        encoding="utf-8-sig",
        total_source_lines=len(source_path.read_text(encoding="utf-8-sig").splitlines()),
        generated_at=datetime.now(timezone.utc).isoformat(),
        pipeline_version=__version__,
        segment_count=len(records),
        dialogue_count=kinds[SegmentKind.DIALOGUE.value],
        narration_count=kinds[SegmentKind.NARRATION.value],
        valid_count=statuses[ValidationStatus.VALID.value],
        needs_review_count=statuses[ValidationStatus.NEEDS_REVIEW.value],
        invalid_count=statuses[ValidationStatus.INVALID.value],
    )
    _write_json(output_dir / "manifest.json", manifest.model_dump(mode="json"))
    return {
        "output_dir": str(output_dir),
        "manifest": manifest.model_dump(mode="json"),
        "validation": validation,
    }


def validate_existing_artifact(path: Path) -> dict[str, object]:
    records: list[CorpusSegment] = []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            if line.strip():
                records.append(CorpusSegment.model_validate_json(line))
    report = validate_records(records)
    report["jsonl_artifact"] = validate_jsonl_artifact(path)
    return report
