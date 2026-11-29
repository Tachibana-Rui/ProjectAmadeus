"""Selectable local character voices: pinned checkpoints and per-language speakers.

The catalogue is the only source of model folders, speaker names and engine
language names. Callers (settings UI, HTTP API, worker) receive validated
values from here; the speech worker never accepts a caller-provided path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Bump when the pinned catalogue changes so saved preferences can be reviewed.
CATALOG_VERSION = 1
DEFAULT_MODEL_ID = "christina-1.5"
DEFAULT_LANGUAGE = "ja"


class VoiceSelectionError(ValueError):
    """Only application-authored codes; never echo untrusted input values."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class VoiceLanguage:
    code: str
    label: str
    speaker: str
    engine_language: str


@dataclass(frozen=True)
class VoiceModel:
    id: str
    folder: str
    label: str
    short_label: str
    repository: str
    revision: str
    languages: dict[str, VoiceLanguage]
    required_files: tuple[str, ...]

    def public(self, *, installed: bool) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "short_label": self.short_label,
            "repository": self.repository,
            "revision": self.revision,
            "installed": installed,
            "languages": [
                {"code": language.code, "label": language.label,
                 "speaker": language.speaker, "engine_language": language.engine_language}
                for language in self.languages.values()
            ],
        }


def _languages(*entries: tuple[str, str, str, str]) -> dict[str, VoiceLanguage]:
    return {code: VoiceLanguage(code, label, speaker, engine) for code, label, speaker, engine in entries}


CHRISTINA_15 = VoiceModel(
    id="christina-1.5",
    folder="christina-1.5",
    label="Christina TTS 1.5 · 七语言同人声线",
    short_label="Christina TTS 1.5",
    repository="Loke-60000/christina-TTS-1.5",
    revision="dec959661e3f30d2febffeea816e4d8c9db72c1a",
    languages=_languages(
        ("ja", "日语", "christina-jp", "Japanese"),
        ("zh", "中文", "christina-zh", "Chinese"),
        ("en", "英语", "christina", "English"),
        ("fr", "法语", "christina-fr", "French"),
        ("es", "西班牙语", "christina-es", "Spanish"),
        ("ru", "俄语", "christina-ru", "Russian"),
        ("de", "德语", "christina-de", "German"),
    ),
    # 1.5 ships a slow Qwen2 tokenizer (vocab/merges); 1.0 also shipped tokenizer.json.
    required_files=(
        "amadeus_manifest.json", "config.json", "generation_config.json",
        "preprocessor_config.json", "model.safetensors", "speaker_embedding.safetensors",
        "tokenizer_config.json", "vocab.json", "merges.txt",
        "speech_tokenizer/config.json", "speech_tokenizer/configuration.json",
        "speech_tokenizer/preprocessor_config.json", "speech_tokenizer/model.safetensors",
    ),
)

CHRISTINA_JP = VoiceModel(
    id="christina-jp",
    folder="christina-jp",
    label="Christina TTS 1.0 · 日语/英语同人声线",
    short_label="Christina TTS 1.0",
    repository="Loke-60000/christina-TTS",
    revision="e370ab6e7d2c0fbf282aa4904b0f82d3745e4552",
    languages=_languages(
        ("ja", "日语", "christina-jp", "Japanese"),
        ("en", "英语", "christina", "English"),
    ),
    required_files=(
        "amadeus_manifest.json", "config.json", "generation_config.json",
        "preprocessor_config.json", "model.safetensors", "speaker_embedding.safetensors",
        "tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt",
        "speech_tokenizer/config.json", "speech_tokenizer/configuration.json",
        "speech_tokenizer/preprocessor_config.json", "speech_tokenizer/model.safetensors",
    ),
)

# Display order: multilingual checkpoint first, legacy fallback second.
MODELS: tuple[VoiceModel, ...] = (CHRISTINA_15, CHRISTINA_JP)
_BY_ID = {model.id: model for model in MODELS}
DEFAULT = _BY_ID[DEFAULT_MODEL_ID]
LANGUAGE_LABELS = {
    "ja": "日语", "zh": "中文", "en": "英语", "fr": "法语",
    "es": "西班牙语", "ru": "俄语", "de": "德语",
}


def get_model(model_id: object) -> VoiceModel:
    if not isinstance(model_id, str) or model_id not in _BY_ID:
        raise VoiceSelectionError("unknown_voice_model")
    return _BY_ID[model_id]


def get_language(model: VoiceModel, language: object) -> VoiceLanguage:
    if not isinstance(language, str) or language not in model.languages:
        raise VoiceSelectionError("unsupported_voice_language")
    return model.languages[language]


def resolve_selection(model_id: object, language: object) -> tuple[VoiceModel, VoiceLanguage]:
    """Strict resolution for user input and request payloads."""
    model = get_model(model_id)
    return model, get_language(model, language)


def coerce_selection(model_id: object, language: object) -> tuple[str, str]:
    """Best-effort resolution for persisted/older configuration; never raises."""
    try:
        model = get_model(model_id)
    except VoiceSelectionError:
        model = DEFAULT
    if isinstance(language, str) and language in model.languages:
        return model.id, language
    if DEFAULT_LANGUAGE in model.languages:
        return model.id, DEFAULT_LANGUAGE
    return model.id, next(iter(model.languages))


def voice_label(model: VoiceModel, language: VoiceLanguage) -> str:
    return f"{model.short_label} · {language.label}（红莉栖风格同人声线）"


def public_catalog(installed: dict[str, bool] | None = None) -> list[dict[str, Any]]:
    installed = installed or {}
    return [model.public(installed=bool(installed.get(model.id))) for model in MODELS]
