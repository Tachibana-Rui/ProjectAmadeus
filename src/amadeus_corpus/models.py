"""Pydantic schemas for parsed and attributed corpus records."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


SCHEMA_VERSION = "1.0"


class SegmentKind(StrEnum):
    DIALOGUE = "dialogue"
    NARRATION = "narration"


class ValidationStatus(StrEnum):
    VALID = "valid"
    NEEDS_REVIEW = "needs_review"
    INVALID = "invalid"


class IssueSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class CorpusIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    severity: IssueSeverity
    message: str


class AttributionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_type: str
    detail: str
    weight: float = Field(ge=0.0, le=1.0)
    context_segment_id: str | None = None


class SpeakerCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speaker_id: str
    display_name: str
    score: float = Field(ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)


class CorpusSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    segment_id: str = Field(min_length=16)
    ordinal: int = Field(ge=1)
    source_file: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_line: int = Field(ge=1)
    line_segment_index: int = Field(ge=0)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    kind: SegmentKind
    text: str
    raw_text: str
    speaker_id: str
    speaker_name: str
    speaker_confidence: float = Field(ge=0.0, le=1.0)
    attribution_method: str
    attribution_model: str | None = None
    dialogue_mode: Literal[
        "direct_dialogue", "okabe_one_sided_roleplay", "confirmed_phone_dialogue",
        "inner_monologue", "quoted_or_read_text", "uncertain",
    ] | None = None
    candidates: list[SpeakerCandidate] = Field(default_factory=list)
    evidence: list[AttributionEvidence] = Field(default_factory=list)
    issues: list[CorpusIssue] = Field(default_factory=list)
    validation_status: ValidationStatus

    @field_validator("char_end")
    @classmethod
    def end_not_negative(cls, value: int) -> int:
        return value

    @field_validator("text")
    @classmethod
    def reject_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("text contains a NUL character")
        return value


class CorpusManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    source_file: str
    source_sha256: str
    source_bytes: int = Field(ge=0)
    encoding: str
    total_source_lines: int = Field(ge=0)
    generated_at: str
    pipeline_version: str
    segment_count: int = Field(ge=0)
    dialogue_count: int = Field(ge=0)
    narration_count: int = Field(ge=0)
    valid_count: int = Field(ge=0)
    needs_review_count: int = Field(ge=0)
    invalid_count: int = Field(ge=0)
