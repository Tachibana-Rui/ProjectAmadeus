"""CUDA-graph inference for the pinned local Christina JP weights.

Uses the MIT-licensed faster-qwen3-tts 0.3.2 engine, with existing qwen-tts 0.1.1.
No audio memoization: every request is generated from its actual text.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import time
from typing import Any, Iterator
import unicodedata

ENGINE = "faster-qwen3-tts-0.3.2-cuda-graphs"
DEFAULT_SPEAKER = "christina-jp"
DEFAULT_LANGUAGE = "Japanese"
# Warm the codec with a phrase in the selected language; output is discarded.
WARMUP_TEXT = {
    "Japanese": "準備はできたわ。",
    "Chinese": "准备工作已经完成了。",
    "English": "The preparation is finished.",
    "French": "La préparation est terminée.",
    "Spanish": "La preparación ya está lista.",
    "Russian": "Подготовка завершена.",
    "German": "Die Vorbereitung ist abgeschlossen.",
}


class SpeechTokenLimitError(RuntimeError):
    """Static diagnostic code while retaining the engine's legacy error type."""

    code = "speech_token_limit"

    def __init__(self):
        super().__init__("speech_generation_failed")


ATOMIC_TEXT_LIMIT = 40
ATOMIC_COST_LIMIT = 48
MAX_RECOVERY_DEPTH = 3
MAX_GENERATION_ATTEMPTS = 48
MAX_ATOMIC_SAMPLES = 24 * 24000


