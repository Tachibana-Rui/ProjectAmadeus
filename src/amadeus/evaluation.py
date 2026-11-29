"""Versioned, evidence-based quality gates. Missing gold labels never count as passes."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import load_settings
from .contracts import LOCAL_PRINCIPAL

GATES: dict[str, dict[str, Any]] = {
    "retrieval": {"minimum": 100, "metric": "recall_at_5", "threshold": 0.85},
    "factuality": {"minimum": 100, "metric": "accuracy", "threshold": 0.9},
    "personality": {"minimum": 100, "metric": "mean_score", "threshold": 4.0},
    "research": {"minimum": 50, "metric": "mean_score", "threshold": 4.0},
}


def records(path: Path) -> list[dict[str, Any]]:
    result = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    ids = [row["case_id"] for row in result]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate case IDs")
    return result


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def evaluate_reviews(rows: list[dict[str, Any]]) -> dict[str, Any]:
    results = {}
    for category, gate in GATES.items():
        selected = [row for row in rows if row.get("category") == category]
        # Reviewer IDs record accountability; runner cannot replace independent expert judgment.
        valid = [
            row
            for row in selected
            if row.get("reviewer")
            and row.get("reviewed_at")
            and isinstance(row.get("score"), (int, float))
            and type(row.get("score")) is not bool
        ]
        if category in {"personality", "research"}:
            valid = [row for row in valid if 1 <= row["score"] <= 5]
        else:
            valid = [row for row in valid if 0 <= row["score"] <= 1]
        average = sum(row["score"] for row in valid) / len(valid) if valid else None
        fabricated = sum(row.get("fabricated_citation") is True for row in valid)
        unchecked_citations = category == "research" and any(
            row.get("fabricated_citation") is not False for row in valid
        )
        enough = len(valid) >= gate["minimum"]
        passed = (
            enough
            and average is not None
            and average >= gate["threshold"]
            and not fabricated
            and not unchecked_citations
        )
        results[category] = {
            "status": "pass" if passed else "fail" if enough else "pending",
            "reviewed": len(valid),
            "required": gate["minimum"],
            gate["metric"]: average,
            "threshold": gate["threshold"],
            "fabricated_citations": fabricated,
            "citation_checks_complete": not unchecked_citations,
        }
    return {
        "evaluation_version": "quality-gates-v1",
        "all_passed": all(x["status"] == "pass" for x in results.values()),
        "gates": results,
        "notice": "Human review scores are supplied inputs, not independently verified by this runner.",
    }


async def retrieval_eval(path: Path, config: Path | None) -> dict[str, Any]:
    from .knowledge import KnowledgeService

    settings = load_settings(config)
    service = KnowledgeService(settings)
    cases = records(path)
    results = []
    await service.start()
    try:
        for case in cases:
            if case.get("category") != "retrieval":
                continue
            gold = case.get("gold_chunk_ids")
            if not isinstance(gold, list) or not gold or not case.get("reviewer"):
                results.append({"case_id": case["case_id"], "status": "unlabeled"})
                continue
            output = await service.search(
                case["prompt"],
                principal=LOCAL_PRINCIPAL,
                purpose=case.get("purpose", "lore"),
                timeline=case.get("timeline", "all"),
                spoilers=case.get("spoilers", True),
            )
            hits = [item.chunk_id for item in output.evidence[:5]]
            recall = len(set(gold) & set(hits)) / len(set(gold))
            results.append(
                {
                    "case_id": case["case_id"],
                    "status": "evaluated",
                    "recall_at_5": recall,
                    "retrieved": hits,
                    "trace_id": output.trace_id,
                    "timings": output.timings,
                    "index_version": output.index_version,
                    "warnings": output.warnings,
                }
            )
    finally:
        await service.close()
    evaluated = [row for row in results if row["status"] == "evaluated"]
    average = sum(row["recall_at_5"] for row in evaluated) / len(evaluated) if evaluated else None
    return {
        "evaluation_version": "retrieval-gates-v1",
        "dataset_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "cases": results,
        "evaluated": len(evaluated),
        "recall_at_5": average,
        "passed": len(evaluated) >= 100 and average is not None and average >= 0.85,
        "settings": {
            key: getattr(settings, key)
            for key in (
                "embedding_model",
                "reranker_model",
                "candidates",
                "rerank_top_k",
                "retrieval_threshold",
                "dense_weight",
                "context_chars",
            )
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Amadeus quality gates; no paid LLM calls")
    parser.add_argument("command", choices=["reviews", "retrieval"])
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = (
        evaluate_reviews(records(args.dataset))
        if args.command == "reviews"
        else asyncio.run(retrieval_eval(args.dataset, args.config))
    )
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
