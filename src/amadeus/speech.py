"""Local character speech in the selected language and multilingual transcription.

The application process never imports Torch. Models are loaded lazily by an isolated,
offline worker; cancellation/timeout terminates only the worker created here.
The voice checkpoint and language are chosen from the pinned catalogue, so neither
the HTTP layer nor the worker ever accepts a caller-provided filesystem path.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from functools import cache
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

import anyio

from amadeus import speech_voices as voices
from amadeus.config import Settings

CONFIG_FIELDS = frozenset({"enabled", "timeout_seconds", "device", "voice_model", "language"})
ASR_FILES = ("amadeus_manifest.json", "config.json", "model.bin", "tokenizer.json", "vocabulary.txt")
MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_AUDIO_SECONDS = 120
MAX_TEXT_CHARS = 600
AUDIO_TYPES = frozenset({"audio/wav", "audio/x-wav", "audio/wave", "audio/webm", "audio/ogg",
                         "audio/mp4", "audio/mpeg", "audio/flac", "audio/x-flac", "video/webm"})
_DIAGNOSTIC_FIELDS = frozenset({"loaded", "device", "device_name", "dtype", "engine", "warmup_seconds",
                               "codec_device", "allocated_mb", "reserved_mb", "load_seconds", "audio_cached",
                               "peak_allocated_mb", "peak_reserved_mb", "voice_model", "speaker",
                               "engine_language"})
_RECOVERY_LIMITS = {"generation_attempts": 48, "recovery_count": 48, "atomic_units": 384,
                    "discarded_samples": 48 * 24 * 24000, "max_recovery_depth": 3}


class SpeechError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@cache
def _simplified_converter():
    from opencc import OpenCC

    return OpenCC("t2s.json")


def simplified_chinese(text: str) -> str:
    return _simplified_converter().convert(text)


@dataclass(frozen=True)
class SpeechAudio:
    audio: bytes
    mime_type: str
    voice_label: str
    character_voice: bool
    sample_rate: int
    duration_seconds: float


class SpeechService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.root = settings.root.resolve()
        self._process: subprocess.Popen[bytes] | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._config_error = False
        self._warm_task: asyncio.Task[dict[str, Any]] | None = None
        self._diagnostics: dict[str, Any] = {}
        self._warm_error: str | None = None
        self._worker_signature: str | None = None
        self.enabled, self.timeout, self.device = True, 240.0, "auto"
        selected = (voices.DEFAULT_MODEL_ID, voices.DEFAULT_LANGUAGE)
        config_path = self.root / "config/speech.json"
        try:
            config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
            if not isinstance(config, dict) or set(config) - CONFIG_FIELDS:
                raise ValueError("invalid config")
            if "enabled" in config and not isinstance(config["enabled"], bool):
                raise ValueError("invalid enabled")
            self.enabled = config.get("enabled", True)
            timeout = config.get("timeout_seconds", 240)
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 10 <= timeout <= 600:
                raise ValueError("invalid timeout")
            self.timeout = float(timeout)
            self.device = config.get("device", "auto")
            if self.device not in {"auto", "cuda", "cpu"}:
                raise ValueError("invalid device")
            # A stale voice selection falls back to the default voice instead of
            # disabling speech; it can never introduce a path or unknown speaker.
            selected = voices.coerce_selection(config.get("voice_model"), config.get("language"))
        except (ValueError, OSError):
            self.enabled, self.timeout, self.device = False, 240.0, "auto"
            self._config_error = True
        self.voice_model, self.voice_language = voices.resolve_selection(*selected)
        self.python = self.root / ".venv-speech" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.models = self.root / "models/speech"

    def _files_ready(self, folder: str, files: tuple[str, ...]) -> bool:
        path = self.models / folder
        return all((path / name).is_file() and (path / name).stat().st_size > 0 for name in files)

    def _model_ready(self, model: voices.VoiceModel) -> bool:
        return self._files_ready(model.folder, model.required_files)

    def voice_profile(self) -> dict[str, str]:
        return {
            "voice_model": self.voice_model.id,
            "voice_model_label": self.voice_model.short_label,
            "language": self.voice_language.code,
            "language_label": self.voice_language.label,
            "speaker": self.voice_language.speaker,
            "engine_language": self.voice_language.engine_language,
            "voice_label": voices.voice_label(self.voice_model, self.voice_language),
        }

    def status(self) -> dict[str, Any]:
        tts_dependencies = self.python.is_file() and (self.root / ".venv-speech/amadeus_speech_ready.json").is_file()
        asr_dependencies = tts_dependencies or (
            self.python.is_file() and (self.root / ".venv-speech/amadeus_asr_ready.json").is_file())
        common = "config_error" if self._config_error else "disabled" if not self.enabled else (
            "closed" if self._closed else "ready")
        tts_ready = self._model_ready(self.voice_model)
        asr_ready = self._files_ready("whisper-small", ASR_FILES)
        installed = {model.id: self._model_ready(model) for model in voices.MODELS}
        def state(dependencies: bool, ready: bool) -> str:
            if common != "ready":
                return common
            return "dependencies_missing" if not dependencies else "ready" if ready else "model_missing"
        tts_state, asr_state = state(tts_dependencies, tts_ready), state(asr_dependencies, asr_ready)
        return {
            "busy": self._lock.locked(),
            "tts": {**self._diagnostics, **self.voice_profile(),
                    "ready": tts_state == "ready" and not self._warm_error,
                    "status": self._warm_error or tts_state,
                    "character_voice": True, "official_voice": False, "local": True, "streaming": True,
                    "warming": bool(self._warm_task and not self._warm_task.done()),
                    "warmed": bool(self._diagnostics.get("loaded")),
                    "requested_device": self.device, "warmup_error": self._warm_error,
                    "models": voices.public_catalog(installed),
                    "selected": {"model": self.voice_model.id, "language": self.voice_language.code}},
            "asr": {"ready": asr_state == "ready", "status": asr_state,
                    "languages": ["auto", "zh", "ja", "en"], "local": True},
            "limits": {"tts_max_chars": MAX_TEXT_CHARS, "audio_max_bytes": MAX_AUDIO_BYTES,
                       "audio_max_seconds": MAX_AUDIO_SECONDS},
        }

    def _start(self) -> subprocess.Popen[bytes]:
        if self._process is not None and self._process.poll() is None:
            if self._worker_signature == self.voice_model.id:
                return self._process
            # Never reuse a worker that loaded a different checkpoint.
            self._stop()
        environment = os.environ.copy()
        # The worker needs neither Ark credentials nor network access to model registries.
        for key in list(environment):
            if key.startswith(("ARK_", "OPENAI_", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN")):
                environment.pop(key, None)
        environment.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                            "HF_HUB_DISABLE_TELEMETRY": "1", "PYTHONIOENCODING": "utf-8",
                            "TOKENIZERS_PARALLELISM": "false"})
        command = [str(self.python), "-u", str(Path(__file__).with_name("speech_worker.py")),
                   "--root", str(self.root), "--device", self.device,
                   "--model-folder", self.voice_model.folder,
                   "--speaker", self.voice_language.speaker,
                   "--language", self.voice_language.engine_language]
        if ((self.root / ".venv-speech/amadeus_asr_ready.json").is_file()
                and not (self.root / ".venv-speech/amadeus_speech_ready.json").is_file()):
            command.append("--asr-only")
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=self.root, env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._worker_signature = self.voice_model.id
        return self._process

    @staticmethod
    def _exchange(process: subprocess.Popen[bytes], payload: dict[str, Any]) -> dict[str, Any]:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        process.stdin.flush()
        raw = process.stdout.readline(40 * 1024 * 1024)
        if not raw.endswith(b"\n"):
            raise SpeechError("speech_worker_failed")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise SpeechError("speech_worker_failed")
        if result.get("error"):
            # Never forward dependency exception strings, paths or input audio/text.
            code = result["error"]
            allowed = {"speech_invalid_audio", "speech_audio_too_long", "speech_empty_audio",
                       "speech_model_failed", "speech_generation_failed", "speech_invalid_input",
                       "speech_gpu_required", "speech_cancelled", "speech_token_limit"}
            raise SpeechError(code if code in allowed else "speech_worker_failed")
        return result

    def _stop(self) -> None:
        self._diagnostics = {}
        self._worker_signature = None
        process, self._process = self._process, None
        if process is None:
            return
        if process.poll() is None:
            # Windows venv python.exe is a launcher whose actual interpreter is a
            # child process. Resolve descendants only from our still-live Popen.
            import psutil
            if isinstance(process.pid, int):
                try:
                    parent = psutil.Process(process.pid)
                    children = parent.children(recursive=True)
                    for child in reversed(children):
                        try:
                            child.kill()
                        except psutil.NoSuchProcess:
                            pass
                    psutil.wait_procs(children, timeout=3)
                except psutil.Error:
                    pass
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()

    async def _call(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.status()[operation]["ready"]:
            raise SpeechError("speech_not_ready")
        if self._lock.locked():
            raise SpeechError("speech_busy")
        async with self._lock:
            try:
                process = self._start()
                return await asyncio.wait_for(asyncio.to_thread(self._exchange, process, payload), self.timeout)
            except asyncio.CancelledError:
                await asyncio.to_thread(self._stop)
                raise
            except TimeoutError as exc:
                await asyncio.to_thread(self._stop)
                raise SpeechError("speech_timeout") from exc
            except SpeechError as exc:
                if exc.code in {"speech_worker_failed", "speech_model_failed", "speech_generation_failed"}:
                    await asyncio.to_thread(self._stop)
                raise
            except (OSError, ValueError, TypeError) as exc:
                await asyncio.to_thread(self._stop)
                raise SpeechError("speech_worker_failed") from exc

    def _speech_parameters(self) -> dict[str, str]:
        """Per-request speaker/language; weights stay loaded across language switches."""
        return {"speaker": self.voice_language.speaker,
                "language": self.voice_language.engine_language}

    def _save_selection(self) -> None:
        path = self.root / "config/speech.json"
        data: dict[str, Any] = {"voice_model": self.voice_model.id,
                                "language": self.voice_language.code}
        if not self._config_error:
            data = {"enabled": self.enabled, "timeout_seconds": self.timeout,
                    "device": self.device, **data}
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, filename = tempfile.mkstemp(prefix=".speech-", suffix=".tmp", dir=path.parent)
        temporary = Path(filename)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    async def set_voice(self, model_id: str, language: str) -> dict[str, Any]:
        """Persist and apply a catalogued voice; only a checkpoint change reloads the GPU."""
        model, language_profile = voices.resolve_selection(model_id, language)
        warm = self._warm_task
        if warm is not None and not warm.done():
            # A preload holds the request lock; cancel it instead of failing the switch.
            warm.cancel()
            await asyncio.gather(warm, return_exceptions=True)
        if self._lock.locked():
            raise SpeechError("speech_busy")
        # Acquiring an unlocked asyncio lock does not yield, so no generation can
        # start between the check above and this critical section.
        async with self._lock:
            previous_model, previous_language = self.voice_model, self.voice_language
            self.voice_model, self.voice_language = model, language_profile
            try:
                await asyncio.to_thread(self._save_selection)
            except OSError as exc:
                self.voice_model, self.voice_language = previous_model, previous_language
                raise SpeechError("speech_config_unwritable") from exc
            if model.id != previous_model.id:
                self._warm_error = None
                self._warm_task = None
                await asyncio.to_thread(self._stop)
            elif self._warm_error:
                self._warm_error = None
        self.start_background()
        return self.status()

    async def synthesize(self, text: str) -> SpeechAudio:
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_TEXT_CHARS:
            raise SpeechError("speech_invalid_input")
        await self._await_warmup()
        result = await self._call("tts", {"op": "tts", "text": text.strip(), **self._speech_parameters()})
        try:
            audio = base64.b64decode(result["audio"], validate=True)
            sample_rate, duration = int(result["sample_rate"]), float(result["duration_seconds"])
            if not audio.startswith(b"RIFF") or len(audio) > 20 * 1024 * 1024:
                raise ValueError("invalid audio")
            if sample_rate not in {16000, 22050, 24000, 44100, 48000} or not math.isfinite(duration) or not 0 < duration <= 180:
                raise ValueError("invalid audio metadata")
        except (KeyError, ValueError, TypeError) as exc:
            raise SpeechError("speech_generation_failed") from exc
        return SpeechAudio(audio, "audio/wav", self.voice_profile()["voice_label"], True,
                           sample_rate, duration)

    def start_background(self, *, retry: bool = False) -> None:
        """Preload GPU weights/graphs without delaying the text-chat HTTP server."""
        if retry and not self._closed and not (self._warm_task and not self._warm_task.done()):
            if self._lock.locked():
                raise SpeechError("speech_busy")
            self._warm_error = None
            self._warm_task = None
        if self._closed or not self.status()["tts"]["ready"]:
            return
        if self._warm_task and not self._warm_task.done():
            return
        if self._diagnostics.get("loaded"):
            return
        self._warm_task = asyncio.create_task(self.warmup())
        # Consume failures even if no user opens the speech panel.
        self._warm_task.add_done_callback(lambda task: None if task.cancelled() else task.exception())

    async def _await_warmup(self) -> None:
        if self._warm_task and self._warm_task is not asyncio.current_task():
            await asyncio.shield(self._warm_task)

    async def warmup(self) -> dict[str, Any]:
        self._warm_error = None
        try:
            result = await self._call("tts", {"op": "warmup"})
            # Only explicit runtime measurements are exposed as actual device data.
            if result.get("loaded") is not True or not isinstance(result.get("device"), str):
                raise SpeechError("speech_worker_failed")
            if self.device == "cuda" and not result["device"].startswith("cuda"):
                raise SpeechError("speech_gpu_required")
            self._diagnostics = {key: value for key, value in result.items() if key in _DIAGNOSTIC_FIELDS}
            return dict(self._diagnostics)
        except SpeechError as exc:
            self._warm_error = exc.code
            raise

    @staticmethod
    def _exchange_stream(process: subprocess.Popen[bytes], payload: dict[str, Any],
                         emit: Callable[[Any], None]) -> None:
        """One reader owns stdout until a terminal line, including cancellation drain."""
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            process.stdin.flush()
            total = 0
            while True:
                raw = process.stdout.readline(2 * 1024 * 1024)
                total += len(raw)
                if not raw.endswith(b"\n") or total > 24 * 1024 * 1024:
                    raise SpeechError("speech_worker_failed")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise SpeechError("speech_worker_failed")
                if result.get("error"):
                    code = result["error"]
                    allowed = {"speech_model_failed", "speech_generation_failed", "speech_invalid_input",
                               "speech_cancelled", "speech_gpu_required", "speech_token_limit"}
                    raise SpeechError(code if code in allowed else "speech_worker_failed")
                if result.get("type") not in {"audio", "done"}:
                    raise SpeechError("speech_worker_failed")
                emit(result)
                if result["type"] == "done":
                    return
        except (OSError, ValueError, TypeError, AssertionError, SpeechError) as exc:
            emit(exc if isinstance(exc, SpeechError) else SpeechError("speech_worker_failed"))

    @staticmethod
    def _send_cancel(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None and process.stdin is not None:
            process.stdin.write(b'{"op":"cancel"}\n')
            process.stdin.flush()

    async def stream(self, text: str) -> AsyncIterator[dict[str, Any]]:
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_TEXT_CHARS:
            raise SpeechError("speech_invalid_input")
        await self._await_warmup()
        if not self.status()["tts"]["ready"]:
            raise SpeechError("speech_not_ready")
        if self._lock.locked():
            raise SpeechError("speech_busy")
        async with self._lock:
            queue: asyncio.Queue[Any] = asyncio.Queue()
            loop = asyncio.get_running_loop()
            process = self._start()
            def emit(value: Any) -> None:
                loop.call_soon_threadsafe(queue.put_nowait, value)
            reader = asyncio.create_task(asyncio.to_thread(
                self._exchange_stream, process,
                {"op": "tts_stream", "text": text.strip(), **self._speech_parameters()},
                emit,
            ))
            finished, broken = False, False
            sequence, samples = 0, 0
            started = time.monotonic()
            first_audio: float | None = None
            try:
                async with asyncio.timeout(self.timeout):
                    while True:
                        item = await queue.get()
                        if isinstance(item, Exception):
                            finished = True
                            raise item
                        if item["type"] == "done":
                            finished = True
                            cancelled = item.get("cancelled", False)
                            chunks = item.get("chunks", sequence)
                            if (type(cancelled) is not bool or type(chunks) is not int
                                    or chunks != sequence or item.get("sample_rate", 24000) != 24000):
                                raise SpeechError("speech_generation_failed")
                            if cancelled:
                                raise SpeechError("speech_cancelled")
                            if not sequence:
                                raise SpeechError("speech_generation_failed")
                            if item.get("loaded") is True:
                                self._diagnostics.update({key: value for key, value in item.items()
                                                          if key in _DIAGNOSTIC_FIELDS})
                            recovery = {key: value for key, value in item.items()
                                        if key in _RECOVERY_LIMITS and type(value) is int
                                        and 0 <= value <= _RECOVERY_LIMITS[key]}
                            if type(item.get("atomic_audio")) is bool:
                                recovery["atomic_audio"] = item["atomic_audio"]
                            yield {"type": "done", "duration_seconds": samples / 24000,
                                   "sample_rate": 24000, "chunks": sequence, "cancelled": False,
                                   "first_audio_seconds": first_audio,
                                   "generation_seconds": time.monotonic() - started,
                                   "device": self._diagnostics.get("device"),
                                   "engine": self._diagnostics.get("engine"), **recovery}
                            return
                        try:
                            pcm = base64.b64decode(item["audio"], validate=True)
                            if item["sample_rate"] != 24000 or item["sequence"] != sequence:
                                raise ValueError("invalid stream metadata")
                            if not pcm or len(pcm) % 2 or len(pcm) > 1024 * 1024:
                                raise ValueError("invalid pcm chunk")
                            samples += len(pcm) // 2
                            if samples > 180 * 24000:
                                raise ValueError("audio too long")
                        except (KeyError, ValueError, TypeError) as exc:
                            raise SpeechError("speech_generation_failed") from exc
                        if first_audio is None:
                            first_audio = time.monotonic() - started
                        yield {"type": "audio", "audio": item["audio"], "sample_rate": 24000,
                               "sequence": sequence}
                        sequence += 1
            except TimeoutError as exc:
                broken = True
                raise SpeechError("speech_timeout") from exc
            except SpeechError as exc:
                broken = exc.code in {"speech_worker_failed", "speech_model_failed", "speech_generation_failed"}
                raise
            finally:
                # Uvicorn/Starlette cancel scopes are level-triggered: protect
                # the entire drain, not just one await, before releasing the lock.
                with anyio.CancelScope(shield=True):
                    if broken:
                        await asyncio.to_thread(self._stop)
                    elif not finished:
                        # Stop token generation, but retain the loaded GPU model/graphs.
                        try:
                            await asyncio.to_thread(self._send_cancel, process)
                        except (OSError, ValueError):
                            await asyncio.to_thread(self._stop)
                    try:
                        await asyncio.wait_for(asyncio.shield(reader), timeout=8)
                    except (TimeoutError, OSError, ValueError):
                        await asyncio.to_thread(self._stop)
                        await asyncio.gather(reader, return_exceptions=True)

    async def transcribe(self, raw: bytes, mime: str, language: str = "auto") -> dict[str, Any]:
        if not isinstance(raw, bytes) or not raw or len(raw) > MAX_AUDIO_BYTES:
            raise SpeechError("speech_invalid_audio")
        if mime.split(";", 1)[0].strip().lower() not in AUDIO_TYPES or language not in {"auto", "zh", "ja", "en"}:
            raise SpeechError("speech_invalid_input")
        try:
            await self._await_warmup()
        except SpeechError:
            pass  # CPU ASR remains usable if GPU TTS preloading failed.
        result = await self._call("asr", {"op": "asr", "audio": base64.b64encode(raw).decode("ascii"),
                                         "language": language})
        if not isinstance(result.get("text"), str) or len(result["text"]) > 16000:
            raise SpeechError("speech_worker_failed")
        try:
            duration = float(result["duration_seconds"])
            if not math.isfinite(duration) or not 0 < duration <= MAX_AUDIO_SECONDS:
                raise ValueError("invalid duration")
            if not isinstance(result.get("language"), str) or len(result["language"]) > 16:
                raise ValueError("invalid language")
        except (ValueError, KeyError, TypeError) as exc:
            raise SpeechError("speech_worker_failed") from exc
        return {"text": result["text"].strip(), "language": result["language"], "duration_seconds": duration}

    async def close(self) -> None:
        self._closed = True
        if self._warm_task and not self._warm_task.done():
            self._warm_task.cancel()
            await asyncio.gather(self._warm_task, return_exceptions=True)
        await asyncio.to_thread(self._stop)
