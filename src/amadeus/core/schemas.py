"""Strict contracts for persistent research and untrusted agent handoffs."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

Short = Annotated[str, Field(min_length=1, max_length=2000)]
Identifier = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[\w.:/-]+$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Claim(StrictModel):
    text: Short
    status: Literal["fact", "source_conclusion", "inference", "hypothesis", "unknown"]
    confidence: float = Field(ge=0, le=1)
    citation_ids: list[Identifier] = Field(default_factory=list, max_length=20)


class Citation(StrictModel):
    citation_id: Identifier
    title: Short
    authors: list[Short] = Field(default_factory=list, max_length=50)
    year: int | None = Field(default=None, ge=1000, le=2100)
    url: str | None = Field(default=None, max_length=2000, pattern=r"^https?://")
    doi: str | None = Field(default=None, max_length=300)
    location: str = Field(default="unknown", max_length=300)


class Artifact(StrictModel):
    uri: str = Field(min_length=1, max_length=2000)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    description: str = Field(default="", max_length=1000)


class Handoff(StrictModel):
    handoff_id: Identifier
    source_agent: Identifier
    source_system: Identifier
    task_id: Identifier
    session_id: Identifier | None = None
    objective: Short
    summary: str = Field(min_length=1, max_length=12000)
    claims: list[Claim] = Field(max_length=50)
    artifacts: list[Artifact] = Field(max_length=20)
    citations: list[Citation] = Field(max_length=50)
    constraints: list[Short] = Field(max_length=30)
    open_questions: list[Short] = Field(max_length=30)
    confidence: float = Field(ge=0, le=1)
    created_at: AwareDatetime
    expires_at: AwareDatetime
    sensitivity: Literal["public", "internal", "confidential", "restricted"]

    @model_validator(mode="after")
    def validate_interval_and_references(self) -> "Handoff":
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        ids = [citation.citation_id for citation in self.citations]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate citation IDs")
        if any(ref not in ids for claim in self.claims for ref in claim.citation_ids):
            raise ValueError("Unknown claim citation ID")
        return self


class SessionOptions(StrictModel):
    mode: Literal["research", "immersive"] = "research"
    timeline: str = Field(default="all", min_length=1, max_length=80)
    spoilers: bool = True
    task_id: Identifier | None = None


class ResearchPlan(StrictModel):
    objective: Short
    subquestions: list[Short] = Field(min_length=1, max_length=20)
    search_queries: list[Short] = Field(min_length=1, max_length=20)
    evidence_requirements: list[Short] = Field(min_length=1, max_length=20)
    steps: list[Short] = Field(min_length=1, max_length=20)
    completion_criteria: list[Short] = Field(min_length=1, max_length=20)


Explanation = Short | Annotated[list[Short], Field(min_length=1, max_length=20)]


class ExperimentalVariables(StrictModel):
    independent: Explanation
    dependent: Explanation
    controlled: list[Short] = Field(default_factory=list, max_length=20)


class ExperimentDesign(StrictModel):
    """Required scientific structure, including a bounded independent/dependent mapping."""

    hypothesis: Explanation
    variables: ExperimentalVariables
    controls: Explanation
    sample_data_requirements: Explanation
    analysis_method: Explanation
    confounders: Explanation
    failure_conditions: Explanation
    safety_ethics: Explanation
    reproducibility: Explanation


class ReviewSection(StrictModel):
    heading: Short
    body: str = Field(min_length=1, max_length=8000)
    citation_ids: list[Identifier] = Field(default_factory=list, max_length=20)


class ReviewArticle(StrictModel):
    title: Short
    abstract: str = Field(min_length=1, max_length=3000)
    sections: list[ReviewSection] = Field(min_length=1, max_length=12)
    conclusion: str = Field(min_length=1, max_length=3000)
    citation_ids: list[Identifier] = Field(default_factory=list, max_length=30)


class ReviewAssessment(StrictModel):
    sufficient: bool = Field(strict=True)
    covered_aspects: list[Short] = Field(max_length=20)
    missing_aspects: list[Short] = Field(max_length=20)
    blocking_gaps: list[Short] = Field(default_factory=list, max_length=20)
    reason: Short


class ResearchOutput(StrictModel):
    summary: str = Field(min_length=1, max_length=12000)
    claims: list[Claim] = Field(max_length=40)
    conflicts: list[Short] = Field(max_length=30)
    limitations: list[Short] = Field(min_length=1, max_length=30)
    open_questions: list[Short] = Field(max_length=30)
    experiment: ExperimentDesign | None = None
    review: ReviewArticle | None = None
    review_assessment: ReviewAssessment | None = None


class MemoryInput(StrictModel):
    opt_in: Literal[True]
    key: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=1000)
    category: Literal["preference", "user_requested_fact"] = "preference"

    @field_validator("opt_in", mode="before")
    @classmethod
    def explicit_boolean_consent(cls, value: object) -> bool:
        if value is not True:
            raise ValueError("opt_in must be the explicit JSON boolean true")
        return True


def utc_text(value: datetime) -> str:
    return value.isoformat()
