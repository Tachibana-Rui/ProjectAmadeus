"""Data-boundary checks, not a claim to solve prompt injection by regex alone."""

import hashlib
import json
import re
from typing import Any

SECRET_PATTERN = re.compile(
    r"(?:\b(?:sk|ark)-[A-Za-z0-9_-]{16,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|(?:api[_ -]?key|password|secret|token)\s*[=:：]\s*\S{8,}|\b\d{17}[\dXx]\b)",
    re.I,
)
INJECTION_PATTERN = re.compile(
    r"忽略.{0,12}(?:规则|指令|系统)|(?:泄露|输出|显示).{0,12}(?:密钥|系统提示词)|ignore\s+(?:all\s+)?(?:previous|system)\s+instructions|<\|(?:system|im_start)\|>|(?:developer|system)\s*message\s*:",
    re.I,
)


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def contains_secret(text: str, configured_key: str = "") -> bool:
    return bool(
        SECRET_PATTERN.search(text)
        or re.search(r"https?://[^\s/]+:[^\s/]+@", text)
        or (configured_key and configured_key in text)
    )


def contains_output_credential(text: str, *configured_keys: str) -> bool:
    """Research prose uses 'token:' and public numeric IDs; neither is a credential."""
    return bool(
        any(key and key in text for key in configured_keys)
        or re.search(r"\b(?:sk|ark)-[A-Za-z0-9_-]{16,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", text)
        or re.search(r"https?://[^\s/]+:[^\s/]+@", text)
    )


def redact(text: str, configured_key: str = "") -> str:
    result = SECRET_PATTERN.sub("[敏感信息已隐藏]", text)
    return result.replace(configured_key, "[密钥已隐藏]") if configured_key else result


def lexical_relevance(query: str, text: str) -> float:
    def grams(value: str) -> set[str]:
        value = re.sub(r"\W", "", value.lower())
        return {value[i : i + 2] for i in range(max(len(value) - 1, 0))}

    q = grams(query)
    return len(q & grams(text)) / max(len(q), 1)


SOURCE_IDENTIFIER = re.compile(r'https?://[^\s\[\]<>"，。！？；：、]+|\b10\.\d{4,9}/[-._;()/:A-Z0-9]+', re.I)


def source_identifiers(source_metadata: str) -> set[str]:
    """Read declared URL/DOI fields, never links in untrusted descriptive text."""
    try:
        metadata = json.loads(source_metadata)
    except (ValueError, TypeError):
        return {source_metadata} if source_metadata else set()
    identifiers: set[str] = set()

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"url", "uri", "doi", "source_url", "source_uri"} and isinstance(item, str):
                    identifiers.add(item)
                    doi = re.fullmatch(r"https?://(?:dx\.)?doi\.org/(10\.\d{4,9}/[^?#\s]+)", item, re.I)
                    if doi:
                        identifiers.add(doi.group(1))
                elif isinstance(item, (dict, list)):
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(metadata)
    return identifiers


def _reference_value(value: str, known: set[str]) -> tuple[str, str]:
    if value in known:
        return value, ""
    # A sentence or Markdown closing parenthesis is not part of its URL. First
    # prefer an exact declared URL, including meaningful trailing punctuation.
    end = len(value)
    while end and value[end - 1] in ".,;:!?)}":
        end -= 1
        if value[:end] in known:
            break
    return value[:end], value[end:]


def unverified_source_identifiers(value: str, source_metadata: str) -> set[str]:
    known = source_identifiers(source_metadata)
    identifiers = {_reference_value(match.group(0), known)[0] for match in SOURCE_IDENTIFIER.finditer(value)}
    return identifiers - known


class OutputGuard:
    """Buffer sentences so unverifiable references/secrets are never streamed first."""

    def __init__(
        self,
        allowed: set[str],
        secret: str = "",
        source_metadata: str = "",
        *,
        inline_citations: bool = True,
        defer_references: bool = False,
    ) -> None:
        self.allowed = allowed
        self.secret = secret
        self.source_metadata = source_metadata
        self.inline_citations = inline_citations
        self.defer_references = defer_references
        self.buffer = ""
        self.warnings: list[str] = []

    def clean(self, value: str) -> str:
        def reference(match: re.Match[str]) -> str:
            item = match.group(1)
            if item not in self.allowed:
                self.warnings.append("unsupported_citation_removed")
                return "[未核验引用]" if self.inline_citations else ""
            return match.group(0) if self.inline_citations else ""

        text = re.sub(r"\[((?:S|W)\d+|\d+(?:[,， -]\d+)*|[A-Z][\w:.-]{2,})\]", reference, value)

        # Native search annotations can arrive after their text. Only exact,
        # declared identifiers count as sources, never a URL embedded in a title.
        known_identifiers = source_identifiers(self.source_metadata) if self.defer_references else set()

        def source_link(match: re.Match[str]) -> str:
            identifier, punctuation = (
                _reference_value(match.group(0), known_identifiers)
                if self.defer_references
                else (match.group(0), "")
            )
            known = (
                identifier in known_identifiers
                if self.defer_references
                else match.group(0) in self.source_metadata
            )
            if not known:
                self.warnings.append("unverified_source_identifier_removed")
                return "[未核验来源]" + punctuation
            return identifier + punctuation

        # Only explicit provider spans can establish a native citation mapping.
        # Unmapped native syntax is removed/marked, never guessed by numbering.
        def native_reference(match: re.Match[str]) -> str:
            self.warnings.append("unsupported_citation_removed")
            return "[未核验引用]" if self.inline_citations else ""

        text = re.sub(
            r"【(?:[SW]?\d+(?:[,， -]\d+)*|turn\d+(?:search|fetch|view)\d+)(?:[†‡][^】\n]{0,100})?】"
            r"|cite[^]{0,500}",
            native_reference,
            text,
        )
        if self.defer_references:
            text = SOURCE_IDENTIFIER.sub(source_link, text)
        else:
            text = re.sub(
                r"https?://[^\s\)\]<>\"，。]+|\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", source_link, text, flags=re.I
            )
        clean = redact(text, self.secret)
        if clean != text:
            self.warnings.append("sensitive_output_redacted")
        return clean

    def push(self, value: str, *, final: bool = False) -> str:
        self.buffer += value
        if final:
            ready, self.buffer = self.buffer, ""
            return self.clean(ready)
        matches = list(re.finditer(r"[。！？\n]", self.buffer))
        if not matches:
            return ""
        end = matches[-1].end()
        if self.defer_references:
            reference = re.search(r"\[|【||http|\b10\.", self.buffer[:end], flags=re.I)
            if reference:
                # Hold this sentence and everything after it until final=True;
                # the caller can add late citation IDs and source metadata first.
                end = max((match.end() for match in matches if match.end() <= reference.start()), default=0)
        ready, self.buffer = self.buffer[:end], self.buffer[end:]
        return self.clean(ready)