def normalize_speech_text(text: str) -> str:
    """Remove display markup, retaining its words instead of spelling delimiters."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", text)
    text = re.sub(r"(?m)^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)", "", text)
    text = re.sub(r"(\x60+|\*\*|__)", "", text)
    text = re.sub(r"(?<=\w)_(?=\w)", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def short_segments(text: str, limit: int = ATOMIC_TEXT_LIMIT) -> list[str]:
    """Bound both characters and expanded spelling of technical ASCII tokens."""
    result = []
    remaining = text.strip()
    while remaining:
        end, cost = 0, 0
        for char in remaining[:limit]:
            next_cost = 2 if char.isascii() and char.isalnum() else 1
            if end and cost + next_cost > ATOMIC_COST_LIMIT:
                break
            end += 1
            cost += next_cost
        if end < len(remaining):
            boundaries = list(re.finditer(r"[。！？!?\n、，,;；:：\s]", remaining[:end]))
            if boundaries and boundaries[-1].end() >= max(4, end // 3):
                end = boundaries[-1].end()
        part, remaining = remaining[:end].strip(), remaining[end:].strip()
        if part:
            result.append(part)
    return result


def recovery_segments(text: str) -> list[str]:
    """Split a failed atomic unit without omitting any non-whitespace content."""
    if len(text) < 8:
        return []
    middle = len(text) // 2
    stops = [match.end() for match in re.finditer(r"[。！？!?\n、，,;；:：\s]", text)
             if 3 <= match.end() <= len(text) - 3]
    boundary = min(stops, key=lambda index: abs(index - middle)) if stops else middle
    return [text[:boundary].strip(), text[boundary:].strip()]


class CudaSpeechEngine:
    def __init__(self, model_path: Path, speaker: str = DEFAULT_SPEAKER,
                 language: str = DEFAULT_LANGUAGE):
        started = time.perf_counter()
        os.environ.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                           "TOKENIZERS_PARALLELISM": "false"})
        import torch
        from faster_qwen3_tts import FasterQwen3TTS

        if not torch.cuda.is_available():
            raise RuntimeError("speech_gpu_required")
        torch.set_num_threads(1)
        try:
            torch.set_num_interop_threads(1)
        except RuntimeError:
            pass  # A previously initialized ASR backend may have set the pool.
        self.torch = torch
        self.speaker = speaker
        self.language = language
        self.voice_model = model_path.name
        self.model = FasterQwen3TTS.from_pretrained(str(model_path), device="cuda:0",
            dtype=torch.bfloat16, attn_implementation="sdpa", max_seq_len=1024, local_files_only=True)
        self.load_seconds = time.perf_counter() - started
        self.model.warmup(prefill_len=100)
        # Warm actual codec kernels as well as graphs. Output is discarded, never
        # cached or served as a user's speech. No LLM or microphone is involved.
        for _ in self.model.generate_custom_voice_streaming(
            text=WARMUP_TEXT.get(language, WARMUP_TEXT[DEFAULT_LANGUAGE]), speaker=speaker,
            language=language, chunk_size=8, max_new_tokens=32, temperature=0.7):
            pass
        torch.cuda.synchronize()
        self.warmup_seconds = time.perf_counter() - started

    def metadata(self) -> dict[str, Any]:
        torch = self.torch
        tensor = next(self.model.model.model.talker.parameters())
        codec_tensor = next(self.model.speech_tokenizer.model.parameters())
        return {"device": str(tensor.device), "device_name": torch.cuda.get_device_name(),
                "dtype": str(tensor.dtype), "codec_device": str(codec_tensor.device),
                "engine": ENGINE, "loaded": True, "warmup_seconds": self.warmup_seconds,
                "load_seconds": self.load_seconds, "streaming": True, "audio_cached": False,
                "voice_model": self.voice_model, "speaker": self.speaker,
                "engine_language": self.language,
                "allocated_mb": torch.cuda.memory_allocated() / 1024**2,
                "reserved_mb": torch.cuda.memory_reserved() / 1024**2,
                "peak_allocated_mb": torch.cuda.max_memory_allocated() / 1024**2,
                "peak_reserved_mb": torch.cuda.max_memory_reserved() / 1024**2,
                **getattr(self, "_last_stream_diagnostics", {})}

    def stream(self, text: str, cancel: Any = None, speaker: str | None = None,
               language: str | None = None) -> Iterator[tuple[Any, int]]:
        import numpy as np

        speaker = speaker or getattr(self, "speaker", DEFAULT_SPEAKER)
        language = language or getattr(self, "language", DEFAULT_LANGUAGE)
        diagnostics: dict[str, Any] = {
            "atomic_audio": True, "generation_attempts": 0, "recovery_count": 0,
            "atomic_units": 0, "discarded_samples": 0, "max_recovery_depth": 0,
            "speaker": speaker, "engine_language": language,
        }
        self._last_stream_diagnostics = diagnostics

        def generate_atomic(part: str, depth: int = 0):
            if cancel is not None and cancel.is_set():
                return
            if diagnostics["generation_attempts"] >= MAX_GENERATION_ATTEMPTS:
                raise SpeechTokenLimitError()
            diagnostics["generation_attempts"] += 1
            diagnostics["max_recovery_depth"] = max(depth, diagnostics["max_recovery_depth"])
            token_limit = min(384, max(128, len(part) * 8 + 64))
            generator = self.model.generate_custom_voice_streaming(text=part, speaker=speaker,
                language=language, chunk_size=8, temperature=0.7, max_new_tokens=token_limit)
            generated_steps, samples = 0, 0
            buffered = []
            try:
                for chunk, rate, timing in generator:
                    generated_steps = int(timing.get("total_steps_so_far", generated_steps))
                    if cancel is not None and cancel.is_set():
                        diagnostics["discarded_samples"] += samples
                        return
                    audio = np.asarray(chunk, dtype=np.float32).reshape(-1)
                    if rate != 24000 or not np.isfinite(audio).all():
                        raise RuntimeError("speech_generation_failed")
                    samples += len(audio)
                    if samples > MAX_ATOMIC_SAMPLES:
                        raise SpeechTokenLimitError()
                    if audio.size:
                        buffered.append((audio.copy(), rate))
                if generated_steps >= token_limit:
                    raise SpeechTokenLimitError()
            except SpeechTokenLimitError:
                generator.close()
                diagnostics["discarded_samples"] += samples
                buffered.clear()
                pieces = recovery_segments(part) if depth < MAX_RECOVERY_DEPTH else []
                if not pieces:
                    raise
                diagnostics["recovery_count"] += 1
                for piece in pieces:
                    yield from generate_atomic(piece, depth + 1)
                return
            finally:
                generator.close()
            if not buffered:
                if cancel is not None and cancel.is_set():
                    return
                raise RuntimeError("speech_generation_failed")
            diagnostics["atomic_units"] += 1
            # A failed attempt's buffered PCM never reaches the listener.
            for chunk, rate in buffered:
                if cancel is not None and cancel.is_set():
                    return
                yield chunk, rate

        for part in short_segments(normalize_speech_text(text)):
            yield from generate_atomic(part)
