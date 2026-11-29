"""Whole-corpus validation beyond individual Pydantic records."""

from __future__ import annotations

from collections import Counter
from typing import Any

from .models import CorpusSegment, SegmentKind, ValidationStatus
from .roster import (
    NARRATOR_SPEAKER_ID,
    SPEAKER_BY_ID,
    UNKNOWN_SPEAKER_ID,
)


def validate_records(records: list[CorpusSegment]) -> dict[str, Any]:
    errors: list[dict[str, object]] = []
    ids: set[str] = set()
    ordinals: set[int] = set()
    source_hashes: set[str] = set()
    speaker_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    kind_counts: Counter[str] = Counter()
    issue_counts: Counter[str] = Counter()

    for record in records:
        if record.segment_id in ids:
            errors.append(
                {"code": "duplicate_segment_id", "segment_id": record.segment_id}
            )
        ids.add(record.segment_id)
        if record.ordinal in ordinals:
            errors.append({"code": "duplicate_ordinal", "ordinal": record.ordinal})
        ordinals.add(record.ordinal)
        source_hashes.add(record.source_sha256)
        speaker_counts[record.speaker_id] += 1
        status_counts[record.validation_status.value] += 1
        kind_counts[record.kind.value] += 1
        issue_counts.update(issue.code for issue in record.issues)

        if record.char_end < record.char_start:
            errors.append(
                {
                    "code": "invalid_character_span",
                    "segment_id": record.segment_id,
                }
            )
        allowed_speakers = {
            *SPEAKER_BY_ID,
            UNKNOWN_SPEAKER_ID,
            NARRATOR_SPEAKER_ID,
        }
        if record.speaker_id not in allowed_speakers:
            errors.append(
                {
                    "code": "unknown_speaker_id",
                    "segment_id": record.segment_id,
                    "speaker_id": record.speaker_id,
                }
            )
        if record.kind is SegmentKind.NARRATION and record.speaker_id != NARRATOR_SPEAKER_ID:
            errors.append(
                {
                    "code": "narration_wrong_speaker",
                    "segment_id": record.segment_id,
                }
            )
        if (
            record.validation_status is ValidationStatus.VALID
            and record.kind is SegmentKind.DIALOGUE
            and record.speaker_id == UNKNOWN_SPEAKER_ID
        ):
            errors.append(
                {
                    "code": "valid_dialogue_has_unknown_speaker",
                    "segment_id": record.segment_id,
                }
            )
        if not record.text and record.validation_status is not ValidationStatus.INVALID:
            errors.append(
                {"code": "empty_non_invalid_text", "segment_id": record.segment_id}
            )

    if ordinals and ordinals != set(range(1, len(records) + 1)):
        errors.append({"code": "ordinals_not_contiguous"})
    if len(source_hashes) > 1:
        errors.append({"code": "multiple_source_hashes", "count": len(source_hashes)})

    dialogue_count = kind_counts[SegmentKind.DIALOGUE.value]
    known_dialogues = sum(
        count
        for speaker_id, count in speaker_counts.items()
        if speaker_id not in {UNKNOWN_SPEAKER_ID, NARRATOR_SPEAKER_ID}
    )
    valid_dialogues = sum(
        1
        for record in records
        if record.kind is SegmentKind.DIALOGUE
        and record.validation_status is ValidationStatus.VALID
    )
    return {
        "schema_valid": not errors,
        "record_count": len(records),
        "source_hashes": sorted(source_hashes),
        "kind_counts": dict(sorted(kind_counts.items())),
        "status_counts": dict(sorted(status_counts.items())),
        "speaker_counts": dict(
            sorted(speaker_counts.items(), key=lambda item: (-item[1], item[0]))
        ),
        "issue_counts": dict(
            sorted(issue_counts.items(), key=lambda item: (-item[1], item[0]))
        ),
        "dialogue_attribution": {
            "dialogue_count": dialogue_count,
            "assigned_count": known_dialogues,
            "valid_high_confidence_count": valid_dialogues,
            "assigned_rate": round(known_dialogues / dialogue_count, 6)
            if dialogue_count
            else 0.0,
            "high_confidence_rate": round(valid_dialogues / dialogue_count, 6)
            if dialogue_count
            else 0.0,
        },
        "errors": errors,
    }
