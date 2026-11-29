"""Loss-aware parser for the merged Chinese visual-novel text."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Iterable

from .models import (
    CorpusIssue,
    CorpusSegment,
    IssueSeverity,
    SegmentKind,
    ValidationStatus,
)
from .roster import DISPLAY_NAME_BY_ID, NARRATOR_SPEAKER_ID, UNKNOWN_SPEAKER_ID


SCRIPT_MARKER_RE = re.compile(r"\s*\[text\d+\]\s*", re.IGNORECASE)
NARRATION_SENTENCE_RE = re.compile(r".*?(?:[。！？!?]+(?:[”’\"]+)?|$)", re.DOTALL)
WHITESPACE_RE = re.compile(r"[\t\u3000 ]+")


@dataclass(slots=True)
class RawPiece:
    kind: SegmentKind
    text: str
    raw_text: str
    char_start: int
    char_end: int
    issues: list[CorpusIssue]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _issue(code: str, severity: IssueSeverity, message: str) -> CorpusIssue:
    return CorpusIssue(code=code, severity=severity, message=message)


def _normalise_text(text: str, kind: SegmentKind) -> tuple[str, list[CorpusIssue]]:
    issues: list[CorpusIssue] = []
    normalised = text.replace("\ufeff", "")
    if kind is SegmentKind.NARRATION and normalised.startswith("?"):
        normalised = normalised[1:]
        issues.append(
            _issue(
                "stray_question_prefix",
                IssueSeverity.WARNING,
                "Removed a source-format question-mark prefix from narration.",
            )
        )
    if SCRIPT_MARKER_RE.search(normalised):
        normalised = SCRIPT_MARKER_RE.sub(" ", normalised)
        issues.append(
            _issue(
                "script_marker_removed",
                IssueSeverity.INFO,
                "Removed a [textNNNNN] script marker.",
            )
        )
    normalised = WHITESPACE_RE.sub(" ", normalised).strip()
    return normalised, issues


def _split_narration(piece: RawPiece) -> list[RawPiece]:
    text, normalisation_issues = _normalise_text(piece.text, SegmentKind.NARRATION)
    if not text:
        return []

    sentences: list[RawPiece] = []
    search_from = 0
    for match in NARRATION_SENTENCE_RE.finditer(text):
        sentence = match.group(0).strip()
        if not sentence:
            continue
        relative_start = text.find(sentence, search_from)
        if relative_start < 0:
            relative_start = search_from
        relative_end = relative_start + len(sentence)
        search_from = relative_end
        sentences.append(
            RawPiece(
                kind=SegmentKind.NARRATION,
                text=sentence,
                raw_text=piece.raw_text,
                char_start=piece.char_start + relative_start,
                char_end=piece.char_start + relative_end,
                issues=[*piece.issues, *normalisation_issues],
            )
        )
    return sentences


def split_source_line(line: str) -> list[RawPiece]:
    """Split one source line into dialogue and sentence-level narration pieces."""

    pieces: list[RawPiece] = []
    cursor = 0
    while cursor < len(line):
        opening = line.find("「", cursor)
        if opening < 0:
            tail = line[cursor:]
            if tail.strip():
                narration_issues: list[CorpusIssue] = []
                if "」" in tail:
                    narration_issues.append(
                        _issue(
                            "unexpected_closing_quote",
                            IssueSeverity.ERROR,
                            "Narration contains a closing corner quote without an opening quote.",
                        )
                    )
                pieces.extend(
                    _split_narration(
                        RawPiece(
                            SegmentKind.NARRATION,
                            tail,
                            tail,
                            cursor,
                            len(line),
                            narration_issues,
                        )
                    )
                )
            break

        prefix = line[cursor:opening]
        if prefix.strip():
            pieces.extend(
                _split_narration(
                    RawPiece(
                        SegmentKind.NARRATION,
                        prefix,
                        prefix,
                        cursor,
                        opening,
                        [],
                    )
                )
            )

        closing = line.find("」", opening + 1)
        dialogue_issues: list[CorpusIssue] = []
        if closing < 0:
            raw_dialogue = line[opening:]
            dialogue_text = line[opening + 1 :]
            dialogue_issues.append(
                _issue(
                    "unclosed_dialogue_quote",
                    IssueSeverity.ERROR,
                    "Dialogue starts with 「 but has no closing 」 on the same source line.",
                )
            )
            end = len(line)
            cursor = len(line)
        else:
            raw_dialogue = line[opening : closing + 1]
            dialogue_text = line[opening + 1 : closing]
            end = closing + 1
            cursor = closing + 1

        normalised, normalisation_issues = _normalise_text(
            dialogue_text, SegmentKind.DIALOGUE
        )
        if not normalised:
            dialogue_issues.append(
                _issue(
                    "empty_dialogue",
                    IssueSeverity.ERROR,
                    "Dialogue quote is empty after normalisation.",
                )
            )
        pieces.append(
            RawPiece(
                kind=SegmentKind.DIALOGUE,
                text=normalised,
                raw_text=raw_dialogue,
                char_start=opening,
                char_end=end,
                issues=[*dialogue_issues, *normalisation_issues],
            )
        )

    return pieces


def parse_corpus(path: Path) -> list[CorpusSegment]:
    path = path.resolve()
    source_hash = sha256_file(path)
    text = path.read_text(encoding="utf-8-sig")
    records: list[CorpusSegment] = []
    ordinal = 0

    for line_number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        pieces = split_source_line(line)
        for piece_index, piece in enumerate(pieces):
            ordinal += 1
            identity = (
                f"{source_hash}:{line_number}:{piece_index}:{piece.kind.value}:"
                f"{piece.char_start}:{piece.char_end}:{piece.text}"
            )
            segment_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
            has_error = any(
                issue.severity is IssueSeverity.ERROR for issue in piece.issues
            )
            if piece.kind is SegmentKind.NARRATION:
                speaker_id = NARRATOR_SPEAKER_ID
                confidence = 1.0
                method = "narrator_viewpoint"
                status = ValidationStatus.INVALID if has_error else ValidationStatus.VALID
            else:
                speaker_id = UNKNOWN_SPEAKER_ID
                confidence = 0.0
                method = "unattributed"
                status = (
                    ValidationStatus.INVALID
                    if has_error
                    else ValidationStatus.NEEDS_REVIEW
                )
            records.append(
                CorpusSegment(
                    segment_id=segment_id,
                    ordinal=ordinal,
                    source_file=path.name,
                    source_sha256=source_hash,
                    source_line=line_number,
                    line_segment_index=piece_index,
                    char_start=piece.char_start,
                    char_end=piece.char_end,
                    kind=piece.kind,
                    text=piece.text,
                    raw_text=piece.raw_text,
                    speaker_id=speaker_id,
                    speaker_name=DISPLAY_NAME_BY_ID[speaker_id],
                    speaker_confidence=confidence,
                    attribution_method=method,
                    issues=piece.issues,
                    validation_status=status,
                )
            )
    return records


def dialogue_segments(records: Iterable[CorpusSegment]) -> list[CorpusSegment]:
    return [record for record in records if record.kind is SegmentKind.DIALOGUE]
