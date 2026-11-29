"""Transport-independent identity and retrieval data contracts."""

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class Principal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    tenant_id: str
    user_id: str
    agent_id: str
    system_id: str = "local"
    scopes: frozenset[str] = frozenset()
    task_ids: frozenset[str] | None = None

    def require(self, scope: str, task_id: str | None = None) -> None:
        if scope not in self.scopes and "*" not in self.scopes:
            raise PermissionError(f"Missing scope: {scope}")
        if self.task_ids is not None and (task_id is None or task_id not in self.task_ids):
            raise PermissionError("Task is not authorized")


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    citation_id: str
    chunk_id: str
    parent_id: str
    text: str
    source_id: str
    title: str
    source_type: Literal["lore", "style", "research", "agent", "web"]
    score: float = 0.0
    metadata: dict[str, Any] = Field(default_factory=dict)


class SearchResult(BaseModel):
    query: str
    rewritten_query: str
    evidence: list[Evidence] = Field(default_factory=list)
    trace_id: str
    index_version: str
    warnings: list[str] = Field(default_factory=list)
    timings: dict[str, float] = Field(default_factory=dict)


LOCAL_PRINCIPAL = Principal(
    tenant_id="local", user_id="owner", agent_id="local-user", scopes=frozenset({"*"})
)
