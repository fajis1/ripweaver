"""Saved movie findings, reversible decisions, and original timeline ranges."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Annotated, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Millis = Annotated[int, Field(strict=True, ge=0, le=43_200_000)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
FindingId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
Category = Literal["profanity", "sexual_dialogue", "sexual_scene"]
Action = Literal["mute", "skip"]
Decision = Literal["restore", "mute", "skip"]
SkipTransition = Literal["cut", "dip_to_black", "dissolve"]
MAX_JSON_BYTES = 4 * 1024 * 1024
_BAD_REPLACEMENT_RE = re.compile(r'[\\/:*?"<>|\r\n\x00-\x1f\x7f]')


def _normalize_replacement_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(str(value).strip().split())
    if not cleaned:
        return None
    if len(cleaned) > 60:
        raise ValueError("Replacement text must be 60 characters or fewer")
    if _BAD_REPLACEMENT_RE.search(cleaned):
        raise ValueError("Replacement text contains disallowed characters")
    return cleaned


class FamilyFilterError(RuntimeError):
    """A path-free error suitable for the user-facing boundary."""


class FamilyRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Span(FamilyRecord):
    start_ms: Millis
    end_ms: Millis

    @model_validator(mode="after")
    def positive_length(self) -> Span:
        if self.start_ms >= self.end_ms:
            raise ValueError("Each interval must have a positive length")
        return self


class Finding(Span):
    finding_id: FindingId
    category: Category
    uncertain: Annotated[bool, Field(strict=True)]


class FamilyEvidence(FamilyRecord):
    mode: Literal["family-filter-evidence"]
    schema_version: Literal[1]
    source_sha256: Digest
    duration_ms: Annotated[Millis, Field(gt=0)]
    audio_stream_index: Annotated[int, Field(strict=True, ge=0, le=255)]
    completed_categories: tuple[Category, ...]
    findings: Annotated[tuple[Finding, ...], Field(max_length=5000)]

    @model_validator(mode="after")
    def validate_findings(self) -> FamilyEvidence:
        if len({entry.finding_id for entry in self.findings}) != len(self.findings):
            raise ValueError("Finding IDs must be unique")
        if any(entry.end_ms > self.duration_ms for entry in self.findings):
            raise ValueError("A finding extends beyond the movie")
        if len(set(self.completed_categories)) != len(self.completed_categories):
            raise ValueError("Completed categories must be unique")
        return self


class Override(FamilyRecord):
    decision: Decision
    finding_id: FindingId | None = None
    span: Span | None = None
    replacement_text: Annotated[str | None, Field(default=None, max_length=60)] = None
    voice_ref_spans: Annotated[tuple[Span, ...], Field(default=(), max_length=20)] = ()
    transition: SkipTransition | None = None
    transition_ms: Annotated[
        int | None, Field(default=None, strict=True, ge=100, le=2000)
    ] = None

    @model_validator(mode="after")
    def has_target(self) -> Override:
        if self.finding_id is None:
            if self.decision != "restore" or self.span is None:
                raise ValueError("A standalone interval must be a range restore")
        elif self.decision == "restore" and self.span is not None:
            raise ValueError("Restore a finding by ID, or restore a range")
        cleaned = _normalize_replacement_text(self.replacement_text)
        if cleaned is not None and self.decision != "mute":
            raise ValueError("Replacement text is only valid for mute overrides")
        if cleaned != self.replacement_text:
            object.__setattr__(self, "replacement_text", cleaned)
        if self.voice_ref_spans and self.decision != "mute":
            raise ValueError("Voice reference spans are only valid for mute overrides")
        if cleaned is None and self.voice_ref_spans:
            object.__setattr__(self, "voice_ref_spans", ())
        if (
            self.transition is not None or self.transition_ms is not None
        ) and self.decision != "skip":
            raise ValueError("Transition settings are only valid for skip overrides")
        if self.transition == "cut" and self.transition_ms is not None:
            object.__setattr__(self, "transition_ms", None)
        return self


class FamilyRevision(FamilyRecord):
    mode: Literal["family-filter-revision"] = "family-filter-revision"
    schema_version: Literal[1] = 1
    evidence: FamilyEvidence
    include_profanity: Annotated[bool, Field(strict=True)] = False
    overrides: Annotated[tuple[Override, ...], Field(max_length=5000)] = ()

    @model_validator(mode="after")
    def validate_overrides(self) -> FamilyRevision:
        ids = {
            entry.finding_id
            for entry in self.evidence.findings
            if self.category_enabled(entry.category)
        }
        for override in self.overrides:
            if override.finding_id is not None and override.finding_id not in ids:
                raise ValueError(
                    "The override refers to an unknown or disabled finding"
                )
            if override.span and override.span.end_ms > self.evidence.duration_ms:
                raise ValueError("The override extends beyond the movie")
            if any(
                ref.end_ms > self.evidence.duration_ms
                for ref in override.voice_ref_spans
            ):
                raise ValueError("A voice reference span extends beyond the movie")
        return self

    def category_enabled(self, category: Category) -> bool:
        return category != "profanity" or self.include_profanity

    @property
    def incomplete_categories(self) -> tuple[Category, ...]:
        required: tuple[Category, ...] = (
            "sexual_dialogue",
            "sexual_scene",
            "profanity",
        )
        return tuple(
            category
            for category in required
            if self.category_enabled(category)
            and category not in self.evidence.completed_categories
        )

    def revise(self, override: Override) -> FamilyRevision:
        return FamilyRevision(
            evidence=self.evidence,
            include_profanity=self.include_profanity,
            overrides=(*self.overrides, override),
        )


class Edit(Span):
    action: Action
    replacement_text: Annotated[str | None, Field(default=None, max_length=60)] = None
    voice_ref_spans: Annotated[tuple[Span, ...], Field(default=(), max_length=20)] = ()
    transition: SkipTransition | None = None
    transition_ms: Annotated[
        int | None, Field(default=None, strict=True, ge=100, le=2000)
    ] = None


def _merge(spans: list[Span]) -> list[Span]:
    merged: list[Span] = []
    for span in sorted(spans, key=lambda part: (part.start_ms, part.end_ms)):
        if merged and span.start_ms <= merged[-1].end_ms:
            before = merged.pop()
            span = Span(
                start_ms=before.start_ms, end_ms=max(before.end_ms, span.end_ms)
            )
        merged.append(span)
    return merged


def _merge_skip_edits(edits: list[Edit]) -> list[Edit]:
    merged: list[Edit] = []
    for edit in sorted(edits, key=lambda part: (part.start_ms, part.end_ms)):
        if merged and edit.start_ms <= merged[-1].end_ms:
            before = merged.pop()
            if edit.transition is not None:
                tr = edit.transition
                tr_ms = None if tr == "cut" else (edit.transition_ms or before.transition_ms)
            elif before.transition is not None:
                tr = before.transition
                tr_ms = None if tr == "cut" else (before.transition_ms or edit.transition_ms)
            else:
                tr = None
                tr_ms = edit.transition_ms if edit.transition_ms is not None else before.transition_ms
            edit = Edit(
                start_ms=before.start_ms,
                end_ms=max(before.end_ms, edit.end_ms),
                action="skip",
                transition=tr,
                transition_ms=tr_ms,
            )
        merged.append(edit)
    return merged


def _merge_mute_edits(edits: list[Edit]) -> list[Edit]:
    merged: list[Edit] = []
    for edit in sorted(edits, key=lambda part: (part.start_ms, part.end_ms)):
        if merged and edit.start_ms <= merged[-1].end_ms:
            before = merged.pop()
            b_rep = before.replacement_text
            e_rep = edit.replacement_text
            if b_rep and e_rep and b_rep.casefold() != e_rep.casefold():
                rep = None
                refs: tuple[Span, ...] = ()
            else:
                rep = b_rep or e_rep
                if b_rep and not e_rep:
                    refs = before.voice_ref_spans
                elif e_rep and not b_rep:
                    refs = edit.voice_ref_spans
                else:
                    refs = edit.voice_ref_spans or before.voice_ref_spans
                if rep is None:
                    refs = ()
            edit = Edit(
                start_ms=before.start_ms,
                end_ms=max(before.end_ms, edit.end_ms),
                action="mute",
                replacement_text=rep,
                voice_ref_spans=refs,
            )
        merged.append(edit)
    return merged


def _subtract(span: Span, exclusions: list[Span]) -> list[Span]:
    remaining = []
    start = span.start_ms
    for other in exclusions:
        if other.end_ms <= start:
            continue
        if other.start_ms >= span.end_ms:
            break
        if other.start_ms > start:
            remaining.append(Span(start_ms=start, end_ms=other.start_ms))
        start = other.end_ms
    if start < span.end_ms:
        remaining.append(Span(start_ms=start, end_ms=span.end_ms))
    return remaining


def finding_edits(revision: FamilyRevision) -> dict[str, Edit | None]:
    """Keep provenance at the finding level for individual restores."""
    overrides = {row.finding_id: row for row in revision.overrides if row.finding_id}
    edits: dict[str, Edit | None] = {}
    for row in revision.evidence.findings:
        if not revision.category_enabled(row.category):
            continue
        override = overrides.get(row.finding_id)
        action = "skip" if row.uncertain or row.category == "sexual_scene" else "mute"
        if override and override.decision == "restore":
            edits[row.finding_id] = None
            continue
        if override:
            action = override.decision
        span = override.span if override and override.span else row
        rep = override.replacement_text if (override and action == "mute") else None
        refs = (
            override.voice_ref_spans
            if (override and action == "mute" and rep is not None)
            else ()
        )
        tr = override.transition if (override and action == "skip") else None
        tr_ms = (
            override.transition_ms
            if (override and action == "skip" and tr != "cut")
            else None
        )
        edits[row.finding_id] = Edit(
            start_ms=span.start_ms,
            end_ms=span.end_ms,
            action=action,
            replacement_text=rep,
            voice_ref_spans=refs,
            transition=tr,
            transition_ms=tr_ms,
        )
    return edits


def effective_edits(revision: FamilyRevision) -> tuple[Edit, ...]:
    edits = [edit for edit in finding_edits(revision).values() if edit is not None]
    restores = _merge([
        row.span for row in revision.overrides if row.finding_id is None and row.span
    ])
    skips = _merge_skip_edits([edit for edit in edits if edit.action == "skip"])
    mutes = _merge_mute_edits([edit for edit in edits if edit.action == "mute"])
    mute_exclusions = _merge([*restores, *skips])
    result: list[Edit] = [
        Edit(
            start_ms=part.start_ms,
            end_ms=part.end_ms,
            action="skip",
            transition=skip_edit.transition,
            transition_ms=skip_edit.transition_ms,
        )
        for skip_edit in skips
        for part in _subtract(skip_edit, restores)
    ]
    for mute_edit in mutes:
        parts = _subtract(mute_edit, mute_exclusions)
        for part in parts:
            unchanged = (
                part.start_ms == mute_edit.start_ms and part.end_ms == mute_edit.end_ms
            )
            result.append(
                Edit(
                    start_ms=part.start_ms,
                    end_ms=part.end_ms,
                    action="mute",
                    replacement_text=mute_edit.replacement_text if unchanged else None,
                    voice_ref_spans=mute_edit.voice_ref_spans if unchanged else (),
                )
            )
    return tuple(sorted(result, key=lambda edit: edit.start_ms))


def build_edits(
    revision: FamilyRevision, *, allow_incomplete: bool = False
) -> tuple[Edit, ...]:
    if not allow_incomplete and revision.incomplete_categories:
        raise FamilyFilterError(
            "Incomplete analysis: " + ", ".join(revision.incomplete_categories)
        )
    edits = effective_edits(revision)
    skips = [edit.end_ms - edit.start_ms for edit in edits if edit.action == "skip"]
    if (
        max(skips, default=0) > 600_000
        or sum(skips) * 4 > revision.evidence.duration_ms
    ):
        raise FamilyFilterError("Skips exceed policy limits; review the intervals")
    if len(skips) > 100:
        raise FamilyFilterError("More than 100 skip intervals; review the intervals")
    return edits


Record = TypeVar("Record", bound=FamilyRecord)


def load_record(path: Path, schema: type[Record]) -> tuple[Record, str]:
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise FamilyFilterError("Family filter JSON exceeds the size limit")
        return schema.model_validate_json(raw), hashlib.sha256(raw).hexdigest()
    except ValidationError as exc:
        raise FamilyFilterError("Invalid family filter JSON") from exc
    except OSError as exc:
        raise FamilyFilterError("Could not read family filter JSON") from exc


def write_record(path: Path, record: FamilyRecord, *, compact: bool = False) -> str:
    raw = (
        record.model_dump_json(indent=None if compact else 2, by_alias=True) + "\n"
    ).encode("utf-8")
    if len(raw) > MAX_JSON_BYTES:
        raise FamilyFilterError("Family filter JSON exceeds the size limit")
    try:
        with path.open("xb") as output:
            output.write(raw)
    except OSError as exc:
        raise FamilyFilterError(
            "Could not create a new family filter revision"
        ) from exc
    return hashlib.sha256(raw).hexdigest()
