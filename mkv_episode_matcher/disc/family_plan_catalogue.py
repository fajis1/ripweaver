"""Privacy-bounded Family Review planning choices, durable outbox, and apply helpers."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from mkv_episode_matcher.core.datetime_compat import UTC
from mkv_episode_matcher.disc.catalogue_contributions import (
    CatalogueContributionStore,
)
from mkv_episode_matcher.media.family_filter import (
    Action,
    Category,
    Digest,
    FamilyEvidence,
    FamilyFilterError,
    FamilyRevision,
    Finding,
    FindingId,
    Millis,
    Override,
    Span,
    effective_edits,
    finding_edits,
)

_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16}$")
_CONTENT_HASH_RE = re.compile(r"^[0-9A-F]{32}$")
_SOURCE_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_TIER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_STAGING_DISC_RE = re.compile(r"(?i)--disc-\d+-([0-9a-f]{16})-title-(\d+)")
_STAGING_FALLBACK_RE = re.compile(r"(?i)(?:^|[-_])([0-9a-f]{16})-title-(\d+)")
_ALLOWED_CATEGORIES: tuple[Category, ...] = (
    "profanity",
    "sexual_dialogue",
    "sexual_scene",
)
_MAX_PLAN_BYTES = 4 * 1024 * 1024


class FamilyPlanError(RuntimeError):
    """A path- and transcript-free Family plan validation or outbox error."""


class _StrictPlanModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class FamilyPlanRange(_StrictPlanModel):
    start_ms: Millis
    end_ms: Millis

    @model_validator(mode="after")
    def _positive_length(self) -> FamilyPlanRange:
        if self.start_ms >= self.end_ms:
            raise ValueError("Range must have positive length")
        return self


class FamilyPlanEdit(FamilyPlanRange):
    action: Action


class FamilyPlanDecision(_StrictPlanModel):
    finding_id: FindingId
    category: Category
    modality: Literal["audio", "video"]
    tier: str | None = None
    uncertain: bool
    original_start_ms: Millis
    original_end_ms: Millis
    final_decision: Literal["restore", "mute", "skip", "disabled"]
    final_start_ms: Millis | None = None
    final_end_ms: Millis | None = None
    user_modified: bool
    source: Literal["ai_finding", "manual"]

    @model_validator(mode="after")
    def _validate_decision(self) -> FamilyPlanDecision:
        if self.original_start_ms >= self.original_end_ms:
            raise ValueError("Original span must have positive length")
        if self.tier is not None and _TIER_RE.fullmatch(self.tier) is None:
            raise ValueError("Tier token is invalid")
        if self.final_decision in ("restore", "disabled"):
            if self.final_start_ms is not None or self.final_end_ms is not None:
                raise ValueError("Restored or disabled decisions must omit final spans")
        else:
            if self.final_start_ms is None or self.final_end_ms is None:
                raise ValueError("Active mute/skip decisions require final spans")
            if self.final_start_ms >= self.final_end_ms:
                raise ValueError("Final span must have positive length")
        return self


class FamilyPlanPayload(_StrictPlanModel):
    schema_version: Literal[1] = 1
    mode: Literal["ripweaver-family-plan"] = "ripweaver-family-plan"
    disc_fingerprint: str
    content_hash: str | None = None
    title_index: int | None = Field(default=None, strict=True, ge=0, le=9999)
    source_file: str | None = None
    segment_map: tuple[str, ...] = ()
    media_type: Literal["dvd", "bluray", "uhd"] | None = None
    media_title: str | None = Field(default=None, max_length=300)
    media_year: int | None = Field(default=None, strict=True, ge=1880, le=2100)
    duration_ms: int = Field(gt=0, le=43_200_000, strict=True)
    completed_categories: tuple[Category, ...]
    include_profanity: bool
    revision_sha256: Digest
    decisions: tuple[FamilyPlanDecision, ...] = Field(max_length=5000)
    range_restores: tuple[FamilyPlanRange, ...] = Field(default=(), max_length=500)
    effective_edits: tuple[FamilyPlanEdit, ...] = Field(default=(), max_length=5000)

    def _validate_identity_fields(self) -> None:
        if _FINGERPRINT_RE.fullmatch(self.disc_fingerprint) is None:
            raise ValueError("disc_fingerprint must be 16 lowercase hex characters")
        if (
            self.content_hash is not None
            and _CONTENT_HASH_RE.fullmatch(self.content_hash) is None
        ):
            raise ValueError("content_hash must be 32 uppercase hex characters")
        if (
            self.source_file is not None
            and _SOURCE_FILE_RE.fullmatch(self.source_file) is None
        ):
            raise ValueError("source_file token is invalid")
        if any(_SEGMENT_RE.fullmatch(part) is None for part in self.segment_map):
            raise ValueError("segment_map contains an invalid token")
        if self.media_title is not None and (
            "/" in self.media_title or "\\" in self.media_title
        ):
            raise ValueError("media_title must not contain path separators")

    def _validate_timeline_bounds(self) -> None:
        if len(set(self.completed_categories)) != len(self.completed_categories):
            raise ValueError("completed_categories must be unique")
        if len({d.finding_id for d in self.decisions}) != len(self.decisions):
            raise ValueError("decision finding_id values must be unique")
        for row in self.decisions:
            if row.original_end_ms > self.duration_ms or (
                row.final_end_ms is not None and row.final_end_ms > self.duration_ms
            ):
                raise ValueError("decision span exceeds duration_ms")
        if any(item.end_ms > self.duration_ms for item in self.range_restores):
            raise ValueError("range_restore exceeds duration_ms")
        if any(edit.end_ms > self.duration_ms for edit in self.effective_edits):
            raise ValueError("effective_edit exceeds duration_ms")

    @model_validator(mode="after")
    def _validate_payload(self) -> FamilyPlanPayload:
        self._validate_identity_fields()
        self._validate_timeline_bounds()
        return self


@dataclass(frozen=True)
class DiscPlanBinding:
    disc_fingerprint: str
    content_hash: str | None = None
    title_index: int | None = None
    source_file: str | None = None
    segment_map: tuple[str, ...] = ()
    media_type: Literal["dvd", "bluray", "uhd"] | None = None
    release_name: str | None = None


@dataclass(frozen=True)
class PendingFamilyPlan:
    payload_sha256: str
    disc_fingerprint: str
    payload: dict[str, object]
    attempt_count: int


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_plan_sha256(payload: dict[str, object]) -> str:
    """Return the stable SHA-256 digest of a canonicalized Family Plan dict."""

    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _normalize_tier(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        return None
    cleaned = cleaned[:32]
    return cleaned if _TIER_RE.fullmatch(cleaned) else None


def _normalize_media_title(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("\\", " ").replace("/", " ")
    cleaned = re.sub(r"\s+", " ", cleaned)[:300].strip()
    return cleaned or None


def extract_disc_binding_from_source_path(
    source_path: Path | None,
    catalogue_store: CatalogueContributionStore | None = None,
) -> DiscPlanBinding | None:
    """Extract a path-free disc fingerprint/title binding from a RipWeaver MKV name."""

    if source_path is None:
        return None
    stem = source_path.stem
    match = _STAGING_DISC_RE.search(stem) or _STAGING_FALLBACK_RE.search(stem)
    if match is None:
        return None
    fingerprint = match.group(1).lower()
    title_index = int(match.group(2))
    content_hash: str | None = None
    source_file: str | None = None
    segment_map: tuple[str, ...] = ()
    media_type: Literal["dvd", "bluray", "uhd"] | None = None
    release_name: str | None = None
    if catalogue_store is not None:
        snapshot = catalogue_store.snapshot_by_fingerprint(fingerprint)
        if snapshot is not None:
            content_hash = snapshot.content_hash
            if snapshot.media_type in ("dvd", "bluray", "uhd"):
                media_type = snapshot.media_type  # type: ignore[assignment]
            release_name = _normalize_media_title(snapshot.release_name)
            for title in snapshot.titles:
                if title.title_index == title_index:
                    source_file = title.source_file
                    segment_map = title.segment_map
                    break
    return DiscPlanBinding(
        disc_fingerprint=fingerprint,
        content_hash=content_hash,
        title_index=title_index,
        source_file=source_file,
        segment_map=segment_map,
        media_type=media_type,
        release_name=release_name,
    )


def validate_family_plan_payload(payload: dict[str, object]) -> dict[str, object]:
    """Strictly validate and normalize a path- and transcript-free Family Plan dict."""

    try:
        model = FamilyPlanPayload.model_validate(payload)
    except ValidationError as exc:
        raise FamilyPlanError("Family plan payload failed strict validation") from exc
    encoded = model.model_dump(mode="json")
    if len(_canonical_json(encoded).encode("utf-8")) > _MAX_PLAN_BYTES:
        raise FamilyPlanError("Family plan payload exceeds the 4 MiB limit")
    return encoded


def build_family_plan_payload(
    revision: FamilyRevision,
    *,
    revision_sha256: str,
    disc_fingerprint: str,
    content_hash: str | None = None,
    title_index: int | None = None,
    source_file: str | None = None,
    segment_map: tuple[str, ...] = (),
    media_type: Literal["dvd", "bluray", "uhd"] | None = None,
    media_title: str | None = None,
    media_year: int | None = None,
    metadata_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, object]:
    """Project an approved FamilyRevision into a privacy-safe server payload."""

    norm_fp = disc_fingerprint.strip().lower()
    if _FINGERPRINT_RE.fullmatch(norm_fp) is None:
        raise FamilyPlanError("Disc fingerprint must be 16 lowercase hex characters")
    norm_rev = revision_sha256.strip().lower()
    if _SHA256_RE.fullmatch(norm_rev) is None:
        raise FamilyPlanError("Revision SHA-256 must be 64 lowercase hex characters")
    norm_hash = (
        content_hash.strip().upper()
        if isinstance(content_hash, str) and content_hash.strip()
        else None
    )
    meta = metadata_map or {}
    decisions_map = finding_edits(revision)
    override_map = {row.finding_id: row for row in revision.overrides if row.finding_id}
    decisions: list[FamilyPlanDecision] = []
    for row in revision.evidence.findings:
        enabled = revision.category_enabled(row.category)
        resolved = decisions_map.get(row.finding_id)
        override = override_map.get(row.finding_id)
        tier = _normalize_tier(meta.get(row.finding_id, {}).get("tier"))
        modality: Literal["audio", "video"] = (
            "video" if row.category == "sexual_scene" else "audio"
        )
        source_kind: Literal["ai_finding", "manual"] = (
            "manual" if row.finding_id.startswith("manual-") else "ai_finding"
        )
        if not enabled:
            final_decision: Literal["restore", "mute", "skip", "disabled"] = "disabled"
            final_start, final_end = None, None
        elif resolved is None:
            final_decision = "restore"
            final_start, final_end = None, None
        else:
            final_decision = resolved.action
            final_start, final_end = resolved.start_ms, resolved.end_ms
        decisions.append(
            FamilyPlanDecision(
                finding_id=row.finding_id,
                category=row.category,
                modality=modality,
                tier=tier,
                uncertain=row.uncertain,
                original_start_ms=row.start_ms,
                original_end_ms=row.end_ms,
                final_decision=final_decision,
                final_start_ms=final_start,
                final_end_ms=final_end,
                user_modified=override is not None or source_kind == "manual",
                source=source_kind,
            )
        )

    range_restores = tuple(
        FamilyPlanRange(start_ms=row.span.start_ms, end_ms=row.span.end_ms)
        for row in revision.overrides
        if row.finding_id is None and row.decision == "restore" and row.span is not None
    )
    eff_edits = tuple(
        FamilyPlanEdit(start_ms=edit.start_ms, end_ms=edit.end_ms, action=edit.action)
        for edit in effective_edits(revision)
    )
    model = FamilyPlanPayload(
        disc_fingerprint=norm_fp,
        content_hash=norm_hash,
        title_index=title_index,
        source_file=source_file,
        segment_map=tuple(segment_map),
        media_type=media_type,
        media_title=_normalize_media_title(media_title),
        media_year=media_year,
        duration_ms=revision.evidence.duration_ms,
        completed_categories=revision.evidence.completed_categories,
        include_profanity=revision.include_profanity,
        revision_sha256=norm_rev,
        decisions=tuple(decisions),
        range_restores=range_restores,
        effective_edits=eff_edits,
    )
    return validate_family_plan_payload(model.model_dump(mode="json"))


def _clamp_span(start_ms: int, end_ms: int, duration_ms: int) -> Span | None:
    clamped_start = max(0, min(start_ms, duration_ms))
    clamped_end = max(0, min(end_ms, duration_ms))
    if clamped_start >= clamped_end:
        return None
    return Span(start_ms=clamped_start, end_ms=clamped_end)


def revision_from_family_plan(  # noqa: C901 - reconstructs strict FamilyRevision safely
    plan: dict[str, object],
    *,
    source_sha256: str,
    duration_ms: int,
    audio_stream_index: int,
    max_duration_delta_ms: int = 2000,
) -> FamilyRevision:
    """Reconstruct a reversible FamilyRevision from a validated Family Plan dict."""

    norm_sha = source_sha256.strip().lower()
    if _SHA256_RE.fullmatch(norm_sha) is None:
        raise FamilyFilterError("Source SHA-256 digest is invalid")
    if duration_ms <= 0:
        raise FamilyFilterError("Source duration must be positive")
    plan_duration = plan.get("duration_ms")
    if (
        not isinstance(plan_duration, int)
        or isinstance(plan_duration, bool)
        or plan_duration <= 0
    ):
        raise FamilyFilterError("Family plan is missing a valid duration_ms")
    if abs(plan_duration - duration_ms) > max_duration_delta_ms:
        raise FamilyFilterError(
            "Family plan duration does not match this cut "
            f"(plan {plan_duration / 1000:.1f}s vs source {duration_ms / 1000:.1f}s)"
        )

    findings: list[Finding] = []
    overrides: list[Override] = []
    include_profanity = bool(plan.get("include_profanity", False))
    completed_raw = plan.get("completed_categories")
    if isinstance(completed_raw, list) and completed_raw:
        completed = tuple(cat for cat in completed_raw if cat in _ALLOWED_CATEGORIES)
    else:
        completed = _ALLOWED_CATEGORIES

    raw_decisions = plan.get("decisions")
    if isinstance(raw_decisions, list) and raw_decisions:
        validated = validate_family_plan_payload(plan)
        for row in validated["decisions"]:  # type: ignore[index]
            orig = _clamp_span(
                row["original_start_ms"], row["original_end_ms"], duration_ms
            )
            if orig is None:
                continue
            category: Category = row["category"]
            findings.append(
                Finding(
                    finding_id=row["finding_id"],
                    category=category,
                    uncertain=bool(row["uncertain"]),
                    start_ms=orig.start_ms,
                    end_ms=orig.end_ms,
                )
            )
            if category == "profanity" and not include_profanity:
                continue
            decision = row["final_decision"]
            if decision == "restore":
                overrides.append(
                    Override(
                        decision="restore", finding_id=row["finding_id"], span=None
                    )
                )
            elif decision in ("mute", "skip"):
                final_span = _clamp_span(
                    row["final_start_ms"], row["final_end_ms"], duration_ms
                )
                if final_span is not None:
                    overrides.append(
                        Override(
                            decision=decision,
                            finding_id=row["finding_id"],
                            span=final_span,
                        )
                    )
        for restore in validated["range_restores"]:  # type: ignore[index]
            span = _clamp_span(restore["start_ms"], restore["end_ms"], duration_ms)
            if span is not None:
                overrides.append(
                    Override(decision="restore", finding_id=None, span=span)
                )
    else:
        raw_edits = plan.get("effective_edits")
        if not isinstance(raw_edits, list):
            raise FamilyFilterError(
                "Family plan must include decisions or effective_edits"
            )
        for idx, item in enumerate(raw_edits, start=1):
            if not isinstance(item, dict):
                raise FamilyFilterError("Family plan effective_edits entry is invalid")
            action = item.get("action")
            start = item.get("start_ms")
            end = item.get("end_ms")
            if (
                action not in ("mute", "skip")
                or not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
            ):
                raise FamilyFilterError("Family plan effective_edits entry is invalid")
            span = _clamp_span(start, end, duration_ms)
            if span is None:
                continue
            fid = f"plan-{idx:04d}"
            category = "sexual_scene" if action == "skip" else "sexual_dialogue"
            findings.append(
                Finding(
                    finding_id=fid,
                    category=category,
                    uncertain=False,
                    start_ms=span.start_ms,
                    end_ms=span.end_ms,
                )
            )
            overrides.append(Override(decision=action, finding_id=fid, span=span))

    evidence = FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256=norm_sha,
        duration_ms=duration_ms,
        audio_stream_index=audio_stream_index,
        completed_categories=completed or _ALLOWED_CATEGORIES,
        findings=tuple(findings),
    )
    return FamilyRevision(
        evidence=evidence,
        include_profanity=include_profanity,
        overrides=tuple(overrides),
    )


class FamilyPlanStore:
    """Private SQLite ledger and retryable outbox for path-free Family Plans."""

    def __init__(self, database_path: Path):
        self.database_path = database_path.resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS family_plan_outbox (
                    payload_sha256 TEXT PRIMARY KEY,
                    disc_fingerprint TEXT NOT NULL,
                    content_hash TEXT,
                    title_index INTEGER,
                    duration_ms INTEGER NOT NULL,
                    media_title TEXT,
                    media_year INTEGER,
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    next_attempt_at TEXT NOT NULL,
                    last_error_type TEXT,
                    submission_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_family_plan_outbox_pending
                    ON family_plan_outbox(state, next_attempt_at);
                CREATE INDEX IF NOT EXISTS ix_family_plan_outbox_fingerprint
                    ON family_plan_outbox(disc_fingerprint, title_index);
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    def record_plan(
        self,
        payload: dict[str, object],
        *,
        queue_for_upload: bool = False,
    ) -> dict[str, object]:
        validated = validate_family_plan_payload(payload)
        encoded = _canonical_json(validated)
        payload_sha256 = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        disc_fp = str(validated["disc_fingerprint"])
        title_index = validated.get("title_index")
        now = self._now()
        target_state = "pending" if queue_for_upload else "local_only"

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if queue_for_upload:
                if isinstance(title_index, int):
                    connection.execute(
                        """
                        UPDATE family_plan_outbox
                        SET state = 'superseded', updated_at = ?
                        WHERE disc_fingerprint = ?
                            AND title_index = ?
                            AND state = 'pending'
                            AND payload_sha256 != ?
                        """,
                        (now, disc_fp, title_index, payload_sha256),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE family_plan_outbox
                        SET state = 'superseded', updated_at = ?
                        WHERE disc_fingerprint = ?
                            AND title_index IS NULL
                            AND state = 'pending'
                            AND payload_sha256 != ?
                        """,
                        (now, disc_fp, payload_sha256),
                    )
            existing = connection.execute(
                "SELECT state, submission_id FROM family_plan_outbox "
                "WHERE payload_sha256 = ?",
                (payload_sha256,),
            ).fetchone()
            submission_id: str | None = None
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO family_plan_outbox (
                        payload_sha256, disc_fingerprint, content_hash, title_index,
                        duration_ms, media_title, media_year, payload_json, state,
                        attempt_count, next_attempt_at, last_error_type, submission_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, NULL, ?, ?)
                    """,
                    (
                        payload_sha256,
                        disc_fp,
                        validated.get("content_hash"),
                        title_index,
                        validated["duration_ms"],
                        validated.get("media_title"),
                        validated.get("media_year"),
                        encoded,
                        target_state,
                        now,
                        now,
                        now,
                    ),
                )
                final_state = target_state
            else:
                current_state = str(existing["state"])
                submission_id = existing["submission_id"]
                if queue_for_upload and current_state in ("local_only", "superseded"):
                    connection.execute(
                        """
                        UPDATE family_plan_outbox
                        SET state = 'pending', attempt_count = 0,
                            next_attempt_at = ?, last_error_type = NULL,
                            updated_at = ?
                        WHERE payload_sha256 = ?
                        """,
                        (now, now, payload_sha256),
                    )
                    final_state = "pending"
                else:
                    final_state = current_state
            connection.commit()

        eff_edits = validated.get("effective_edits")
        edit_count = len(eff_edits) if isinstance(eff_edits, list) else 0
        decisions = validated.get("decisions")
        decision_count = len(decisions) if isinstance(decisions, list) else 0
        return {
            "payload_sha256": payload_sha256,
            "disc_fingerprint": disc_fp,
            "content_hash": validated.get("content_hash"),
            "title_index": title_index,
            "duration_ms": validated["duration_ms"],
            "media_title": validated.get("media_title"),
            "media_year": validated.get("media_year"),
            "state": final_state,
            "submission_id": submission_id,
            "decision_count": decision_count,
            "effective_edit_count": edit_count,
            "include_profanity": validated.get("include_profanity"),
        }

    def pending(self, *, limit: int = 1) -> tuple[PendingFamilyPlan, ...]:
        if not 1 <= limit <= 100:
            raise FamilyPlanError("Family plan outbox limit is invalid")
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT payload_sha256, disc_fingerprint, payload_json, attempt_count
                FROM family_plan_outbox
                WHERE state = 'pending' AND next_attempt_at <= ?
                ORDER BY created_at LIMIT ?
                """,
                (self._now(), limit),
            ).fetchall()
        return tuple(
            PendingFamilyPlan(
                payload_sha256=row["payload_sha256"],
                disc_fingerprint=row["disc_fingerprint"],
                payload=json.loads(row["payload_json"]),
                attempt_count=int(row["attempt_count"]),
            )
            for row in rows
        )

    def mark_sent(
        self, payload_sha256: str, *, submission_id: str | None = None
    ) -> None:
        safe_id = (
            submission_id.strip()[:120]
            if isinstance(submission_id, str) and submission_id.strip()
            else None
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE family_plan_outbox
                SET state = 'sent', last_error_type = NULL,
                    submission_id = COALESCE(?, submission_id), updated_at = ?
                WHERE payload_sha256 = ? AND state = 'pending'
                """,
                (safe_id, self._now(), payload_sha256),
            )
            if cursor.rowcount != 1:
                raise FamilyPlanError("Family plan is not pending")
            connection.commit()

    def mark_failed(self, payload_sha256: str, *, error_type: str) -> None:
        safe_error = (
            error_type
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,95}", error_type)
            else "Error"
        )
        with self._connect() as connection:
            row = connection.execute(
                "SELECT attempt_count FROM family_plan_outbox "
                "WHERE payload_sha256 = ? AND state = 'pending'",
                (payload_sha256,),
            ).fetchone()
            if row is None:
                raise FamilyPlanError("Family plan is not pending")
            attempts = int(row["attempt_count"]) + 1
            delay = min(3_600, 30 * (2 ** min(attempts - 1, 7)))
            next_attempt = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
            connection.execute(
                """
                UPDATE family_plan_outbox
                SET attempt_count = ?, next_attempt_at = ?, last_error_type = ?,
                    updated_at = ?
                WHERE payload_sha256 = ?
                """,
                (attempts, next_attempt, safe_error, self._now(), payload_sha256),
            )
            connection.commit()

    def get_payload(self, payload_sha256: str) -> dict[str, object] | None:
        digest = payload_sha256.strip().lower()
        if _SHA256_RE.fullmatch(digest) is None:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM family_plan_outbox WHERE payload_sha256 = ?",
                (digest,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def list_records(
        self, *, disc_fingerprint: str | None = None, limit: int = 100
    ) -> list[dict[str, object]]:
        if not 1 <= limit <= 500:
            raise FamilyPlanError("Family plan listing limit is invalid")
        query = (
            "SELECT payload_sha256, disc_fingerprint, content_hash, title_index, "
            "duration_ms, media_title, media_year, state, attempt_count, "
            "last_error_type, submission_id, created_at, updated_at, payload_json "
            "FROM family_plan_outbox"
        )
        params: list[object] = []
        if disc_fingerprint is not None:
            norm_fp = disc_fingerprint.strip().lower()
            if _FINGERPRINT_RE.fullmatch(norm_fp) is None:
                raise FamilyPlanError("Invalid disc fingerprint filter")
            query += " WHERE disc_fingerprint = ?"
            params.append(norm_fp)
        query += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        items: list[dict[str, object]] = []
        for row in rows:
            parsed = json.loads(row["payload_json"])
            eff_edits = parsed.get("effective_edits")
            decisions = parsed.get("decisions")
            items.append({
                "payload_sha256": row["payload_sha256"],
                "disc_fingerprint": row["disc_fingerprint"],
                "content_hash": row["content_hash"],
                "title_index": row["title_index"],
                "duration_ms": int(row["duration_ms"]),
                "media_title": row["media_title"],
                "media_year": row["media_year"],
                "state": row["state"],
                "attempt_count": int(row["attempt_count"]),
                "last_error_type": row["last_error_type"],
                "submission_id": row["submission_id"],
                "include_profanity": bool(parsed.get("include_profanity", False)),
                "decision_count": len(decisions) if isinstance(decisions, list) else 0,
                "effective_edit_count": (
                    len(eff_edits) if isinstance(eff_edits, list) else 0
                ),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            })
        return items

    def status(self) -> dict[str, int]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT state, COUNT(*) AS count FROM family_plan_outbox GROUP BY state"
            ).fetchall()
        counts = {row["state"]: int(row["count"]) for row in rows}
        local_only = counts.get("local_only", 0)
        pending = counts.get("pending", 0)
        sent = counts.get("sent", 0)
        superseded = counts.get("superseded", 0)
        return {
            "local_only": local_only,
            "pending": pending,
            "sent": sent,
            "superseded": superseded,
            "total": local_only + pending + sent + superseded,
        }
