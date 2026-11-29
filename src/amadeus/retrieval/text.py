"""Deterministic Chinese-aware lexical retrieval and conservative follow-up rewriting."""

from __future__ import annotations

from collections import Counter
import math
import re
from typing import Any

_WORDS = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]*|[\u3400-\u9fff]+|\d+(?:\.\d+)?")
_FOLLOWUP = re.compile(
    r"^(?:那|这|它|他|她|其|上述|前面|刚才|为什么|如何|那么|还有|what about|why|how)", re.I
)
_STOP = {
    "的",
    "了",
    "是",
    "在",
    "和",
    "与",
    "一个",
    "什么",
    "这个",
    "那个",
    "如何",
    "为什么",
    "the",
    "a",
    "an",
    "and",
    "of",
    "to",
    "is",
}


def terms(text: str) -> list[str]:
    result: list[str] = []
    for token in _WORDS.findall(text.lower()):
        if re.fullmatch(r"[\u3400-\u9fff]+", token):
            result.extend(token[index : index + 2] for index in range(len(token) - 1))
            if len(token) == 1:
                result.append(token)
        else:
            result.append(token)
    return [term for term in result if term not in _STOP]


def overlap(query: str, text: str) -> float:
    query_terms = set(terms(query))
    if not query_terms:
        return 0.0
    return len(query_terms & set(terms(text))) / len(query_terms)


def lexical_scores(query: str, documents: list[str]) -> list[float]:
    """BM25 on word tokens/Chinese bigrams, normalized without rank-only false positives."""
    query_terms = set(terms(query))
    if not query_terms or not documents:
        return [0.0] * len(documents)
    counters = [Counter(terms(document)) for document in documents]
    lengths = [sum(counter.values()) for counter in counters]
    average = max(1.0, sum(lengths) / len(lengths))
    document_frequency = {term: sum(term in counter for counter in counters) for term in query_terms}
    scores = []
    for counter, length in zip(counters, lengths, strict=True):
        score = 0.0
        for term in query_terms:
            count = counter[term]
            if not count:
                continue
            frequency = document_frequency[term]
            idf = math.log(1.0 + (len(documents) - frequency + 0.5) / (frequency + 0.5))
            score += idf * (count * 2.2) / (count + 1.2 * (0.25 + 0.75 * length / average))
        scores.append(score / (score + 1.0) if score else 0.0)
    return scores


def rewrite_query(query: str, history: list[Any] | None) -> tuple[str, dict[str, Any]]:
    """Append an explicitly labelled previous user question; never add generated facts."""
    if len(query) > 100 or not _FOLLOWUP.search(query) or not history:
        return query, {"method": "identity", "used_history": False}
    for message in reversed(history[-20:]):
        if isinstance(message, dict) and message.get("role") == "user":
            previous = str(message.get("content", "")).strip()
            if previous and previous != query:
                return f"{query}\n追问所指的上一个用户问题：{previous[:240]}", {
                    "method": "append_previous_user_question_v1",
                    "used_history": True,
                    "original_preserved": True,
                }
    return query, {"method": "identity", "used_history": False}
