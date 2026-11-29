"""Evaluation helpers for manually reviewed speaker labels."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from typing import Any

from .models import CorpusSegment, SegmentKind
from .roster import UNKNOWN_SPEAKER_ID


def evaluate_speakers(input_path: Path, gold_path: Path) -> dict[str, Any]:
    predictions: dict[int, CorpusSegment] = {}
    with input_path.open("r", encoding="utf-8") as source:
        for line in source:
            if not line.strip():
                continue
            record = CorpusSegment.model_validate_json(line)
            if record.kind is SegmentKind.DIALOGUE:
                if record.source_line in predictions:
                    raise ValueError(
                        f"Gold evaluation requires one dialogue per source line; duplicate line {record.source_line}"
                    )
                predictions[record.source_line] = record

    gold: dict[int, str] = {}
    with gold_path.open("r", encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            payload = json.loads(line)
            source_line = int(payload["source_line"])
            if source_line in gold:
                raise ValueError(f"Duplicate gold source_line at {gold_path}:{line_number}")
            gold[source_line] = str(payload["speaker_id"])

    missing = sorted(set(gold) - set(predictions))
    if missing:
        raise ValueError(f"Gold lines not present in predictions: {missing[:10]}")

    assigned = 0
    correct = 0
    high_confidence = 0
    high_correct = 0
    confusion: Counter[str] = Counter()
    errors: list[dict[str, object]] = []
    for source_line, expected in gold.items():
        prediction = predictions[source_line]
        is_assigned = prediction.speaker_id != UNKNOWN_SPEAKER_ID
        is_correct = prediction.speaker_id == expected
        if is_assigned:
            assigned += 1
            correct += int(is_correct)
            if not is_correct:
                confusion[f"{expected}->{prediction.speaker_id}"] += 1
        if is_assigned and prediction.speaker_confidence >= 0.82:
            high_confidence += 1
            high_correct += int(is_correct)
        if not is_correct:
            errors.append(
                {
                    "source_line": source_line,
                    "expected": expected,
                    "predicted": prediction.speaker_id,
                    "confidence": prediction.speaker_confidence,
                    "text": prediction.text,
                    "top_candidates": [
                        candidate.model_dump(mode="json")
                        for candidate in prediction.candidates[:3]
                    ],
                }
            )

    count = len(gold)
    return {
        "gold_count": count,
        "assigned_count": assigned,
        "assigned_coverage": round(assigned / count, 6) if count else 0.0,
        "assigned_precision": round(correct / assigned, 6) if assigned else 0.0,
        "end_to_end_accuracy": round(correct / count, 6) if count else 0.0,
        "high_confidence_count": high_confidence,
        "high_confidence_coverage": round(high_confidence / count, 6) if count else 0.0,
        "high_confidence_precision": round(high_correct / high_confidence, 6)
        if high_confidence
        else 0.0,
        "confusion": dict(confusion.most_common()),
        "errors": errors,
    }

