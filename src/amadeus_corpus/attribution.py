"""Evidence-based dialogue speaker attribution.

The module deliberately prefers ``unknown`` over a confident-looking guess.  It
uses only the source text and auditable heuristics; an optional LLM review layer
can consume the resulting review queue later.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re
from typing import Iterable

from .models import (
    AttributionEvidence,
    CorpusIssue,
    CorpusSegment,
    IssueSeverity,
    SegmentKind,
    SpeakerCandidate,
    ValidationStatus,
)
from .roster import (
    ALIASES,
    DISPLAY_NAME_BY_ID,
    MAIN_SPEAKER_IDS,
    NARRATOR_SPEAKER_ID,
    SPEAKER_BY_ID,
    UNKNOWN_SPEAKER_ID,
)


SPEECH_VERB_PATTERN = re.compile(
    r"(?:说道|说完|说着|说了|说(?=[，。：“])|问道|问了|问(?=[，。：“])|"
    r"答道|回答|叫道|叫喊|喊道|嚷道|吼道|嘟囔|低声说|大声说|开口|"
    r"出声|反驳|解释|抗议|宣告|自言自语|念道|接着说|继续说|边说)"
)
FIRST_PERSON_CONFIRM_PATTERN = re.compile(
    r"(?:我说完|我这样说|我这么说|听到我的话|听到了我的话|我的话|我的辨解|我的辩解)"
)
FIRST_PERSON_SUBJECT_PATTERN = re.compile(
    r"(?:^|[，。！？])我(?:立刻|马上|随即|不由得|忍不住|大声|低声|小声|"
    r"静静地|冷冷地|笑着|继续|接着|故意|假装|自嘲似的|嘀嘀咕咕地|"
    r"干咳了一声|边){0,4}(?:说道|说完|说着|说了|说(?=[，。：“])|问道|"
    r"问了|回答|叫喊|喊道|吼道|嘟囔|开口|出声|宣告|自言自语|边说)"
)
NONVERBAL_PATTERN = re.compile(
    r"(?:点了点头|点头|摇了摇头|摇头|耸了耸肩|笑(?:了|着|起来)?|"
    r"哭(?:了|着|起来)?|叹(?:了口气|气)|瞪(?:了|着)?|低下头|抬起头|"
    r"红了脸|脸红|皱眉|歪起头|垂下肩膀|看着我|望着我)"
)


def _add_score(
    scores: dict[str, float],
    reasons: dict[str, list[str]],
    evidence: list[AttributionEvidence],
    speaker_id: str,
    weight: float,
    evidence_type: str,
    detail: str,
    context_segment_id: str | None = None,
) -> None:
    old = scores.get(speaker_id, 0.0)
    # Preserve the strongest signal and allow corroborating evidence to add a
    # small, bounded lift without pretending the signals are independent.
    scores[speaker_id] = min(0.999, max(old, weight) + min(old, weight) * 0.12)
    reasons[speaker_id].append(detail)
    evidence.append(
        AttributionEvidence(
            evidence_type=evidence_type,
            detail=detail,
            weight=weight,
            context_segment_id=context_segment_id,
        )
    )


def _alias_mentions(text: str) -> list[tuple[str, str, int]]:
    occupied: list[tuple[int, int]] = []
    mentions: list[tuple[str, str, int]] = []
    for alias, speaker_id in ALIASES:
        if len(alias) == 1 and alias != "绹":
            continue
        for match in re.finditer(re.escape(alias), text):
            span = match.span()
            if any(span[0] < end and span[1] > start for start, end in occupied):
                continue
            occupied.append(span)
            mentions.append((alias, speaker_id, span[0]))
    return sorted(mentions, key=lambda item: item[2])


def _lexical_evidence(
    record: CorpusSegment,
    scores: dict[str, float],
    reasons: dict[str, list[str]],
    evidence: list[AttributionEvidence],
) -> None:
    text = record.text
    rules: list[tuple[str, float, str, bool]] = [
        ("faris_nyannyan", 0.99, "Faris sentence-final 喵 style", bool(re.search(r"喵(?:[。！？!?…～~]|$)", text))),
        ("shiina_mayuri", 0.99, "Mayuri self-reference 真由喜", "真由喜" in text),
        ("amane_suzuha", 0.99, "Suzuha address 冈伦叔叔", "冈伦叔叔" in text),
        ("okabe_rintaro", 0.99, "Okabe catchphrase El Psy Congroo", bool(re.search(r"El[ ·]?Psy[ ·]?Congroo", text, re.IGNORECASE))),
        ("okabe_rintaro", 0.97, "Okabe Steins Gate catchphrase", "命运石之门的选择" in text),
        ("okabe_rintaro", 0.96, "Okabe self-reference 本大爷", "本大爷" in text),
        ("okabe_rintaro", 0.98, "Okabe self-identification as Hououin Kyouma", bool(re.search(r"(?:我是|我现在是).{0,8}凤凰院凶真", text))),
        ("okabe_rintaro", 0.88, "Okabe Organization role-play language", "机关" in text),
        ("okabe_rintaro", 0.96, "Okabe telephone opening 是我", bool(re.match(r"^……?是我(?:[。。，]|$)", text))),
        ("dr_nakabachi", 0.99, "Nakabachi self-identification", "我是中钵博士" in text),
        ("announcer", 0.92, "event announcer formula", bool(re.search(r"各位.{0,24}(?:光临|欢迎)|请他登场", text))),
        ("female_staff", 0.91, "venue staff instruction", bool(re.search(r"请不要靠近|记者见面会将按照预定", text))),
        ("makise_kurisu", 0.79, "Kurisu characteristic retort", bool(re.search(r"(?:变态|HENTAI|hentai)", text, re.IGNORECASE))),
    ]
    if "冈伦叔叔" not in text and re.search(
        r"(?:^|[，。！？])冈伦(?:冈伦)?(?:[，。！？～~]|$)", text
    ):
        rules.append(("shiina_mayuri", 0.82, "Mayuri-style 冈伦 address", True))
    if "克里斯蒂娜" in text or "我的助手" in text:
        rules.append(("okabe_rintaro", 0.80, "Okabe nickname/address for Kurisu", True))
    for speaker_id, weight, detail, matches in rules:
        if matches:
            _add_score(
                scores,
                reasons,
                evidence,
                speaker_id,
                weight,
                "utterance_style",
                detail,
                record.segment_id,
            )


def _nearest_named_speaker_before(
    records: list[CorpusSegment], index: int, max_records: int = 24, max_lines: int = 6
) -> tuple[str, str, str] | None:
    target = records[index]
    for context_index in range(index - 1, max(-1, index - max_records - 1), -1):
        context = records[context_index]
        if target.source_line - context.source_line > max_lines:
            break
        if context.kind is not SegmentKind.NARRATION:
            continue
        mentions = _alias_mentions(context.text)
        if mentions:
            alias, speaker_id, _ = mentions[-1]
            return alias, speaker_id, context.segment_id
    return None


def _context_evidence(
    records: list[CorpusSegment],
    index: int,
    scores: dict[str, float],
    reasons: dict[str, list[str]],
    evidence: list[AttributionEvidence],
) -> None:
    target = records[index]
    contexts: list[tuple[str, int, CorpusSegment]] = []

    # A prefix on the same physical line introduces the following quote.  A
    # prefix on an earlier line usually describes the previous quote, so it is
    # deliberately excluded.
    for context_index in range(index - 1, max(-1, index - 5), -1):
        context = records[context_index]
        if context.kind is SegmentKind.DIALOGUE:
            break
        if context.source_line != target.source_line:
            break
        contexts.append(("before", index - context_index, context))

    # Narration immediately following a quote commonly contains its attribution.
    for context_index in range(index + 1, min(len(records), index + 6)):
        context = records[context_index]
        if context.kind is SegmentKind.DIALOGUE:
            break
        if context.source_line - target.source_line > 3:
            break
        contexts.append(("after", context_index - index, context))

    for relation, distance, context in contexts:
        same_line = context.source_line == target.source_line
        text = context.text

        if relation == "after" and FIRST_PERSON_CONFIRM_PATTERN.search(text):
            weight = 0.99 if same_line else max(0.86, 0.96 - 0.04 * (distance - 1))
            _add_score(
                scores,
                reasons,
                evidence,
                "okabe_rintaro",
                weight,
                "narration_speech_cue",
                f"{relation} narration explicitly refers to Okabe's words",
                context.segment_id,
            )
        elif FIRST_PERSON_SUBJECT_PATTERN.search(text[:48]):
            weight = 0.97 if same_line else max(0.84, 0.94 - 0.04 * (distance - 1))
            _add_score(
                scores,
                reasons,
                evidence,
                "okabe_rintaro",
                weight,
                "narration_speech_cue",
                f"{relation} narration begins with first-person narrator and a speech verb",
                context.segment_id,
            )

        if relation == "after" and re.match(r"^[她他][^。！？]{0,28}", text) and SPEECH_VERB_PATTERN.search(text[:36]):
            resolved = _nearest_named_speaker_before(records, index)
            if resolved is not None:
                alias, speaker_id, source_segment_id = resolved
                _add_score(
                    scores,
                    reasons,
                    evidence,
                    speaker_id,
                    0.91 if distance == 1 else 0.86,
                    "pronoun_speech_cue",
                    f"following narration attributes speech via pronoun resolved to {alias}",
                    source_segment_id,
                )

        mentions = _alias_mentions(text)
        for alias, speaker_id, position in mentions:
            local = text[position : position + len(alias) + 28]
            speech_match = SPEECH_VERB_PATTERN.search(local)
            bridge = local[len(alias) : speech_match.start()] if speech_match else ""
            explicit_speech = bool(
                speech_match
                and len(bridge) <= 16
                and not re.search(r"[我你他她它]", bridge)
            )
            nonverbal = bool(NONVERBAL_PATTERN.search(local))
            begins_subject = position <= 3
            if explicit_speech:
                weight = 0.98 if same_line else max(0.82, 0.95 - 0.05 * (distance - 1))
                detail = f"{relation} narration links {alias} to a speech verb"
                evidence_type = "named_speech_cue"
            elif same_line and begins_subject:
                weight = 0.92
                detail = f"same-line narration begins with {alias} {relation} the quote"
                evidence_type = "same_line_subject"
            elif relation == "after" and distance == 1 and begins_subject and nonverbal:
                weight = 0.56
                detail = f"adjacent narration describes {alias}'s reaction/action"
                evidence_type = "named_action_cue"
            elif relation == "after" and distance == 1 and begins_subject:
                weight = 0.52
                detail = f"adjacent narration begins with {alias}"
                evidence_type = "nearby_named_subject"
            else:
                continue
            _add_score(
                scores,
                reasons,
                evidence,
                speaker_id,
                weight,
                evidence_type,
                detail,
                context.segment_id,
            )


def _rank_candidates(
    scores: dict[str, float], reasons: dict[str, list[str]]
) -> list[SpeakerCandidate]:
    return [
        SpeakerCandidate(
            speaker_id=speaker_id,
            display_name=DISPLAY_NAME_BY_ID[speaker_id],
            score=round(score, 4),
            reasons=reasons.get(speaker_id, [])[:8],
        )
        for speaker_id, score in sorted(
            scores.items(), key=lambda item: (-item[1], item[0])
        )[:5]
    ]


class CharacterNgramModel:
    """Small, dependency-free style model trained only on strong anchors."""

    def __init__(self, min_documents: int = 20, alpha: float = 0.25) -> None:
        self.min_documents = min_documents
        self.alpha = alpha
        self.counts: dict[str, Counter[str]] = {}
        self.totals: dict[str, int] = {}
        self.vocabulary: set[str] = set()

    @staticmethod
    def _features(text: str) -> list[str]:
        compact = re.sub(r"[\s，。！？!?…、~～—─“”『』（）()\[\]]+", "", text)
        features: list[str] = []
        for width in (1, 2, 3):
            features.extend(
                f"{width}:{compact[index:index + width]}"
                for index in range(max(0, len(compact) - width + 1))
            )
        return features

    def fit(self, records: Iterable[CorpusSegment]) -> None:
        documents: dict[str, list[str]] = defaultdict(list)
        for record in records:
            if (
                record.kind is SegmentKind.DIALOGUE
                and record.speaker_id in MAIN_SPEAKER_IDS
                and record.speaker_confidence >= 0.9
                and len(record.text) >= 4
            ):
                documents[record.speaker_id].append(record.text)
        for speaker_id, texts in documents.items():
            if len(texts) < self.min_documents:
                continue
            counts: Counter[str] = Counter()
            for text in texts:
                counts.update(self._features(text))
            self.counts[speaker_id] = counts
            self.totals[speaker_id] = sum(counts.values())
            self.vocabulary.update(counts)

    def predict(self, text: str) -> dict[str, float]:
        features = self._features(text)
        if not features or not self.counts:
            return {}
        vocabulary_size = max(1, len(self.vocabulary))
        log_scores: dict[str, float] = {}
        feature_counts = Counter(features)
        for speaker_id, counts in self.counts.items():
            denominator = self.totals[speaker_id] + self.alpha * vocabulary_size
            log_probability = 0.0
            for feature, frequency in feature_counts.items():
                probability = (counts.get(feature, 0) + self.alpha) / denominator
                log_probability += frequency * math.log(probability)
            log_scores[speaker_id] = log_probability / sum(feature_counts.values())
        maximum = max(log_scores.values())
        exponentials = {
            speaker_id: math.exp((score - maximum) * 8.0)
            for speaker_id, score in log_scores.items()
        }
        total = sum(exponentials.values())
        return {speaker_id: value / total for speaker_id, value in exponentials.items()}


def _assign_from_scores(
    record: CorpusSegment,
    scores: dict[str, float],
    reasons: dict[str, list[str]],
    evidence: list[AttributionEvidence],
    method: str,
) -> CorpusSegment:
    candidates = _rank_candidates(scores, reasons)
    if not candidates:
        return record.model_copy(
            update={
                "candidates": [],
                "evidence": evidence,
                "validation_status": ValidationStatus.NEEDS_REVIEW,
            }
        )
    top = candidates[0]
    second_score = candidates[1].score if len(candidates) > 1 else 0.0
    margin = top.score - second_score
    if top.score >= 0.82 and margin >= 0.08:
        status = ValidationStatus.VALID
        speaker_id = top.speaker_id
    else:
        status = ValidationStatus.NEEDS_REVIEW
        speaker_id = UNKNOWN_SPEAKER_ID
    return record.model_copy(
        update={
            "speaker_id": speaker_id,
            "speaker_name": DISPLAY_NAME_BY_ID[speaker_id],
            "speaker_confidence": top.score if speaker_id != UNKNOWN_SPEAKER_ID else 0.0,
            "attribution_method": method if speaker_id != UNKNOWN_SPEAKER_ID else "unresolved",
            "candidates": candidates,
            "evidence": evidence,
            "validation_status": status,
        }
    )


def attribute_speakers(records: list[CorpusSegment]) -> list[CorpusSegment]:
    """Attribute dialogue speakers in two auditable passes."""

    attributed: list[CorpusSegment] = []
    for index, record in enumerate(records):
        if record.kind is not SegmentKind.DIALOGUE or record.validation_status is ValidationStatus.INVALID:
            attributed.append(record)
            continue
        scores: dict[str, float] = {}
        reasons: dict[str, list[str]] = defaultdict(list)
        evidence: list[AttributionEvidence] = []
        _lexical_evidence(record, scores, reasons, evidence)
        _context_evidence(records, index, scores, reasons, evidence)
        attributed.append(
            _assign_from_scores(record, scores, reasons, evidence, "rule_evidence")
        )

    style_model = CharacterNgramModel()
    style_model.fit(attributed)
    refined: list[CorpusSegment] = []
    for record in attributed:
        if (
            record.kind is not SegmentKind.DIALOGUE
            or record.validation_status is ValidationStatus.INVALID
            or record.speaker_confidence >= 0.82
            or len(record.text) < 5
        ):
            refined.append(record)
            continue
        scores = {candidate.speaker_id: candidate.score for candidate in record.candidates}
        reasons: dict[str, list[str]] = defaultdict(list)
        for candidate in record.candidates:
            reasons[candidate.speaker_id].extend(candidate.reasons)
        evidence = list(record.evidence)
        predictions = style_model.predict(record.text)
        for speaker_id, probability in sorted(
            predictions.items(), key=lambda item: item[1], reverse=True
        )[:3]:
            # Style evidence remains medium confidence by construction.
            weight = min(0.76, 0.42 + probability * 0.36)
            _add_score(
                scores,
                reasons,
                evidence,
                speaker_id,
                weight,
                "character_ngram_style",
                f"character n-gram style probability={probability:.3f}",
                record.segment_id,
            )
        refined.append(
            _assign_from_scores(record, scores, reasons, evidence, "rule_plus_style")
        )
    return refined


def apply_overrides(
    records: list[CorpusSegment], override_path: Path | None
) -> list[CorpusSegment]:
    """Apply reviewed speaker labels from an append-friendly JSONL file."""

    if override_path is None or not override_path.exists():
        return records
    overrides: dict[str, dict[str, object]] = {}
    with override_path.open("r", encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            payload = json.loads(line)
            segment_id = str(payload["segment_id"])
            speaker_id = str(payload["speaker_id"])
            if speaker_id not in SPEAKER_BY_ID and speaker_id != UNKNOWN_SPEAKER_ID:
                raise ValueError(
                    f"Unknown speaker_id {speaker_id!r} in {override_path}:{line_number}"
                )
            overrides[segment_id] = payload

    result: list[CorpusSegment] = []
    seen: set[str] = set()
    for record in records:
        payload = overrides.get(record.segment_id)
        if payload is None:
            result.append(record)
            continue
        seen.add(record.segment_id)
        speaker_id = str(payload["speaker_id"])
        if speaker_id == UNKNOWN_SPEAKER_ID:
            result.append(record)
            continue
        confidence = float(payload.get("confidence", 1.0))
        method = str(payload.get("method", "manual_override"))
        issue = CorpusIssue(
            code="speaker_override_applied",
            severity=IssueSeverity.INFO,
            message=f"Speaker label supplied by {method}.",
        )
        result.append(
            record.model_copy(
                update={
                    "speaker_id": speaker_id,
                    "speaker_name": DISPLAY_NAME_BY_ID[speaker_id],
                    "speaker_confidence": confidence,
                    "attribution_method": method,
                    "issues": [*record.issues, issue],
                    "validation_status": (
                        ValidationStatus.VALID
                        if confidence >= 0.8
                        else ValidationStatus.NEEDS_REVIEW
                    ),
                }
            )
        )
    missing = set(overrides) - seen
    if missing:
        sample = ", ".join(sorted(missing)[:5])
        raise ValueError(f"Override segment IDs not present in corpus: {sample}")
    return result
