"""Command-line interface for corpus and vector workflows."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .pipeline import run_analysis, validate_existing_artifact


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amadeus-corpus",
        description="Analyse and index the Project Amadeus corpus.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    analyse = commands.add_parser(
        "analyze", help="Parse, attribute, validate, and report the source corpus."
    )
    analyse.add_argument("--source", type=Path, required=True)
    analyse.add_argument("--output-dir", type=Path, required=True)
    analyse.add_argument("--overrides", type=Path)

    validate = commands.add_parser(
        "validate", help="Validate a previously generated segments.jsonl file."
    )
    validate.add_argument("--input", type=Path, required=True)

    evaluate = commands.add_parser(
        "evaluate", help="Evaluate speaker predictions against reviewed gold labels."
    )
    evaluate.add_argument("--input", type=Path, required=True)
    evaluate.add_argument("--gold", type=Path, required=True)

    resolve = commands.add_parser(
        "resolve-llm", help="Review a bounded number of dialogue paragraphs with Ark."
    )
    resolve.add_argument("--input", type=Path, required=True)
    resolve.add_argument("--output-dir", type=Path, required=True)
    resolve.add_argument("--max-paragraphs", type=int, required=True)
    resolve.add_argument("--context-paragraphs", type=int, default=10)
    resolve.add_argument("--target-lines", type=int, nargs="*")
    resolve.add_argument(
        "--execute",
        action="store_true",
        help="Call Ark. Without this flag, only exact request contexts are exported.",
    )

    finalize = commands.add_parser("finalize-batch", help="Validate batch checkpoints and publish a new corpus.")
    finalize.add_argument("--input", type=Path, required=True)
    finalize.add_argument("--source", type=Path, required=True)
    finalize.add_argument("--database", type=Path, required=True)
    finalize.add_argument("--output-dir", type=Path, required=True)
    finalize.add_argument("--run-id")
    finalize.add_argument("--min-confidence", type=float, default=0.82)

    vector = commands.add_parser(
        "build-vector", help="Build a local Qdrant hybrid vector collection."
    )
    vector.add_argument("--input", type=Path, required=True)
    vector.add_argument("--path", type=Path, required=True)
    vector.add_argument("--collection", default="steins_gate_corpus")
    vector.add_argument("--min-confidence", type=float, default=0.82)
    vector.add_argument("--batch-size", type=int, default=128)

    search = commands.add_parser("search", help="Search the local hybrid collection.")
    search.add_argument("query")
    search.add_argument("--path", type=Path, required=True)
    search.add_argument("--collection", default="steins_gate_corpus")
    search.add_argument("--limit", type=int, default=8)
    search.add_argument("--speaker-id")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "analyze":
        result = run_analysis(args.source, args.output_dir, args.overrides)
    elif args.command == "validate":
        result = validate_existing_artifact(args.input)
    elif args.command == "evaluate":
        from .evaluation import evaluate_speakers

        result = evaluate_speakers(args.input, args.gold)
    elif args.command == "resolve-llm":
        from .llm_resolver import (
            ArkChatReviewClient,
            LLMConfig,
            run_sample_reviews,
        )

        client = ArkChatReviewClient(LLMConfig.from_environment()) if args.execute else None
        result = run_sample_reviews(
            input_path=args.input,
            output_dir=args.output_dir,
            client=client,
            max_paragraphs=args.max_paragraphs,
            context_paragraphs=args.context_paragraphs,
            target_lines=args.target_lines,
        )
    elif args.command == "finalize-batch":
        from .finalize import finalize_batch
        result = finalize_batch(args.input, args.source, args.database, args.output_dir,
                                run_id=args.run_id, min_confidence=args.min_confidence)
    elif args.command == "build-vector":
        from .vector_store import build_vector_store

        result = build_vector_store(
            input_path=args.input,
            storage_path=args.path,
            collection_name=args.collection,
            min_confidence=args.min_confidence,
            batch_size=args.batch_size,
            progress=lambda current, total: print(f"Indexing {current}/{total}", file=sys.stderr, flush=True)
                if current % 1024 == 0 or current == total else None,
        )
    elif args.command == "search":
        from .vector_store import hybrid_search

        result = hybrid_search(
            query=args.query,
            storage_path=args.path,
            collection_name=args.collection,
            limit=args.limit,
            speaker_id=args.speaker_id,
        )
    else:  # pragma: no cover - argparse prevents this branch
        parser.error(f"Unsupported command: {args.command}")
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
