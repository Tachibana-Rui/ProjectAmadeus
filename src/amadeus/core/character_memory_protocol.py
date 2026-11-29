"""Strip bounded final memory updates before dialogue reaches history or TTS.

These are short final memory records, never model reasoning tokens. The
application still validates content and authorization before storing them.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MEMORY_OPEN = "[[amadeus_memory]]"
MEMORY_CLOSE = "[[/amadeus_memory]]"
MEMORY_MAX_CHARS = 4096
MEMORY_MAX_ENTRIES = 3
_FAMILY = "[[amadeus_memory"
_FAMILY_PATTERN = re.compile(re.escape(_FAMILY), re.IGNORECASE | re.ASCII)


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    key: str = Field(min_length=1, max_length=80, pattern=r"^[\w.:-]+$")
    kind: Literal["fact", "experience", "preference"]
    text: str = Field(min_length=1, max_length=300)
    source: Literal["character_reflection"] = "character_reflection"


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entries: list[_Entry] = Field(max_length=MEMORY_MAX_ENTRIES)


class CharacterMemoryFilter:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.buffer = ""
        self.private = False
        self.invalid = False
        self.finished = False
        self.entries: list[dict[str, str]] = []

    def discard(self) -> None:
        self.buffer = ""
        self.entries = []
        self.invalid = self.private = self.finished = True

    def push(self, text: str, *, final: bool = False) -> str:
        if self.finished:
            return ""
        self.buffer += text
        visible = ""
        if not self.private:
            # Detect case variants before releasing dialogue, but _parse still
            # accepts only the exact canonical envelope. Regex preserves the
            # original offsets even when earlier Unicode text changes length
            # under lower()/casefold().
            match = _FAMILY_PATTERN.search(self.buffer)
            if match is not None:
                index = match.start()
                visible, self.buffer = self.buffer[:index], self.buffer[index:]
                self.private = True
            else:
                hold = max(
                    (
                        size
                        for size in range(1, len(_FAMILY))
                        if self.buffer[-size:].lower() == _FAMILY[:size]
                    ),
                    default=0,
                )
                visible = self.buffer[:-hold] if hold else self.buffer
                self.buffer = self.buffer[-hold:] if hold else ""
        if self.private and len(self.buffer) > MEMORY_MAX_CHARS + len(MEMORY_OPEN) + len(MEMORY_CLOSE):
            self.invalid = True
            self.buffer = ""
        if final:
            if self.private and not self.invalid:
                self.entries = self._parse()
            self.buffer = ""
            self.finished = True
        return visible

    def _parse(self) -> list[dict[str, str]]:
        if not self.buffer.startswith(MEMORY_OPEN):
            return []
        closing = self.buffer.find(MEMORY_CLOSE, len(MEMORY_OPEN))
        if closing < 0 or self.buffer[closing + len(MEMORY_CLOSE) :].strip():
            return []
        raw = self.buffer[len(MEMORY_OPEN) : closing]
        if len(raw) > MEMORY_MAX_CHARS:
            return []
        try:

            def invalid_constant(value):
                raise ValueError("invalid_json_constant")

            value = json.loads(raw, parse_constant=invalid_constant)
            parsed = _Envelope.model_validate(value)
            return [entry.model_dump() for entry in parsed.entries]
        except (ValueError, TypeError, RecursionError, ValidationError):
            return []
