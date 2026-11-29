"""Validate a batch snapshot against its source, then publish a separate corpus."""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from .llm_resolver import (
    DEFAULT_ARK_BASE_URL, SYSTEM_INSTRUCTIONS, ArkChatReviewClient,
    ParagraphReviewResult, _load_records, _validate_result,
    aggregate_paragraphs, build_paragraph_prompt,
)
from .models import AttributionEvidence, CorpusSegment, SegmentKind, ValidationStatus
from .parser import parse_corpus
from .pipeline import _write_json, _write_jsonl, write_corpus_artifacts
from .roster import DISPLAY_NAME_BY_ID
from .validation import validate_records


def finalize_batch(input_path: Path, source_path: Path, database: Path,
                   output_dir: Path, run_id: str | None = None,
                   endpoint: str = DEFAULT_ARK_BASE_URL,
                   min_confidence: float = 0.82) -> dict:
    if not 0 <= min_confidence <= 1:
        raise ValueError("min_confidence must be between 0 and 1")
    if output_dir.exists():
        raise ValueError("Output directory already exists; choose a new version directory")
    records = _load_records(input_path)
    if not validate_records(records)["schema_valid"]:
        raise ValueError("Input corpus is not structurally valid")
    original = parse_corpus(source_path)
    if [(r.segment_id, r.text, r.source_sha256) for r in records] != [
        (r.segment_id, r.text, r.source_sha256) for r in original
    ]:
        raise ValueError("Input corpus no longer matches source file")
    paragraphs = aggregate_paragraphs(records)
    targets = {p.paragraph_id: i for i, p in enumerate(paragraphs) if any(
        s.kind is SegmentKind.DIALOGUE and s.speaker_id == "unknown"
        and s.validation_status is ValidationStatus.NEEDS_REVIEW for s in p.segments)}
    # A single read transaction gives a consistent snapshot even if the GUI is open.
    db = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        db.execute("BEGIN")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Checkpoint database is corrupt")
        runs = [r[0] for r in db.execute("SELECT DISTINCT run_id FROM results")]
        if run_id is None:
            if len(runs) != 1:
                raise ValueError("Specify run_id when checkpoint contains multiple runs")
            run_id = runs[0]
        rows = list(db.execute("SELECT paragraph_id,payload FROM results WHERE run_id=? ORDER BY paragraph_id", (run_id,)))
    finally:
        db.close()
    if {pid for pid, _ in rows} != set(targets):
        raise ValueError("Checkpoint must cover exactly all unclassified target paragraphs")

    overrides, unresolved, by_segment = [], [], {}
    confidences, speakers, modes = Counter(), Counter(), Counter()
    total_usage = Counter()
    digest = hashlib.sha256()
    models = set()
    baseline_hash = hashlib.sha256(input_path.read_bytes()).hexdigest()
    for pid, raw in rows:
        digest.update((pid + "\n" + raw + "\n").encode())
        data = json.loads(raw)
        if data["status"] != "completed":
            raise ValueError(f"Incomplete/failed checkpoint: {pid}")
        model = data["model"]
        models.add(model)
        expected_run = hashlib.sha256((baseline_hash + model + endpoint + SYSTEM_INSTRUCTIONS
                          + "paragraph-gui-v1-context10").encode()).hexdigest()
        if expected_run != run_id:
            raise ValueError("Checkpoint input/model/endpoint/prompt fingerprint mismatch")
        p = paragraphs[targets[pid]]
        result = ParagraphReviewResult.model_validate(data["result"])
        assignment = _validate_result(result, p)
        if data["paragraph_id"] != pid or data["source_line"] != p.source_line or data["text"] != p.text:
            raise ValueError(f"Checkpoint text or provenance mismatch: {pid}")
        if data["speaker_id"] != assignment.speaker_id:
            raise ValueError(f"Checkpoint speaker mismatch: {pid}")
        if data["request"] != json.loads(build_paragraph_prompt(paragraphs, targets[pid], 10)):
            raise ValueError(f"Checkpoint context mismatch: {pid}")
        raw_result = ParagraphReviewResult.model_validate_json(
            ArkChatReviewClient._extract_content(data["raw_response"]))
        if raw_result != result:
            raise ValueError(f"Original model output differs from saved attribution: {pid}")
        expected_segments = {s.segment_id: s for s in p.segments if s.kind is SegmentKind.DIALOGUE
            and s.speaker_id == "unknown" and s.validation_status is ValidationStatus.NEEDS_REVIEW}
        stored = data["segment_overrides"]
        if len(stored) != len(expected_segments) or {s["segment_id"] for s in stored} != set(expected_segments):
            raise ValueError(f"Wrong segment IDs in checkpoint: {pid}")
        for item in stored:
            segment = expected_segments[item["segment_id"]]
            if (item["text"] != segment.text or item["speaker_id"] != assignment.speaker_id
                or item["confidence"] != assignment.confidence or item["reason"] != assignment.reason
                or item["dialogue_mode"] != assignment.dialogue_mode.value):
                raise ValueError(f"Contradictory segment override: {segment.segment_id}")
            accepted = assignment.speaker_id != "unknown" and assignment.confidence >= min_confidence
            update = dict(speaker_id=assignment.speaker_id,
                speaker_name=DISPLAY_NAME_BY_ID[assignment.speaker_id],
                speaker_confidence=assignment.confidence,
                attribution_method=f"llm_paragraph_review:{model}", attribution_model=model,
                dialogue_mode=assignment.dialogue_mode.value,
                evidence=[*segment.evidence, AttributionEvidence(evidence_type="llm_paragraph_review",
                    detail=assignment.reason, weight=assignment.confidence)],
                validation_status=ValidationStatus.VALID if accepted else ValidationStatus.NEEDS_REVIEW)
            by_segment[segment.segment_id] = CorpusSegment.model_validate({**segment.model_dump(), **update})
            readable = dict(**item, source_line=p.source_line, paragraph_id=pid,
                speaker_name=DISPLAY_NAME_BY_ID[assignment.speaker_id], model=model,
                eligible_for_index=accepted)
            overrides.append(readable)
            if not accepted:
                unresolved.append(readable)
        confidences[str(assignment.confidence)] += 1
        speakers[assignment.speaker_id] += 1
        modes[assignment.dialogue_mode.value] += 1
        usage = data["raw_response"].get("usage", {})
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, int):
                total_usage[key] += value
        cached = usage.get("prompt_tokens_details", {}).get("cached_tokens")
        if isinstance(cached, int):
            total_usage["cached_tokens"] += cached
    merged = [by_segment.get(r.segment_id, r) for r in records]
    # All IDs/text/order are retained; only targeted attribution metadata can change.
    assert [(r.segment_id, r.text) for r in records] == [(r.segment_id, r.text) for r in merged]
    publication = write_corpus_artifacts(merged, source_path, output_dir)
    report = dict(generated_at=datetime.now(timezone.utc).isoformat(), run_id=run_id,
        source_database=str(database.resolve()), checkpoint_snapshot_sha256=digest.hexdigest(),
        baseline_sha256=baseline_hash, models=sorted(models), min_confidence=min_confidence,
        completed_paragraphs=len(rows), merged_segments=len(by_segment),
        llm_known=sum(n for s,n in speakers.items() if s != "unknown"),
        llm_unknown=speakers["unknown"], llm_high_confidence=len(overrides)-len(unresolved),
        needs_review=len(unresolved), confidence_counts=dict(confidences),
        speaker_counts=dict(speakers), dialogue_mode_counts=dict(modes),
        reported_api_usage=dict(total_usage), validation=publication["validation"],
        note="User spot-check accepted; confidence is model self-report, not measured accuracy.")
    _write_jsonl(output_dir / "llm_speaker_overrides.jsonl", overrides)
    _write_jsonl(output_dir / "llm_unresolved.jsonl", unresolved)
    _write_json(output_dir / "batch_import_report.json", report)
    return report
