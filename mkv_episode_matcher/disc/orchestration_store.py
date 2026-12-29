"""SQLite-backed, path-redacted orchestration state and append-only events."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from mkv_episode_matcher.core.datetime_compat import UTC
from mkv_episode_matcher.disc.rip_preview import RipPreview
from mkv_episode_matcher.disc.ripper import RipError

JOB_STATES = {
    "awaiting_review",
    "authorized",
    "queued",
    "running",
    "pause_requested",
    "paused",
    "failed",
    "completed",
    "cancelled",
}
_IDEMPOTENCY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{8,128}")
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_PROFILE_ID_PATTERN = re.compile(r"[a-z][a-z0-9-]{1,47}")
_CONTENT_HINTS = {"tv", "movie", "extras", "mixed"}
_FAMILY_SCAN_MODES = frozenset({
    "guided_vision",
    "coarse_to_fine",
    "split_dialogue_vision",
    "balanced",
    "fast_vision",
    "thorough",
    "audio_only",
})
_WINDOWS_PATH_RE = re.compile(r"(?i)(?:[a-z]:\\|\\\\)")
_UNSET = object()


def _validate_scene_hints(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if len(cleaned) > 256000:
        raise RipError("Scene hints must be 256000 characters or fewer")
    if _WINDOWS_PATH_RE.search(cleaned):
        raise RipError("Scene hints must not contain local filesystem paths")
    return cleaned


def _validate_scan_mode(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    if normalized not in _FAMILY_SCAN_MODES:
        raise RipError("Family scan mode is invalid")
    return normalized


@dataclass(frozen=True)
class OrchestrationJob:
    job_id: str
    plan_sha256: str
    state: str
    created_at: str
    updated_at: str
    authorization_sha256: str | None
    executor_attached: bool
    preview: dict[str, Any]


@dataclass(frozen=True)
class OrchestrationEvent:
    sequence: int
    created_at: str
    event_type: str
    from_state: str | None
    to_state: str
    details: dict[str, Any]


class OrchestrationStore:
    """Own transactional job transitions without storing private filesystem paths."""

    def __init__(self, database_path: Path):
        self.database_path = database_path
        self._schema_lock = threading.Lock()
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def _initialize(self) -> None:
        with self._schema_lock, self._connect() as connection:
            # Dashboard readers must not queue behind frequent progress-event
            # writes from one worker per active optical drive. WAL preserves
            # the same transactional guarantees while allowing those reads to
            # observe the latest committed snapshot concurrently.
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    plan_sha256 TEXT NOT NULL,
                    preview_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    authorization_sha256 TEXT,
                    executor_attached INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS events (
                    job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    sequence INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    PRIMARY KEY (job_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS commands (
                    job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    action TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    resulting_state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, action, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS creation_keys (
                    idempotency_key TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id)
                );
                CREATE TABLE IF NOT EXISTS job_pipeline_settings (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    content_hint TEXT,
                    handbrake_profile_id TEXT,
                    family_scan_mode TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS family_scan_preferences (
                    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL,
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                    scan_mode TEXT,
                    PRIMARY KEY (job_id, fingerprint)
                );
                CREATE TABLE IF NOT EXISTS family_scan_inputs (
                    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL,
                    media_id TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'waiting'
                        CHECK (state IN ('waiting', 'scanning', 'ready', 'failed', 'skipped')),
                    scan_mode TEXT,
                    scene_hints TEXT,
                    PRIMARY KEY (job_id, media_id)
                );
                """
            )
            for table, column in (
                ("job_pipeline_settings", "family_scan_mode"),
                ("family_scan_preferences", "scan_mode"),
                ("family_scan_inputs", "scan_mode"),
                ("family_scan_inputs", "scene_hints"),
            ):
                cols = {
                    row[1]
                    for row in connection.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                }
                if column not in cols:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _validate_idempotency_key(value: str) -> str:
        if _IDEMPOTENCY_PATTERN.fullmatch(value) is None:
            raise RipError("Idempotency key must use 8-128 safe ASCII characters")
        return value

    @staticmethod
    def _validate_sha256(value: str) -> str:
        if _SHA256_PATTERN.fullmatch(value) is None:
            raise RipError("Plan digest must be a lowercase SHA-256")
        return value

    @staticmethod
    def _decode_job(row: sqlite3.Row) -> OrchestrationJob:
        preview = json.loads(row["preview_json"])
        return OrchestrationJob(
            job_id=row["job_id"],
            plan_sha256=row["plan_sha256"],
            state=row["state"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            authorization_sha256=row["authorization_sha256"],
            executor_attached=bool(row["executor_attached"]),
            preview=preview,
        )

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        *,
        job_id: str,
        event_type: str,
        from_state: str | None,
        to_state: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        sequence = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO events (
                job_id, sequence, created_at, event_type, from_state,
                to_state, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                sequence,
                OrchestrationStore._now(),
                event_type,
                from_state,
                to_state,
                json.dumps(details or {}, sort_keys=True, separators=(",", ":")),
            ),
        )

    def create_job(
        self,
        preview: RipPreview,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        """Persist one immutable redacted preview or return its exact retry."""

        key = self._validate_idempotency_key(idempotency_key)
        if preview.execution_authorized is not False:
            raise RipError("Only an unauthorized preview can create a job")
        payload = preview.to_dict()
        serialized = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        )
        if any(
            forbidden in serialized.casefold()
            for forbidden in ('"report_paths"', '"output_root"', '"command"')
        ):
            raise RipError("Preview contains private execution fields")

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT jobs.* FROM creation_keys
                JOIN jobs USING (job_id)
                WHERE creation_keys.idempotency_key = ?
                """,
                (key,),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return self._decode_job(existing)

            job_id = f"rip-{uuid.uuid4().hex}"
            timestamp = self._now()
            connection.execute(
                """
                INSERT INTO jobs (
                    job_id, plan_sha256, preview_json, state,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    self._validate_sha256(preview.plan_sha256),
                    serialized,
                    "awaiting_review",
                    timestamp,
                    timestamp,
                ),
            )
            connection.execute(
                "INSERT INTO creation_keys (idempotency_key, job_id) VALUES (?, ?)",
                (key, job_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job_created",
                from_state=None,
                to_state="awaiting_review",
                details={
                    "drive_count": len(preview.drives),
                    "title_count": len(preview.jobs),
                    "requires_review": preview.requires_review,
                },
            )
            connection.commit()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> OrchestrationJob:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            raise RipError("Orchestration job was not found")
        return self._decode_job(row)

    def get_pipeline_settings(self, job_id: str) -> dict[str, str | None]:
        """Return the latest path-free settings for a job."""

        self.get_job(job_id)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT content_hint, handbrake_profile_id
                FROM job_pipeline_settings WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        if row is None:
            return {
                "content_hint": None,
                "handbrake_profile_id": None,
            }
        return {
            "content_hint": row["content_hint"],
            "handbrake_profile_id": row["handbrake_profile_id"],
        }

    def set_family_scan(
        self,
        job_id: str,
        fingerprint: str,
        enabled: bool,
        *,
        idempotency_key: str,
        scan_mode: Any = _UNSET,
    ) -> None:
        if not re.fullmatch(r"[0-9a-f]{16}", fingerprint):
            raise RipError("Disc fingerprint is invalid")
        mode_value = (
            _validate_scan_mode(scan_mode) if scan_mode is not _UNSET else _UNSET
        )
        key = self._validate_idempotency_key(idempotency_key)
        action = "family-scan"
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None or not self._preview_has_disc_fingerprint(
                self._decode_job(row).preview, fingerprint
            ):
                raise RipError("This rip job did not bind the requested disc")
            if db.execute(
                "SELECT 1 FROM commands WHERE job_id = ? AND action = ? AND idempotency_key = ?",
                (job_id, action, key),
            ).fetchone():
                db.commit()
                return
            settled_opt_out = (
                row["state"] == "completed"
                and not enabled
                and not db.execute(
                    """SELECT 1 FROM family_scan_inputs WHERE job_id = ? AND fingerprint = ?
                   AND state IN ('scanning', 'ready')""",
                    (job_id, fingerprint),
                ).fetchone()
            )
            if not settled_opt_out and row["state"] not in {
                "awaiting_review",
                "authorized",
                "queued",
                "running",
                "pause_requested",
                "paused",
            }:
                raise RipError("The rip has already settled")
            if mode_value is _UNSET:
                db.execute(
                    """INSERT INTO family_scan_preferences (job_id, fingerprint, enabled)
                       VALUES (?, ?, ?)
                       ON CONFLICT(job_id, fingerprint) DO UPDATE SET enabled = excluded.enabled""",
                    (job_id, fingerprint, enabled),
                )
                details: dict[str, Any] = {
                    "disc_fingerprint": fingerprint,
                    "enabled": enabled,
                }
            else:
                db.execute(
                    """INSERT INTO family_scan_preferences (job_id, fingerprint, enabled, scan_mode)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(job_id, fingerprint) DO UPDATE SET
                           enabled = excluded.enabled,
                           scan_mode = excluded.scan_mode""",
                    (job_id, fingerprint, enabled, mode_value),
                )
                details = {
                    "disc_fingerprint": fingerprint,
                    "enabled": enabled,
                    "scan_mode": mode_value,
                }
            self._append_event(
                db,
                job_id=job_id,
                event_type="family_scan_preference_updated",
                from_state=row["state"],
                to_state=row["state"],
                details=details,
            )
            db.execute(
                "INSERT INTO commands VALUES (?, ?, ?, ?, ?)",
                (job_id, action, key, row["state"], self._now()),
            )
            db.commit()

    def register_family_scan_inputs(
        self, job_id: str, inputs: tuple[tuple[str, str], ...]
    ) -> None:
        with self._connect() as db:
            db.executemany(
                """INSERT OR IGNORE INTO family_scan_inputs (job_id, fingerprint, media_id)
                   VALUES (?, ?, ?)""",
                ((job_id, fingerprint, media_id) for fingerprint, media_id in inputs),
            )

    def snapshot_family_scan_default(
        self,
        job: OrchestrationJob,
        enabled: bool,
        *,
        scan_mode: str | None = None,
    ) -> None:
        from pathlib import PurePosixPath

        mode_value = _validate_scan_mode(scan_mode)
        fingerprints = {
            part
            for item in job.preview.get("jobs", [])
            if isinstance(item, dict)
            and isinstance(item.get("staging_destination"), str)
            for part in PurePosixPath(
                item["staging_destination"].replace("\\", "/")
            ).parts
            if re.fullmatch(r"[0-9a-f]{16}", part)
        }
        with self._connect() as db:
            db.executemany(
                """INSERT OR IGNORE INTO family_scan_preferences
                   (job_id, fingerprint, enabled, scan_mode) VALUES (?, ?, ?, ?)""",
                (
                    (job.job_id, fingerprint, enabled, mode_value)
                    for fingerprint in fingerprints
                ),
            )

    def family_scan_modes(self, job_id: str) -> dict[str, str | None]:
        with self._connect() as db:
            return {
                row["fingerprint"]: (
                    str(row["scan_mode"]) if row["scan_mode"] else None
                )
                for row in db.execute(
                    "SELECT fingerprint, scan_mode FROM family_scan_preferences WHERE job_id = ?",
                    (job_id,),
                )
            }

    def set_family_scan_mode_for_disc(
        self,
        job_id: str,
        fingerprint: str,
        scan_mode: str | None,
        *,
        clear_video_overrides: bool = True,
    ) -> bool:
        if not re.fullmatch(r"[0-9a-f]{16}", fingerprint):
            raise RipError("Disc fingerprint is invalid")
        mode_value = _validate_scan_mode(scan_mode)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM family_scan_inputs WHERE job_id = ? AND fingerprint = ?",
                (job_id, fingerprint),
            ).fetchone()
            if exists is None:
                job_row = db.execute(
                    "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                if job_row is None or not self._preview_has_disc_fingerprint(
                    self._decode_job(job_row).preview, fingerprint
                ):
                    db.rollback()
                    return False
            db.execute(
                """INSERT INTO family_scan_preferences (job_id, fingerprint, enabled, scan_mode)
                   VALUES (?, ?, 1, ?)
                   ON CONFLICT(job_id, fingerprint) DO UPDATE SET
                       scan_mode = excluded.scan_mode""",
                (job_id, fingerprint, mode_value),
            )
            if clear_video_overrides:
                db.execute(
                    "UPDATE family_scan_inputs SET scan_mode = NULL "
                    "WHERE job_id = ? AND fingerprint = ?",
                    (job_id, fingerprint),
                )
            db.commit()
            return True

    def set_family_scan_mode_for_video(
        self, job_id: str, media_id: str, scan_mode: str | None
    ) -> bool:
        mode_value = _validate_scan_mode(scan_mode)
        with self._connect() as db:
            updated = db.execute(
                "UPDATE family_scan_inputs SET scan_mode = ? "
                "WHERE job_id = ? AND media_id = ?",
                (mode_value, job_id, media_id),
            ).rowcount
            return updated == 1

    def set_family_scene_hints(
        self, job_id: str, media_id: str, scene_hints: str | None
    ) -> bool:
        hints_value = _validate_scene_hints(scene_hints)
        with self._connect() as db:
            updated = db.execute(
                "UPDATE family_scan_inputs SET scene_hints = ? "
                "WHERE job_id = ? AND media_id = ?",
                (hints_value, job_id, media_id),
            ).rowcount
            return updated == 1

    def get_family_scene_hints(self, job_id: str, media_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT scene_hints FROM family_scan_inputs "
                "WHERE job_id = ? AND media_id = ?",
                (job_id, media_id),
            ).fetchone()
        if row is None or not row["scene_hints"]:
            return None
        return str(row["scene_hints"])

    def resolve_family_scan_mode(
        self, job_id: str, media_id: str, *, default_mode: str = "balanced"
    ) -> tuple[str, str]:
        fallback = _validate_scan_mode(default_mode) or "balanced"
        with self._connect() as db:
            row = db.execute(
                """SELECT input.scan_mode AS video_mode, pref.scan_mode AS disc_mode
                   FROM family_scan_inputs AS input
                   LEFT JOIN family_scan_preferences AS pref
                     ON pref.job_id = input.job_id AND pref.fingerprint = input.fingerprint
                   WHERE input.job_id = ? AND input.media_id = ?""",
                (job_id, media_id),
            ).fetchone()
        if row is None:
            return fallback, "default"
        video_mode = row["video_mode"]
        if video_mode in _FAMILY_SCAN_MODES:
            return str(video_mode), "video"
        disc_mode = row["disc_mode"]
        if disc_mode in _FAMILY_SCAN_MODES:
            return str(disc_mode), "disc"
        return fallback, "default"

    def family_scan_status(self, job_id: str) -> tuple[dict[str, bool], dict[str, str]]:
        with self._connect() as db:
            preferences = {
                row["fingerprint"]: bool(row["enabled"])
                for row in db.execute(
                    "SELECT * FROM family_scan_preferences WHERE job_id = ?", (job_id,)
                )
            }
            states: dict[str, str] = {}
            priority = {
                "skipped": 0,
                "waiting": 1,
                "ready": 2,
                "failed": 3,
                "scanning": 4,
            }
            for row in db.execute(
                "SELECT fingerprint, state FROM family_scan_inputs WHERE job_id = ?",
                (job_id,),
            ):
                key, state = row["fingerprint"], row["state"]
                if priority[state] > priority.get(states.get(key, ""), -1):
                    states[key] = state
        return preferences, states

    def family_scan_candidates(
        self, *, default: bool
    ) -> tuple[tuple[str, str, str], ...]:
        with self._connect() as db:
            return tuple(
                tuple(row)
                for row in db.execute(
                    """SELECT input.job_id, input.fingerprint, input.media_id
                       FROM family_scan_inputs AS input JOIN jobs USING (job_id)
                       LEFT JOIN family_scan_preferences AS pref
                       ON pref.job_id = input.job_id AND pref.fingerprint = input.fingerprint
                       WHERE jobs.state = 'completed' AND input.state = 'waiting'
                         AND COALESCE(pref.enabled, ?) = 1
                       ORDER BY jobs.created_at, input.media_id""",
                    (default,),
                )
            )

    def claim_family_scan(self, job_id: str, media_id: str, *, default: bool) -> bool:
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE family_scan_inputs AS input SET state = 'scanning'
                       WHERE input.job_id = ? AND input.media_id = ? AND input.state = 'waiting'
                         AND EXISTS (SELECT 1 FROM jobs
                             WHERE jobs.job_id = input.job_id AND state = 'completed')
                         AND COALESCE((SELECT enabled FROM family_scan_preferences AS pref
                             WHERE pref.job_id = input.job_id AND pref.fingerprint = input.fingerprint), ?) = 1
                         AND NOT EXISTS (SELECT 1 FROM family_scan_inputs WHERE state = 'scanning')""",
                    (job_id, media_id, default),
                ).rowcount
                == 1
            )

    def settle_family_scan(self, job_id: str, media_id: str, state: str) -> None:
        if state not in {"ready", "failed", "skipped"}:
            raise ValueError("Invalid Family scan state")
        with self._connect() as db:
            db.execute(
                """UPDATE family_scan_inputs SET state = ? WHERE job_id = ? AND media_id = ?
                   AND state IN ('scanning', 'waiting')""",
                (state, job_id, media_id),
            )

    def reconcile_family_scans(self) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE family_scan_inputs SET state = 'waiting' WHERE state = 'scanning'"
            )

    def pending_family_media_ids(self, *, default: bool) -> frozenset[str]:
        with self._connect() as db:
            return frozenset(
                row[0]
                for row in db.execute(
                    """SELECT input.media_id FROM family_scan_inputs AS input JOIN jobs USING (job_id)
                       LEFT JOIN family_scan_preferences AS pref
                       ON pref.job_id = input.job_id AND pref.fingerprint = input.fingerprint
                       WHERE input.state = 'scanning' OR (input.state IN ('waiting', 'failed')
                         AND jobs.state IN ('running', 'completed', 'pause_requested', 'paused')
                         AND COALESCE(pref.enabled, ?) = 1)""",
                    (default,),
                )
            )

    def retained_family_media_ids(self) -> frozenset[str]:
        with self._connect() as db:
            return frozenset(
                row[0]
                for row in db.execute(
                    "SELECT media_id FROM family_scan_inputs WHERE state IN ('ready', 'failed')"
                )
            )

    def release_waiting_family_scans(self) -> list[str]:
        """Skip all waiting/scanning/failed Family jobs so held movies proceed straight to transcode."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT job_id, fingerprint, media_id FROM family_scan_inputs "
                "WHERE state IN ('waiting', 'scanning', 'failed')"
            ).fetchall()
            if not rows:
                db.commit()
                return []
            db.execute(
                "UPDATE family_scan_inputs SET state = 'skipped' "
                "WHERE state IN ('waiting', 'scanning', 'failed')"
            )
            pairs = {(row["job_id"], row["fingerprint"]) for row in rows}
            for job_id, fingerprint in pairs:
                db.execute(
                    """INSERT INTO family_scan_preferences (job_id, fingerprint, enabled)
                       VALUES (?, ?, 0)
                       ON CONFLICT(job_id, fingerprint) DO UPDATE SET enabled = 0""",
                    (job_id, fingerprint),
                )
            db.commit()
            return sorted({row["media_id"] for row in rows})

    def list_family_scan_queue(
        self, *, default: bool, default_mode: str = "balanced"
    ) -> list[dict[str, object]]:
        """Return path-free Family scan queue rows ordered for user review."""
        fallback_mode = _validate_scan_mode(default_mode) or "balanced"
        with self._connect() as db:
            rows = db.execute(
                """SELECT input.job_id, input.fingerprint, input.media_id, input.state,
                          input.scan_mode AS video_scan_mode,
                          input.scene_hints AS scene_hints,
                          pref.scan_mode AS disc_scan_mode,
                          COALESCE(pref.enabled, ?) AS enabled,
                          jobs.state AS job_state,
                          jobs.created_at AS created_at
                   FROM family_scan_inputs AS input
                   JOIN jobs USING (job_id)
                   LEFT JOIN family_scan_preferences AS pref
                     ON pref.job_id = input.job_id AND pref.fingerprint = input.fingerprint
                   ORDER BY CASE input.state
                       WHEN 'scanning' THEN 0
                       WHEN 'waiting' THEN 1
                       WHEN 'failed' THEN 2
                       WHEN 'ready' THEN 3
                       WHEN 'skipped' THEN 4
                       ELSE 5
                   END, jobs.created_at DESC, input.media_id ASC""",
                (default,),
            ).fetchall()
        items: list[dict[str, object]] = []
        for row in rows:
            video_mode = (
                str(row["video_scan_mode"])
                if row["video_scan_mode"] in _FAMILY_SCAN_MODES
                else None
            )
            disc_mode = (
                str(row["disc_scan_mode"])
                if row["disc_scan_mode"] in _FAMILY_SCAN_MODES
                else None
            )
            if video_mode is not None:
                eff_mode, source = video_mode, "video"
            elif disc_mode is not None:
                eff_mode, source = disc_mode, "disc"
            else:
                eff_mode, source = fallback_mode, "default"
            items.append({
                "job_id": str(row["job_id"]),
                "fingerprint": str(row["fingerprint"]),
                "media_id": str(row["media_id"]),
                "state": str(row["state"]),
                "enabled": bool(row["enabled"]),
                "job_state": str(row["job_state"]),
                "created_at": str(row["created_at"]),
                "scan_mode": eff_mode,
                "scan_mode_source": source,
                "video_scan_mode": video_mode,
                "disc_scan_mode": disc_mode,
                "scene_hints": str(row["scene_hints"]) if row["scene_hints"] else None,
            })
        return items

    def requeue_family_scan(self, job_id: str, media_id: str) -> bool:
        """Re-queue a failed or skipped Family scan and enable its disc preference."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT fingerprint FROM family_scan_inputs
                   WHERE job_id = ? AND media_id = ? AND state IN ('failed', 'skipped')""",
                (job_id, media_id),
            ).fetchone()
            if row is None:
                db.rollback()
                return False
            db.execute(
                "UPDATE family_scan_inputs SET state = 'waiting' WHERE job_id = ? AND media_id = ?",
                (job_id, media_id),
            )
            db.execute(
                """INSERT INTO family_scan_preferences (job_id, fingerprint, enabled)
                   VALUES (?, ?, 1)
                   ON CONFLICT(job_id, fingerprint) DO UPDATE SET enabled = 1""",
                (job_id, row["fingerprint"]),
            )
            db.commit()
            return True

    def skip_family_scan(self, job_id: str, media_id: str) -> bool:
        """Skip a waiting or failed Family scan so the movie proceeds directly to transcoding."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT fingerprint FROM family_scan_inputs
                   WHERE job_id = ? AND media_id = ? AND state IN ('waiting', 'failed')""",
                (job_id, media_id),
            ).fetchone()
            if row is None:
                db.rollback()
                return False
            db.execute(
                "UPDATE family_scan_inputs SET state = 'skipped' WHERE job_id = ? AND media_id = ?",
                (job_id, media_id),
            )
            db.execute(
                """INSERT INTO family_scan_preferences (job_id, fingerprint, enabled)
                   VALUES (?, ?, 0)
                   ON CONFLICT(job_id, fingerprint) DO UPDATE SET enabled = 0""",
                (job_id, row["fingerprint"]),
            )
            db.commit()
            return True

    def update_pipeline_settings(
        self,
        job_id: str,
        *,
        content_hint: str | None,
        handbrake_profile_id: str | None,
        idempotency_key: str,
        family_scan_mode: Any = _UNSET,
    ) -> OrchestrationJob:
        """Update downstream settings while their stages remain unstarted."""

        if content_hint is not None and content_hint not in _CONTENT_HINTS:
            raise RipError("Pipeline content hint is invalid")
        if handbrake_profile_id is not None and not _PROFILE_ID_PATTERN.fullmatch(
            handbrake_profile_id
        ):
            raise RipError("HandBrake profile ID is invalid")
        mode_value = (
            _validate_scan_mode(family_scan_mode)
            if family_scan_mode is not _UNSET
            else _UNSET
        )
        key = self._validate_idempotency_key(idempotency_key)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                raise RipError("Orchestration job was not found")
            existing = connection.execute(
                """
                SELECT resulting_state FROM commands
                WHERE job_id = ? AND action = 'pipeline-settings'
                  AND idempotency_key = ?
                """,
                (job_id, key),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return self.get_job(job_id)
            if row["state"] not in {
                "awaiting_review",
                "authorized",
                "queued",
                "running",
            }:
                connection.rollback()
                raise RipError(
                    "Pipeline settings can no longer change after downstream work starts"
                )
            if mode_value is _UNSET:
                prev = connection.execute(
                    "SELECT family_scan_mode FROM job_pipeline_settings WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                stored_mode = prev["family_scan_mode"] if prev is not None else None
            else:
                stored_mode = mode_value
            timestamp = self._now()
            connection.execute(
                """
                INSERT INTO job_pipeline_settings (
                    job_id, content_hint, handbrake_profile_id, family_scan_mode, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    content_hint = excluded.content_hint,
                    handbrake_profile_id = excluded.handbrake_profile_id,
                    family_scan_mode = excluded.family_scan_mode,
                    updated_at = excluded.updated_at
                """,
                (job_id, content_hint, handbrake_profile_id, stored_mode, timestamp),
            )
            if mode_value is not _UNSET:
                preview = self._decode_job(row).preview
                fingerprints = {
                    part
                    for item in preview.get("jobs", [])
                    if isinstance(item, dict)
                    and isinstance(item.get("staging_destination"), str)
                    for part in PurePosixPath(
                        item["staging_destination"].replace("\\", "/")
                    ).parts
                    if re.fullmatch(r"[0-9a-f]{16}", part)
                }
                for fp in fingerprints:
                    connection.execute(
                        """INSERT INTO family_scan_preferences
                           (job_id, fingerprint, enabled, scan_mode)
                           VALUES (?, ?, 1, ?)
                           ON CONFLICT(job_id, fingerprint) DO UPDATE SET
                               scan_mode = excluded.scan_mode""",
                        (job_id, fp, mode_value),
                    )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job_pipeline_settings_updated",
                from_state=row["state"],
                to_state=row["state"],
                details={
                    "content_hint": content_hint,
                    "handbrake_profile_id": handbrake_profile_id,
                    "family_scan_mode": stored_mode,
                },
            )
            connection.execute(
                """
                INSERT INTO commands (
                    job_id, action, idempotency_key, resulting_state, created_at
                ) VALUES (?, 'pipeline-settings', ?, ?, ?)
                """,
                (job_id, key, row["state"], timestamp),
            )
            connection.execute(
                "UPDATE jobs SET updated_at = ? WHERE job_id = ?",
                (timestamp, job_id),
            )
            connection.commit()
        return self.get_job(job_id)

    def list_jobs(self, *, limit: int = 50) -> tuple[OrchestrationJob, ...]:
        """Return recent path-redacted jobs for the local monitoring dashboard."""

        if isinstance(limit, bool) or not 1 <= limit <= 200:
            raise RipError("Orchestration job list limit is invalid")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return tuple(self._decode_job(row) for row in rows)

    @staticmethod
    def _preview_has_disc_fingerprint(
        preview: dict[str, Any], disc_fingerprint: str
    ) -> bool:
        jobs = preview.get("jobs", [])
        if not isinstance(jobs, list):
            return False
        return any(
            isinstance(item, dict)
            and isinstance(item.get("staging_destination"), str)
            and disc_fingerprint
            in PurePosixPath(item["staging_destination"].replace("\\", "/")).parts
            for item in jobs
        )

    def jobs_for_disc(self, disc_fingerprint: str) -> tuple[OrchestrationJob, ...]:
        if re.fullmatch(r"[0-9a-f]{16}", disc_fingerprint) is None:
            raise RipError("Disc fingerprint is invalid")
        return tuple(
            job
            for job in self.list_jobs(limit=200)
            if self._preview_has_disc_fingerprint(job.preview, disc_fingerprint)
        )

    def forget_disc_jobs(self, disc_fingerprint: str) -> tuple[str, ...]:
        """Delete non-running orchestration metadata for one exact fingerprint."""

        jobs = self.jobs_for_disc(disc_fingerprint)
        if any(
            job.state
            in {"authorized", "queued", "running", "pause_requested", "paused"}
            or job.executor_attached
            for job in jobs
        ):
            raise RipError("Active rip work for this disc must be stopped first")
        job_ids = tuple(job.job_id for job in jobs)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for job_id in job_ids:
                connection.execute(
                    "DELETE FROM job_pipeline_settings WHERE job_id = ?", (job_id,)
                )
                connection.execute("DELETE FROM commands WHERE job_id = ?", (job_id,))
                connection.execute("DELETE FROM events WHERE job_id = ?", (job_id,))
                connection.execute(
                    "DELETE FROM creation_keys WHERE job_id = ?", (job_id,)
                )
                connection.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            connection.commit()
        return job_ids

    def list_events(self, job_id: str) -> tuple[OrchestrationEvent, ...]:
        self.get_job(job_id)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM events WHERE job_id = ? ORDER BY sequence",
                (job_id,),
            ).fetchall()
        return tuple(
            OrchestrationEvent(
                sequence=row["sequence"],
                created_at=row["created_at"],
                event_type=row["event_type"],
                from_state=row["from_state"],
                to_state=row["to_state"],
                details=json.loads(row["details_json"]),
            )
            for row in rows
        )

    def record_progress(self, job_id: str, kind: str, message: str) -> None:
        """Persist one path-free MakeMKV progress sample for dashboard polling."""

        if kind not in {"progress", "throughput", "completed", "output-closed"}:
            return
        patterns = {
            "progress": r"(?P<scope>batch|[A-Za-z0-9._-]+): (?P<value>\d{1,3})%",
            "throughput": r"(?P<scope>batch|[A-Za-z0-9._-]+): (?P<value>\d+(?:\.\d{1,2})?) MiB/s",
            "completed": r"(?P<scope>[A-Za-z0-9._-]+): completed",
            "output-closed": r"(?P<scope>[A-Za-z0-9._-]+): completed",
        }
        pattern = patterns[kind]
        match = re.fullmatch(pattern, message)
        if match is None:
            raise RipError("Rip progress event is invalid")
        value = (
            float(match.group("value"))
            if kind not in {"completed", "output-closed"}
            else None
        )
        if kind == "progress" and not 0 <= value <= 100:
            raise RipError("Rip progress percentage is invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None or row["state"] not in {"running", "pause_requested"}:
                connection.rollback()
                return
            timestamp = self._now()
            connection.execute(
                "UPDATE jobs SET updated_at = ? WHERE job_id = ?", (timestamp, job_id)
            )
            details: dict[str, object] = {"scope": match.group("scope")}
            if kind == "progress":
                details["percent"] = int(value)
            elif kind == "throughput":
                details["mib_per_second"] = value
            self._append_event(
                connection,
                job_id=job_id,
                event_type=(
                    "rip_title_completed"
                    if kind == "completed"
                    else "rip_title_output_closed"
                    if kind == "output-closed"
                    else f"rip_{kind}"
                ),
                from_state=row["state"],
                to_state=row["state"],
                details=details,
            )
            connection.commit()

    def record_pipeline_handoff(
        self,
        job_id: str,
        rip_job_id: str,
        *,
        queued: bool,
        error_type: str | None = None,
    ) -> None:
        """Record a path-free queue handoff without changing rip state."""

        self._validate_handoff_ids((rip_job_id,))
        if queued:
            if error_type is not None:
                raise RipError("Successful pipeline handoff cannot have an error")
        elif (
            error_type is None
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", error_type) is None
        ):
            raise RipError("Pipeline handoff error type is invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None or row["state"] not in {"running", "pause_requested"}:
                connection.rollback()
                return
            timestamp = self._now()
            connection.execute(
                "UPDATE jobs SET updated_at = ? WHERE job_id = ?", (timestamp, job_id)
            )
            details: dict[str, object] = {"scope": rip_job_id}
            if error_type is not None:
                details["error_type"] = error_type
            self._append_event(
                connection,
                job_id=job_id,
                event_type=(
                    "rip_pipeline_queued" if queued else "rip_pipeline_handoff_failed"
                ),
                from_state=row["state"],
                to_state=row["state"],
                details=details,
            )
            connection.commit()

    def command_result(
        self,
        job_id: str,
        *,
        action: str,
        idempotency_key: str,
    ) -> str | None:
        """Return a retained command result without changing job state."""

        key = self._validate_idempotency_key(idempotency_key)
        if re.fullmatch(r"[a-z][a-z-]{0,31}", action) is None:
            raise RipError("Orchestration command action is invalid")
        self.get_job(job_id)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT resulting_state FROM commands
                WHERE job_id = ? AND action = ? AND idempotency_key = ?
                """,
                (job_id, action, key),
            ).fetchone()
        return str(row["resulting_state"]) if row is not None else None

    def _transition(  # noqa: C901
        self,
        job_id: str,
        *,
        action: str,
        idempotency_key: str,
        allowed_from: set[str],
        to_state: str,
        event_type: str,
        details: dict[str, Any] | None = None,
        authorization_sha256: str | None = None,
        executor_attached: bool | None = None,
    ) -> OrchestrationJob:
        key = self._validate_idempotency_key(idempotency_key)
        if to_state not in JOB_STATES:
            raise RipError("Requested orchestration state is invalid")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                """
                SELECT resulting_state FROM commands
                WHERE job_id = ? AND action = ? AND idempotency_key = ?
                """,
                (job_id, action, key),
            ).fetchone()
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise RipError("Orchestration job was not found")
            if prior is not None:
                connection.commit()
                return self._decode_job(row)
            current = row["state"]
            if current not in allowed_from:
                connection.rollback()
                raise RipError(
                    f"Cannot {action} an orchestration job in state {current}"
                )
            timestamp = self._now()
            connection.execute(
                """
                UPDATE jobs
                SET state = ?, updated_at = ?,
                    authorization_sha256 = COALESCE(?, authorization_sha256),
                    executor_attached = COALESCE(?, executor_attached)
                WHERE job_id = ?
                """,
                (
                    to_state,
                    timestamp,
                    authorization_sha256,
                    (int(executor_attached) if executor_attached is not None else None),
                    job_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO commands (
                    job_id, action, idempotency_key, resulting_state, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (job_id, action, key, to_state, timestamp),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type=event_type,
                from_state=current,
                to_state=to_state,
                details=details,
            )
            connection.commit()
        return self.get_job(job_id)

    def authorize(
        self,
        job_id: str,
        *,
        expected_plan_sha256: str,
        idempotency_key: str,
    ) -> OrchestrationJob:
        job = self.get_job(job_id)
        digest = self._validate_sha256(expected_plan_sha256)
        if digest != job.plan_sha256:
            raise RipError("Reviewed plan digest does not match this job")
        if job.preview.get("requires_review") is not False:
            raise RipError("Job still contains unresolved review items")
        authorization = hashlib_sha256({
            "job_id": job_id,
            "plan_sha256": digest,
            "operation": "rip",
        })
        return self._transition(
            job_id,
            action="authorize",
            idempotency_key=idempotency_key,
            allowed_from={"awaiting_review"},
            to_state="authorized",
            event_type="job_authorized",
            details={"operation": "rip"},
            authorization_sha256=authorization,
        )

    def queue(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        return self._transition(
            job_id,
            action="start",
            idempotency_key=idempotency_key,
            allowed_from={"authorized"},
            to_state="queued",
            event_type="job_queued",
            details={"executor_attached": False},
        )

    def return_to_review(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        """Remove an unclaimed job from the queue without changing its plan."""

        return self._transition(
            job_id,
            action="return-to-review",
            idempotency_key=idempotency_key,
            allowed_from={"queued", "authorized"},
            to_state="awaiting_review",
            event_type="job_returned_to_review",
            details={"media_changed": False},
            executor_attached=False,
        )

    def cancel(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        """Cancel a job that has no attached physical executor."""

        return self._transition(
            job_id,
            action="cancel",
            idempotency_key=idempotency_key,
            allowed_from={
                "awaiting_review",
                "authorized",
                "queued",
                "running",
                "pause_requested",
                "paused",
                "failed",
            },
            to_state="cancelled",
            event_type="job_cancelled",
            details={"media_changed": False},
            executor_attached=False,
        )

    def pause(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        job = self.get_job(job_id)
        if job.state == "running":
            target = "pause_requested"
            event_type = "job_pause_requested"
        else:
            target = "paused"
            event_type = "job_paused"
        return self._transition(
            job_id,
            action="pause",
            idempotency_key=idempotency_key,
            allowed_from={"queued", "running"},
            to_state=target,
            event_type=event_type,
        )

    def resume(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        return self._transition(
            job_id,
            action="resume",
            idempotency_key=idempotency_key,
            allowed_from={"paused"},
            to_state="queued",
            event_type="job_resumed",
            details={"executor_attached": False},
        )

    def claim_for_dispatch(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        """Atomically claim one queued job for exactly one dispatcher."""

        return self._transition(
            job_id,
            action="dispatch",
            idempotency_key=idempotency_key,
            allowed_from={"queued"},
            to_state="running",
            event_type="job_dispatch_claimed",
            details={"executor_attached": True},
            executor_attached=True,
        )

    def complete(
        self,
        job_id: str,
        *,
        idempotency_key: str,
        completed_count: int,
        pipeline_queued_count: int | None = None,
        pipeline_handoff_pending_job_ids: tuple[str, ...] = (),
    ) -> OrchestrationJob:
        if completed_count < 0:
            raise RipError("Completed job count cannot be negative")
        if pipeline_queued_count is not None and not (
            0 <= pipeline_queued_count <= completed_count
        ):
            raise RipError("Pipeline queued count is invalid")
        self._validate_handoff_ids(pipeline_handoff_pending_job_ids)
        details: dict[str, Any] = {"completed_count": completed_count}
        if pipeline_queued_count is not None:
            details.update({
                "pipeline_queued_count": pipeline_queued_count,
                "pipeline_handoff_status": (
                    "attention_required"
                    if pipeline_handoff_pending_job_ids
                    else "complete"
                ),
                "pipeline_handoff_pending_job_ids": list(
                    pipeline_handoff_pending_job_ids
                ),
            })
        return self._transition(
            job_id,
            action="complete",
            idempotency_key=idempotency_key,
            allowed_from={"running"},
            to_state="completed",
            event_type="job_completed",
            details=details,
            executor_attached=False,
        )

    def fail(
        self,
        job_id: str,
        *,
        idempotency_key: str,
        error_type: str,
        error_category: str = "unknown",
        failed_drive_indexes: tuple[int, ...] = (),
        completed_job_ids: tuple[str, ...] = (),
        pipeline_queued_count: int | None = None,
        pipeline_handoff_pending_job_ids: tuple[str, ...] = (),
    ) -> OrchestrationJob:
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", error_type) is None:
            raise RipError("Dispatcher error type is invalid")
        if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", error_category) is None:
            raise RipError("Dispatcher error category is invalid")
        if any(
            not isinstance(index, int) or index < 0 for index in failed_drive_indexes
        ):
            raise RipError("Failed drive index is invalid")
        if any(
            re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", item) is None
            for item in completed_job_ids
        ):
            raise RipError("Completed rip job ID is invalid")
        if pipeline_queued_count is not None and pipeline_queued_count < 0:
            raise RipError("Pipeline queued count is invalid")
        self._validate_handoff_ids(pipeline_handoff_pending_job_ids)
        return self._transition(
            job_id,
            action="fail",
            idempotency_key=idempotency_key,
            allowed_from={"queued", "running", "pause_requested"},
            to_state="failed",
            event_type="job_failed",
            details={
                "error_type": error_type,
                "error_category": error_category,
                "failed_drive_indexes": list(failed_drive_indexes),
                "completed_job_ids": list(completed_job_ids),
                "pipeline_queued_count": pipeline_queued_count,
                "pipeline_handoff_status": (
                    "attention_required"
                    if pipeline_handoff_pending_job_ids
                    else "complete"
                    if pipeline_queued_count is not None
                    else "not_configured"
                ),
                "pipeline_handoff_pending_job_ids": list(
                    pipeline_handoff_pending_job_ids
                ),
            },
            executor_attached=False,
        )

    @staticmethod
    def _validate_handoff_ids(job_ids: tuple[str, ...]) -> None:
        if any(
            re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", item) is None for item in job_ids
        ):
            raise RipError("Pipeline handoff job ID is invalid")

    def retry_failed(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        """Queue only the unfinished portion; dispatch performs fresh validation."""

        return self._transition(
            job_id,
            action="retry",
            idempotency_key=idempotency_key,
            allowed_from={"failed"},
            to_state="queued",
            event_type="job_retry_queued",
            details={"executor_attached": False, "requires_fresh_run_directory": True},
            executor_attached=False,
        )

    def acknowledge_pause(
        self,
        job_id: str,
        *,
        idempotency_key: str,
    ) -> OrchestrationJob:
        return self._transition(
            job_id,
            action="acknowledge-pause",
            idempotency_key=idempotency_key,
            allowed_from={"pause_requested"},
            to_state="paused",
            event_type="job_pause_acknowledged",
            executor_attached=False,
        )

    def reconcile_incomplete(self) -> tuple[OrchestrationJob, ...]:
        """On restart, pause claimed work until retained outputs are reviewed."""

        reconciled_ids: list[str] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT job_id, state FROM jobs
                WHERE state IN ('running', 'pause_requested')
                ORDER BY created_at
                """
            ).fetchall()
            for row in rows:
                timestamp = self._now()
                connection.execute(
                    """
                    UPDATE jobs SET state = 'paused', updated_at = ?,
                        executor_attached = 0
                    WHERE job_id = ?
                    """,
                    (timestamp, row["job_id"]),
                )
                self._append_event(
                    connection,
                    job_id=row["job_id"],
                    event_type="job_restart_reconciled",
                    from_state=row["state"],
                    to_state="paused",
                    details={"requires_output_review": True},
                )
                reconciled_ids.append(row["job_id"])
            connection.commit()
        return tuple(self.get_job(job_id) for job_id in reconciled_ids)


def hashlib_sha256(value: dict[str, str]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
