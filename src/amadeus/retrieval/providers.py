"""Independent embedding/reranking ports; adapters never download at runtime."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Protocol, Sequence


def model_cache_dir(cache_dir: Path | None = None) -> Path:
    """Keep model data outside Windows' disposable temporary directory."""
    if cache_dir is not None:
        return cache_dir.resolve()
    from amadeus.config import load_settings

    settings = load_settings()
    return settings.path(settings.fastembed_cache_dir)


class EmbeddingProvider(Protocol):
    model_name: str

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    def query(self, text: str) -> list[float]: ...


class RerankerProvider(Protocol):
    model_name: str

    def score(self, query: str, texts: Sequence[str]) -> list[float]: ...


class FastEmbedProvider:
    def __init__(self, model_name: str, *, cache_dir: Path | None = None):
        from fastembed import TextEmbedding

        self.model_name = model_name
        self._model = TextEmbedding(model_name=model_name, cache_dir=str(model_cache_dir(cache_dir)),
                                    local_files_only=True, threads=2)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [vector.tolist() for vector in self._model.embed(list(texts))]

    def query(self, text: str) -> list[float]:
        return next(iter(self._model.query_embed([text]))).tolist()


class FastEmbedReranker:
    def __init__(self, model_name: str, *, cache_dir: Path | None = None):
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self.model_name = model_name
        self._model = TextCrossEncoder(model_name=model_name, cache_dir=str(model_cache_dir(cache_dir)),
                                      local_files_only=True, threads=2)

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        # Cross-encoder outputs are logits, not calibrated probabilities.
        return [
            1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, float(value)))))
            for value in self._model.rerank(query, list(texts))
        ]
