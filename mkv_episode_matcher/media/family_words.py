"""Use saved CrisperWhisper and Nyra timings for exact phrase matching."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Annotated, Literal

from pydantic import Field, model_validator

from mkv_episode_matcher.media.family_filter import (
    Digest,
    FamilyEvidence,
    FamilyFilterError,
    FamilyRecord,
    Finding,
    Millis,
)

Seconds = Annotated[float, Field(ge=0, le=43_200, allow_inf_nan=False)]
WordCategory = Literal["sexual_dialogue", "profanity"]
TOKEN = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
_TERM_ID = re.compile(r"term-(\d+)-(\d+)-(sexual_dialogue|profanity)")


class WordTiming(FamilyRecord):
    text: Annotated[str, Field(min_length=1, max_length=512)]
    start: Seconds
    end: Seconds
    nyra_timing: Annotated[dict[str, Seconds] | None, Field(alias="nyraTiming")] = None

    @property
    def aligned(self) -> bool:
        return self.start < self.end and self.nyra_timing == {
            "start": self.start,
            "end": self.end,
        }


class WordTimeline(FamilyRecord):
    mode: Literal["family-filter-words"]
    schema_version: Literal[1]
    source_sha256: Digest
    duration_ms: Annotated[Millis, Field(gt=0)]
    audio_stream_index: Annotated[int, Field(strict=True, ge=0, le=255)]
    words: Annotated[tuple[WordTiming, ...], Field(max_length=100_000)]

    @model_validator(mode="after")
    def validate_timeline(self) -> WordTimeline:
        previous = 0.0
        for word in self.words:
            if not previous <= word.start <= word.end <= self.duration_ms / 1000:
                raise ValueError("Words must be ordered and inside the source duration")
            previous = word.start
        return self


class PhraseRule(FamilyRecord):
    phrase: Annotated[str, Field(min_length=1, max_length=120)]
    category: WordCategory


class WordPolicy(FamilyRecord):
    mode: Literal["family-filter-word-policy"]
    schema_version: Literal[1]
    rules: Annotated[tuple[PhraseRule, ...], Field(max_length=500)]


def _tokens(text: str) -> list[str]:
    return TOKEN.findall(text.casefold().replace("’", "'"))


def _match_windows(timeline: WordTimeline, policy: WordPolicy):
    rules = defaultdict(set)
    for rule in policy.rules:
        tokens = _tokens(rule.phrase)
        if not tokens or len(tokens) > 12:
            raise FamilyFilterError(
                "Each phrase rule must have between one and 12 words"
            )
        rules[tokens[0]].add((tuple(tokens), rule.category))
    indexed = [
        (token, index)
        for index, word in enumerate(timeline.words)
        for token in _tokens(word.text)
    ]
    tokens = [token for token, _ in indexed]
    matches = set()
    for offset, token in enumerate(tokens):
        for phrase, category in rules.get(token, ()):
            if tokens[offset : offset + len(phrase)] != list(phrase):
                continue
            first = indexed[offset][1]
            last = indexed[offset + len(phrase) - 1][1]
            if timeline.words[last].end - timeline.words[first].start <= 8:
                matches.add((first, last, category))
    return sorted(matches)


def _word_finding(
    timeline: WordTimeline, first: int, last: int, category: WordCategory
) -> Finding:
    words = timeline.words[first : last + 1]
    uncertain = not all(word.aligned for word in words)
    padding_ms = 500 if uncertain else 30
    start = math.floor(min(word.start for word in words) * 1000) - padding_ms
    end = math.ceil(max(word.end for word in words) * 1000) + padding_ms
    return Finding(
        finding_id=f"term-{first}-{last}-{category}",
        category=category,
        start_ms=max(0, start),
        end_ms=min(timeline.duration_ms, end),
        uncertain=uncertain,
    )


def _check_binding(evidence: FamilyEvidence, *timelines: WordTimeline) -> None:
    binding = ("source_sha256", "duration_ms", "audio_stream_index")
    if any(
        getattr(evidence, key) != getattr(timeline, key)
        for timeline in timelines
        for key in binding
    ):
        raise FamilyFilterError(
            "Word analysis and scene findings must match the same source and track"
        )


def _tightened(
    finding: Finding, original: WordTimeline, refined: WordTimeline
) -> Finding:
    term = _TERM_ID.fullmatch(finding.finding_id)
    if term is not None:
        first, last = int(term[1]), int(term[2])
        if term[3] == finding.category and 0 <= first <= last < len(refined.words):
            return _word_finding(refined, first, last, finding.category)
    if finding.category == "sexual_scene":
        return finding
    inside = [
        index
        for index, word in enumerate(original.words)
        if word.start * 1000 >= finding.start_ms - 50
        and word.end * 1000 <= finding.end_ms + 50
    ]
    if not inside or not all(refined.words[index].aligned for index in inside):
        return finding
    # Alignment tightens timing only. It never clears semantic uncertainty.
    padding = 500 if finding.uncertain else 30
    start = math.floor(min(refined.words[i].start for i in inside) * 1000) - padding
    end = math.ceil(max(refined.words[i].end for i in inside) * 1000) + padding
    return Finding(
        finding_id=finding.finding_id,
        category=finding.category,
        start_ms=max(0, start),
        end_ms=min(refined.duration_ms, end),
        uncertain=finding.uncertain,
    )


def refine_evidence_findings(
    evidence: FamilyEvidence, original: WordTimeline, refined: WordTimeline
) -> FamilyEvidence:
    """Tighten dialogue findings using Nyra timings added after analysis."""
    _check_binding(evidence, original, refined)
    if len(original.words) != len(refined.words):
        raise FamilyFilterError("Refined words do not match the original timeline")
    findings = tuple(_tightened(row, original, refined) for row in evidence.findings)
    return FamilyEvidence.model_validate({
        **evidence.model_dump(),
        "findings": findings,
    })


def add_word_findings(
    evidence: FamilyEvidence, timeline: WordTimeline, policy: WordPolicy
) -> FamilyEvidence:
    _check_binding(evidence, timeline)
    findings = tuple(
        _word_finding(timeline, first, last, category)
        for first, last, category in _match_windows(timeline, policy)
    )
    # A wordlist augments contextual and visual results without claiming
    # that either analysis completed.
    return FamilyEvidence.model_validate({
        **evidence.model_dump(),
        "findings": (*evidence.findings, *findings),
    })
