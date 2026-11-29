"""Opt-in local capture of test PCM streams; never enabled by production routes."""

from __future__ import annotations

from array import array
import base64
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any
import wave


class SpeechCaptureError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class StreamingSpeechCapture:
    """Keep received test audio playable even when a later chunk fails.

    Metrics describe the waveform, not intelligibility or voice quality. PCM16
    contains only finite integers; floating-point NaNs upstream cannot be
    diagnosed from this format after conversion.
    """

    def __init__(self, directory: Path, label: str, *, text: str = "", sample_rate: int = 24000,
                 timing_source: str = "stream_received"):
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", label) or sample_rate != 24000
                or timing_source not in {"stream_received", "buffered_response_replay"}):
            raise SpeechCaptureError("capture_invalid_configuration")
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.label, self.sample_rate = label, sample_rate
        self.started, self.created_at = time.perf_counter(), datetime.now(timezone.utc).isoformat()
        self.pcm_path, self.wav_path = self.directory / f"{label}.pcm", self.directory / f"{label}.wav"
        self.events_path, self.report_path = self.directory / f"{label}.events.jsonl", self.directory / f"{label}.json"
        self._pcm = self.pcm_path.open("xb")
        self._wav_file = self.wav_path.open("xb")
        self._wav = wave.open(self._wav_file, "wb")
        self._wav.setnchannels(1)
        self._wav.setsampwidth(2)
        self._wav.setframerate(sample_rate)
        self._events = self.events_path.open("x", encoding="utf-8")
        self.sequence = self.samples = self.clipped = self.zeros = self.sum_squares = self.peak = 0
        self.boundary_jump = 0
        self._last_sample: int | None = None
        self.first_audio_seconds: float | None = None
        self.terminal: dict[str, Any] | None = None
        self.closed = False
        self._metadata = {"text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                          "timing_source": timing_source}
        self._snapshot("running")

    def _event(self, value: dict[str, Any]) -> None:
        self._events.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")
        self._events.flush()

    def add(self, event: dict[str, Any]) -> None:
        if self.closed or self.terminal is not None:
            raise SpeechCaptureError("capture_event_after_terminal")
        if not isinstance(event, dict):
            raise SpeechCaptureError("capture_invalid_event")
        elapsed = time.perf_counter() - self.started
        kind = event.get("type")
        if kind == "audio":
            try:
                if (type(event.get("sequence")) is not int or event["sequence"] != self.sequence
                        or type(event.get("sample_rate")) is not int or event["sample_rate"] != self.sample_rate
                        or event.get("channels", 1) != 1 or event.get("format", "pcm_s16le") != "pcm_s16le"
                        or not isinstance(event.get("audio"), str) or len(event["audio"]) > 1400000):
                    raise ValueError("metadata")
                pcm = base64.b64decode(event["audio"], validate=True)
                if not pcm or len(pcm) % 2 or len(pcm) > 1024 * 1024:
                    raise ValueError("pcm")
                values = array("h")
                values.frombytes(pcm)
                if sys.byteorder != "little":
                    values.byteswap()
                if self.samples + len(values) > 180 * self.sample_rate:
                    raise ValueError("duration")
            except (ValueError, TypeError, KeyError):
                raise SpeechCaptureError("capture_invalid_audio_chunk") from None
            if self.first_audio_seconds is None:
                self.first_audio_seconds = elapsed
            if self._last_sample is not None:
                self.boundary_jump = max(self.boundary_jump, abs(values[0] - self._last_sample))
            self._last_sample = values[-1]
            self.peak = max(self.peak, max(abs(value) for value in values))
            self.clipped += sum(abs(value) >= 32760 for value in values)
            self.zeros += sum(value == 0 for value in values)
            self.sum_squares += sum(value * value for value in values)
            self.samples += len(values)
            self._pcm.write(pcm)
            self._pcm.flush()
            # writeframes patches the WAV length after every received chunk.
            self._wav.writeframes(pcm)
            self._wav_file.flush()
            self._event({"type": "audio", "sequence": self.sequence, "arrival_seconds": elapsed,
                         "bytes": len(pcm), "samples": len(values), "sample_rate": self.sample_rate,
                         "sha256": hashlib.sha256(pcm).hexdigest()})
            self.sequence += 1
            self._snapshot("running")
        elif kind == "done":
            if not self.sequence:
                raise SpeechCaptureError("capture_empty_audio")
            allowed = {"duration_seconds", "first_audio_seconds", "generation_seconds", "sample_rate",
                       "chunks", "cancelled", "device", "engine", "atomic_audio",
                       "generation_attempts", "recovery_count", "atomic_units", "discarded_samples",
                       "max_recovery_depth"}
            terminal = {key: value for key, value in event.items() if key in allowed
                        and ((isinstance(value, (int, float)) and math.isfinite(value))
                             or isinstance(value, bool) or value is None
                             or isinstance(value, str) and len(value) <= 160)}
            self._event({"type": "done", "arrival_seconds": elapsed, "server": terminal})
            self.terminal = terminal
        elif kind == "error":
            code = event.get("code", "stream_error")
            code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", code) else "stream_error"
            self._event({"type": "error", "arrival_seconds": elapsed, "code": code})
            raise SpeechCaptureError(code)
        else:
            raise SpeechCaptureError("capture_invalid_event")

    def _snapshot(self, status: str, error_code: str | None = None) -> dict[str, Any]:
        normalized_peak = self.peak / 32768
        result = {"status": status, "created_at": self.created_at, "sample_rate": self.sample_rate,
                  "format": "pcm_s16le", "channels": 1, "chunks": self.sequence, "samples": self.samples,
                  "duration_seconds": self.samples / self.sample_rate,
                  "elapsed_seconds": time.perf_counter() - self.started,
                  "first_audio_seconds": self.first_audio_seconds,
                  "audio_file": self.wav_path.name, "pcm_file": self.pcm_path.name,
                  "events_file": self.events_path.name, "partial_audio": bool(self.samples and status != "completed"),
                  "server": self.terminal, "peak": normalized_peak,
                  "peak_dbfs": 20 * math.log10(normalized_peak) if normalized_peak else None,
                  "rms": math.sqrt(self.sum_squares / self.samples) / 32768 if self.samples else 0,
                  "clipped_samples": self.clipped, "clipping_ratio": self.clipped / self.samples if self.samples else 0,
                  "zero_sample_ratio": self.zeros / self.samples if self.samples else 0,
                  "maximum_chunk_boundary_jump": self.boundary_jump / 32768,
                  "non_finite_samples": 0,
                  "non_finite_detection": "PCM16 contains finite integers; upstream float values are unavailable",
                  "quality_assessment": "Waveform metrics only; intelligibility must be checked by listening",
                  **self._metadata}
        if error_code:
            result["error_code"] = error_code if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", error_code) else "capture_failed"
        temporary = self.report_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
        temporary.replace(self.report_path)
        return result

    def finish(self, status: str | None = None, error_code: str | None = None) -> dict[str, Any]:
        if status is None:
            status = "cancelled" if self.terminal and self.terminal.get("cancelled") else (
                "completed" if self.terminal else "incomplete")
        if status == "completed" and not self.terminal:
            status, error_code = "incomplete", error_code or "capture_missing_terminal"
        if not self.closed:
            self._wav.close()
            self._wav_file.close()
            self._pcm.close()
            self._events.close()
            self.closed = True
        return self._snapshot(status, error_code)
