"""Private JSON-lines IPC worker. Not a server; accepts no URLs or filesystem inputs."""

from __future__ import annotations

import argparse
import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import importlib
import json
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
from typing import Any


class WorkerError(Exception):
    pass


class Worker:
    def __init__(self, root: Path, device: str, model_folder: str = "christina-jp",
                 speaker: str = "christina-jp", language: str = "Japanese"):
        self.root, self.device = root, device
        # The folder is a catalogue name, never a caller-provided path.
        if (not isinstance(model_folder, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,63}", model_folder)):
            raise WorkerError("speech_model_failed")
        if not isinstance(speaker, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", speaker):
            raise WorkerError("speech_invalid_input")
        if not isinstance(language, str) or not re.fullmatch(r"[A-Za-z ]{1,32}", language):
            raise WorkerError("speech_invalid_input")
        self.model_folder, self.speaker, self.language = model_folder, speaker, language
        self.tts: Any = None
        self.asr: Any = None

    def model_path(self) -> Path:
        base = (self.root / "models/speech").resolve()
        path = (base / self.model_folder).resolve()
        if not path.is_relative_to(base):
            raise WorkerError("speech_model_failed")
        return path

    def warmup(self) -> dict:
        if self.tts is None:
            try:
                if self.device == "cpu":
                    raise WorkerError("speech_gpu_required")
                engine_module = importlib.import_module(
                    ".speech_fast" if __package__ else "speech_fast", package=__package__ or None)
                self.tts = engine_module.CudaSpeechEngine(
                    self.model_path(), speaker=self.speaker, language=self.language)
            except WorkerError:
                raise
            except Exception as exc:
                if str(exc) == "speech_gpu_required":
                    raise WorkerError("speech_gpu_required") from exc
                raise WorkerError("speech_model_failed") from exc
        return self.tts.metadata()

    def stream(self, text: str, cancel: Any = None, speaker: str | None = None,
               language: str | None = None):
        import numpy as np

        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 600:
            raise WorkerError("speech_invalid_input")
        speaker = speaker or self.speaker
        language = language or self.language
        if (not isinstance(speaker, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", speaker)
                or not isinstance(language, str) or not re.fullmatch(r"[A-Za-z ]{1,32}", language)):
            raise WorkerError("speech_invalid_input")
        self.warmup()
        started = time.perf_counter()
        samples, sequence, first_audio = 0, 0, None
        try:
            for values, rate in self.tts.stream(text, cancel, speaker=speaker, language=language):
                audio = np.asarray(values, dtype=np.float32).reshape(-1)
                if not np.isfinite(audio).all() or rate != 24000:
                    raise WorkerError("speech_generation_failed")
                if not audio.size:
                    continue
                samples += len(audio)
                if samples > 180 * rate:
                    raise WorkerError("speech_generation_failed")
                if first_audio is None:
                    first_audio = time.perf_counter() - started
                pcm = (np.clip(audio, -1, 1) * 32767.0).astype("<i2").tobytes()
                yield {"type": "audio", "audio": base64.b64encode(pcm).decode("ascii"),
                       "sample_rate": rate, "sequence": sequence, "format": "pcm_s16le", "channels": 1}
                sequence += 1
            cancelled = bool(cancel is not None and cancel.is_set())
            if not samples and not cancelled:
                raise WorkerError("speech_generation_failed")
            yield {"type": "done", "duration_seconds": samples / 24000, "sample_rate": 24000,
                   "cancelled": cancelled, "chunks": sequence, "first_audio_seconds": first_audio,
                   "generation_seconds": time.perf_counter() - started, **self.tts.metadata()}
        except WorkerError:
            raise
        except Exception as exc:
            code = "speech_token_limit" if getattr(exc, "code", None) == "speech_token_limit" else "speech_generation_failed"
            raise WorkerError(code) from exc

    def synthesize(self, text: str, speaker: str | None = None, language: str | None = None) -> dict:
        import numpy as np
        import soundfile as sf

        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 600:
            raise WorkerError("speech_invalid_input")
        speaker = speaker or self.speaker
        language = language or self.language
        self.warmup()
        try:
            chunks = [chunk for chunk, _ in self.tts.stream(text, speaker=speaker, language=language)]
            audio = np.concatenate(chunks).astype(np.float32).reshape(-1)
            rate = 24000
            duration = len(audio) / rate
            if not audio.size or not np.isfinite(audio).all() or duration > 180:
                raise WorkerError("speech_generation_failed")
            output = io.BytesIO()
            sf.write(output, audio, rate, format="WAV", subtype="PCM_16")
            return {"audio": base64.b64encode(output.getvalue()).decode("ascii"),
                    "sample_rate": rate, "duration_seconds": duration, **self.tts.metadata()}
        except WorkerError:
            raise
        except Exception as exc:
            code = "speech_token_limit" if getattr(exc, "code", None) == "speech_token_limit" else "speech_generation_failed"
            raise WorkerError(code) from exc

    @staticmethod
    def decode_audio(raw: bytes):
        import av
        import numpy as np

        # A Content-Type supplied by the browser is not a file-format boundary.
        # Reject playlists before the demuxer; never allow external data references.
        valid_magic = (
            (raw.startswith(b"RIFF") and raw[8:12] == b"WAVE")
            or raw.startswith((b"fLaC", b"OggS", b"\x1a\x45\xdf\xa3", b"ID3"))
            or (len(raw) >= 2 and raw[0] == 0xFF and raw[1] & 0xE0 == 0xE0)
            or (len(raw) >= 12 and raw[4:8] == b"ftyp")
        )
        if not valid_magic:
            raise WorkerError("speech_invalid_audio")
        samples = []
        total = 0
        try:
            with av.open(io.BytesIO(raw), mode="r", options={
                "protocol_whitelist": "pipe", "enable_drefs": "0", "use_absolute_path": "0",
            }) as container:
                resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
                for frame in container.decode(audio=0):
                    for converted in resampler.resample(frame):
                        block = converted.to_ndarray().flatten()
                        total += len(block)
                        if total > 120 * 16000:
                            raise WorkerError("speech_audio_too_long")
                        samples.append(block)
                for converted in resampler.resample(None):
                    block = converted.to_ndarray().flatten()
                    total += len(block)
                    if total > 120 * 16000:
                        raise WorkerError("speech_audio_too_long")
                    samples.append(block)
        except WorkerError:
            raise
        except Exception as exc:
            raise WorkerError("speech_invalid_audio") from exc
        if not total:
            raise WorkerError("speech_empty_audio")
        return np.concatenate(samples).astype(np.float32) / 32768.0

    def transcribe(self, encoded: str, language: str) -> dict:
        from faster_whisper import WhisperModel

        if language not in {"auto", "zh", "ja", "en"}:
            raise WorkerError("speech_invalid_input")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except Exception as exc:
            raise WorkerError("speech_invalid_audio") from exc
        if not raw or len(raw) > 10 * 1024 * 1024:
            raise WorkerError("speech_invalid_audio")
        audio = self.decode_audio(raw)
        if self.asr is None:
            try:
                self.asr = WhisperModel(str(self.root / "models/speech/whisper-small"), device="cpu",
                                        compute_type="int8", cpu_threads=4, local_files_only=True)
            except Exception as exc:
                raise WorkerError("speech_model_failed") from exc
        try:
            segments, info = self.asr.transcribe(audio, language=None if language == "auto" else language,
                beam_size=3, vad_filter=True, condition_on_previous_text=False)
            text = "".join(segment.text for segment in segments).strip()
            return {"text": text, "language": info.language, "duration_seconds": len(audio) / 16000}
        except Exception as exc:
            raise WorkerError("speech_generation_failed") from exc


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--device", choices=("auto", "cuda", "cpu"), default="auto")
    parser.add_argument("--model-folder", default="christina-jp")
    parser.add_argument("--speaker", default="christina-jp")
    parser.add_argument("--language", default="Japanese")
    parser.add_argument("--asr-only", action="store_true")
    args = parser.parse_args()
    worker = Worker(args.root.resolve(), args.device, args.model_folder,
                    args.speaker, args.language)
    protocol = sys.stdout
    requests: queue.Queue[Any] = queue.Queue(maxsize=4)
    latest_cancel: list[threading.Event] = []

    def receive() -> None:
        while raw := sys.stdin.buffer.readline(15 * 1024 * 1024):
            if not raw.endswith(b"\n"):
                break
            try:
                request = json.loads(raw)
                if not isinstance(request, dict):
                    raise ValueError("invalid request")
                if request.get("op") == "cancel":
                    if latest_cancel:
                        latest_cancel[0].set()
                    continue
                # Store cancellation with the request before enqueueing: an
                # immediate cancel must also work before inference has started.
                request_cancel = threading.Event()
                latest_cancel[:] = [request_cancel]
                request["_cancel_event"] = request_cancel
                requests.put_nowait(request)
            except (ValueError, queue.Full):
                # The private client serializes commands; malformed/overflow input
                # ends this worker instead of producing interleaved IPC responses.
                break
        if latest_cancel:
            latest_cancel[0].set()
        requests.put(None)

    def emit(result: dict) -> None:
        protocol.write(json.dumps(result, ensure_ascii=False) + "\n")
        protocol.flush()

    with open(os.devnull, "w", encoding="utf-8") as suppressed:
        # On Windows, initializing NumPy/OpenBLAS while another thread is inside
        # a blocking CRT stdin read can deadlock its native module loader. Load
        # native libraries before starting the reader (weights stay lazy).
        with redirect_stdout(suppressed), redirect_stderr(suppressed):
            native_modules = ("numpy", "av", "faster_whisper") if args.asr_only else (
                "numpy", "torch", "soundfile", "qwen_tts", "faster_whisper")
            for module in native_modules:
                importlib.import_module(module)
        threading.Thread(target=receive, name="speech-ipc-reader", daemon=True).start()
        while True:
            request = requests.get()
            if request is None:
                break
            cancel = request.pop("_cancel_event")
            try:
                with redirect_stdout(suppressed), redirect_stderr(suppressed):
                    if request.get("op") == "warmup":
                        result = worker.warmup()
                    elif request.get("op") == "tts_stream":
                        for event in worker.stream(request.get("text"), cancel,
                                                   speaker=request.get("speaker"),
                                                   language=request.get("language")):
                            emit(event)
                        continue
                    elif request.get("op") == "tts":
                        result = worker.synthesize(request.get("text"),
                                                   speaker=request.get("speaker"),
                                                   language=request.get("language"))
                    elif request.get("op") == "asr":
                        result = worker.transcribe(request.get("audio", ""), request.get("language", "auto"))
                    else:
                        raise WorkerError("speech_invalid_input")
            except WorkerError as exc:
                result = {"error": str(exc)}
            except Exception:
                result = {"error": "speech_worker_failed"}
            emit(result)


if __name__ == "__main__":
    main()
