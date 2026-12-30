"""Loopback-only Family review and manual adjustment routes."""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

from mkv_episode_matcher.backend.control_access import require_local_control
from mkv_episode_matcher.backend.dependencies import (
    get_catalogue_contribution_store,
    get_family_plan_store,
    get_handbrake_profile_store,
    get_orchestration_store,
    get_pipeline_queue_store,
)
from mkv_episode_matcher.backend.family_review_store import (
    FamilyReviewStore,
    _resolve_jellyfin_destination,
)
from mkv_episode_matcher.backend.family_scan import (
    clear_family_scan_progress,
    get_family_scan_progress,
    get_family_scan_worker_blocker,
)
from mkv_episode_matcher.core.config_manager import get_config_manager
from mkv_episode_matcher.core.environment import load_environment_settings
from mkv_episode_matcher.disc.family_plan_catalogue import FamilyPlanError
from mkv_episode_matcher.disc.ripper import RipError
from mkv_episode_matcher.disc.ripweaver_catalogue import (
    RipWeaverCatalogueClient,
    RipWeaverCatalogueError,
)
from mkv_episode_matcher.media.family_filter import Category, FamilyFilterError
from mkv_episode_matcher.media.ffprobe_runner import FFprobeError, resolve_ffprobe_path
from mkv_episode_matcher.media.handbrake import (
    HandBrakeError,
    HandBrakeProfile,
    resolve_handbrake_path,
    validate_handbrake_profile,
)
from mkv_episode_matcher.media.handbrake_profiles import HandBrakeProfileStoreError
from mkv_episode_matcher.media.organizer import strip_jellyfin_version_suffix
from mkv_episode_matcher.media.transcript_batch import (
    TranscriptBatchError,
    resolve_ffmpeg_path,
)

router = APIRouter(
    prefix="/family",
    tags=["family"],
    dependencies=[Depends(require_local_control)],
)


def get_family_review_store() -> FamilyReviewStore:
    return FamilyReviewStore()


StoreDep = Annotated[FamilyReviewStore, Depends(get_family_review_store)]


class OpenSessionRequest(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    words_path: str = Field(min_length=1, max_length=1024)
    evidence_path: str = Field(min_length=1, max_length=1024)
    metadata_path: str | None = Field(default=None, max_length=1024)
    source_path: str | None = Field(default=None, max_length=1024)


class BatchManualItem(BaseModel):
    start_ms: int = Field(ge=0, le=43_200_000)
    end_ms: int = Field(ge=1, le=43_200_000)
    action: Literal["mute", "skip"] = "mute"
    category: Category = "profanity"
    replacement_text: str | None = Field(default=None, max_length=60)


class VoiceRefSpan(BaseModel):
    start_ms: int = Field(ge=0, le=43_200_000)
    end_ms: int = Field(ge=1, le=43_200_000)


class ReviseSessionRequest(BaseModel):
    op: Literal[
        "override",
        "batch_override",
        "group_findings",
        "restore_range",
        "add_manual",
        "batch_add_manual",
        "set_profanity",
        "toggle_tier",
        "undo",
    ]
    finding_id: str | None = None
    finding_ids: list[str] | None = Field(default=None, max_length=200)
    items: list[BatchManualItem] | None = Field(default=None, max_length=500)
    decision: Literal["restore", "mute", "skip"] | None = None
    action: Literal["mute", "skip"] | None = None
    category: Category | None = None
    start_ms: int | None = Field(default=None, ge=0, le=43_200_000)
    end_ms: int | None = Field(default=None, ge=0, le=43_200_000)
    uncertain: bool = False
    include_profanity: bool | None = None
    tier: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None
    absorb_encompassed: bool = True
    replacement_text: str | None = Field(default=None, max_length=60)
    voice_ref_spans: list[VoiceRefSpan] | None = Field(default=None, max_length=20)
    transition: Literal["cut", "dip_to_black", "dissolve"] | None = None
    transition_ms: int | None = Field(default=None, ge=100, le=2000)


class SuggestReplacementsRequest(BaseModel):
    start_ms: int = Field(ge=0, le=43_200_000)
    end_ms: int = Field(ge=1, le=43_200_000)
    use_llm: bool = False


class OpenDiscoveredRequest(BaseModel):
    bundle_id: str = Field(min_length=8, max_length=64)
    mode: Literal["auto", "sync", "fresh"] = "auto"
    label: str | None = Field(default=None, max_length=120)
    source_path: str | None = Field(default=None, max_length=1024)


class ArchiveSessionRequest(BaseModel):
    archived: bool


def _safe_contract_library_relative(item) -> str | None:
    try:
        payload = json.loads(item.artifact.contract_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("library_relative")
    if not isinstance(raw, str) or not raw.strip():
        return None
    rel = PurePosixPath(raw.strip().replace("\\", "/"))
    if (
        rel.is_absolute()
        or ".." in rel.parts
        or rel.suffix.casefold() != ".mkv"
        or len(rel.parts) < 2
    ):
        return None
    return rel.as_posix()


def _queue_display_title(pipeline, media_id: str) -> str:
    try:
        item = pipeline.get(media_id)
        payload = json.loads(item.artifact.contract_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            title = payload.get("display_title")
            if isinstance(title, str) and title.strip():
                cleaned_title = strip_jellyfin_version_suffix(title.strip())
                return (cleaned_title or title.strip())[:120]
            rel = payload.get("library_relative")
            if isinstance(rel, str) and rel.strip():
                stem = Path(rel.replace("\\", "/")).stem
                cleaned_stem = strip_jellyfin_version_suffix(stem)
                return (cleaned_stem or stem)[:120]
    except Exception:
        pass
    cleaned = re.sub(r"-[0-9a-f]{16}-title-\d+$", "", media_id)
    cleaned = re.sub(r"--disc-\d+$", "", cleaned)
    cleaned = re.sub(r"[-_]+", " ", cleaned).strip()
    return cleaned[:120] or media_id[:120]


class UpdateQueueScanModeRequest(BaseModel):
    scan_mode: (
        Literal[
            "guided_vision",
            "coarse_to_fine",
            "split_dialogue_vision",
            "balanced",
            "fast_vision",
            "thorough",
            "audio_only",
        ]
        | None
    ) = None
    scope: Literal["video", "disc"] = "video"


class UpdateQueueSceneHintsRequest(BaseModel):
    scene_hints: str | None = Field(default=None, max_length=256000)


class FetchAngelFinRequest(BaseModel):
    reference: str | None = Field(default=None, max_length=512)


@router.get("/queue")
def list_family_queue(store: StoreDep) -> dict[str, object]:
    cfg = get_config_manager().load()
    jobs = get_orchestration_store()
    pipeline = get_pipeline_queue_store()
    default_mode = str(getattr(cfg, "family_scan_mode", "balanced"))
    rows = jobs.list_family_scan_queue(
        default=bool(cfg.automatic_family_scan),
        default_mode=default_mode,
    )
    visible_rows: list[dict[str, object]] = []
    disc_counts: dict[tuple[str, str], int] = {}
    for row in rows:
        media_id = str(row["media_id"])
        try:
            if pipeline.get(media_id).state == "discarded":
                continue
        except Exception:
            pass
        visible_rows.append(row)
        key = (str(row["job_id"]), str(row["fingerprint"]))
        disc_counts[key] = disc_counts.get(key, 0) + 1

    items: list[dict[str, object]] = []
    for row in visible_rows:
        job_id = str(row["job_id"])
        media_id = str(row["media_id"])
        fingerprint = str(row["fingerprint"])
        title_match = re.search(r"-title-(\d+)$", media_id)
        title_index = int(title_match.group(1)) if title_match else None
        progress = get_family_scan_progress(job_id, media_id)
        session_id = store.find_session_for_binding(
            disc_fingerprint=fingerprint,
            title_index=title_index,
        )
        items.append({
            **row,
            "disc_item_count": disc_counts.get((job_id, fingerprint), 1),
            "display_title": _queue_display_title(pipeline, media_id),
            "title_index": title_index,
            "session_id": session_id,
            "stage": progress.get("stage") if progress else None,
            "progress_pct": progress.get("progress_pct") if progress else None,
            "started_at": progress.get("started_at") if progress else None,
            "updated_at": progress.get("updated_at") if progress else None,
            "error": progress.get("error") if progress else None,
        })
    return {
        "items": items,
        "worker": {
            "automatic_family_scan": bool(cfg.automatic_family_scan),
            "default_scan_mode": default_mode,
            "catalogue_enabled": bool(cfg.ripweaver_catalogue_enabled),
            "advisory_search_enabled": bool(
                getattr(cfg, "family_advisory_search_enabled", False)
            ),
            "angelfin_enabled": bool(getattr(cfg, "family_angelfin_enabled", False)),
            "dtdd_enabled": bool(getattr(cfg, "family_dtdd_enabled", False)),
            "coarse_step_seconds": int(getattr(cfg, "family_coarse_step_seconds", 12)),
            "automatic_processing_enabled": bool(cfg.automatic_processing_enabled),
            "queue_paused": bool(pipeline.is_paused()),
            "blocker": get_family_scan_worker_blocker(),
        },
    }


@router.put("/queue/{job_id}/{media_id}/scan-mode")
def update_family_queue_scan_mode(
    job_id: str,
    media_id: str,
    body: UpdateQueueScanModeRequest,
) -> dict[str, object]:
    cfg = get_config_manager().load()
    jobs = get_orchestration_store()
    default_mode = str(getattr(cfg, "family_scan_mode", "balanced"))
    rows = jobs.list_family_scan_queue(
        default=bool(cfg.automatic_family_scan),
        default_mode=default_mode,
    )
    match = next(
        (
            row
            for row in rows
            if str(row["job_id"]) == job_id and str(row["media_id"]) == media_id
        ),
        None,
    )
    if match is None:
        raise HTTPException(status_code=404, detail="Family queue item not found")
    if body.scope == "disc":
        ok = jobs.set_family_scan_mode_for_disc(
            job_id,
            str(match["fingerprint"]),
            body.scan_mode,
            clear_video_overrides=True,
        )
    else:
        ok = jobs.set_family_scan_mode_for_video(job_id, media_id, body.scan_mode)
    if not ok:
        raise HTTPException(status_code=404, detail="Family queue item not found")
    effective, source = jobs.resolve_family_scan_mode(
        job_id, media_id, default_mode=default_mode
    )
    return {
        "updated": True,
        "scope": body.scope,
        "scan_mode": effective,
        "scan_mode_source": source,
    }


@router.put("/queue/{job_id}/{media_id}/scene-hints")
def update_family_queue_scene_hints(
    job_id: str,
    media_id: str,
    body: UpdateQueueSceneHintsRequest,
) -> dict[str, object]:
    jobs = get_orchestration_store()
    try:
        ok = jobs.set_family_scene_hints(job_id, media_id, body.scene_hints)
    except RipError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not ok:
        raise HTTPException(status_code=404, detail="Family queue item not found")
    return {
        "updated": True,
        "scene_hints": jobs.get_family_scene_hints(job_id, media_id),
    }


@router.post("/queue/{job_id}/{media_id}/fetch-angelfin")
def fetch_family_queue_angelfin(
    job_id: str,
    media_id: str,
    body: FetchAngelFinRequest,
) -> dict[str, object]:
    from mkv_episode_matcher.media.family_advisory import (
        FamilyAdvisoryError,
        angelfin_document_to_advisory,
        extract_angelfin_reference,
        fetch_angelfin_filter_document,
        sanitize_title_for_advisory,
        slug_to_title_year,
    )

    cfg = get_config_manager().load()
    jobs = get_orchestration_store()
    pipeline = get_pipeline_queue_store()
    rows = jobs.list_family_scan_queue(
        default=bool(cfg.automatic_family_scan),
        default_mode=str(getattr(cfg, "family_scan_mode", "balanced")),
    )
    match = next(
        (
            row
            for row in rows
            if str(row["job_id"]) == job_id and str(row["media_id"]) == media_id
        ),
        None,
    )
    if match is None:
        raise HTTPException(status_code=404, detail="Family queue item not found")

    raw_ref = (body.reference or "").strip()
    if raw_ref and re.search(r"(?i)(?:[a-z]:\\|\\\\)", raw_ref):
        raise HTTPException(
            status_code=400, detail="AngelFin reference must not contain local paths"
        )
    ref_filter_id, ref_slug = extract_angelfin_reference(raw_ref)
    if ref_slug:
        query_title, query_year = slug_to_title_year(ref_slug)
    elif raw_ref and not ref_filter_id:
        query_title, query_year = sanitize_title_for_advisory(raw_ref)
    else:
        query_title, query_year = sanitize_title_for_advisory(
            _queue_display_title(pipeline, media_id)
        )

    try:
        doc, raw_json = fetch_angelfin_filter_document(
            filter_id=ref_filter_id,
            title=query_title or None,
            year=query_year,
        )
    except FamilyAdvisoryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    if doc is None or raw_json is None:
        raise HTTPException(
            status_code=404,
            detail="No matching AngelFin filter found. Try pasting a flt_... ID or angelfin.media URL.",
        )

    try:
        ok = jobs.set_family_scene_hints(job_id, media_id, raw_json)
    except RipError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not ok:
        raise HTTPException(status_code=404, detail="Family queue item not found")

    _adv, meta = angelfin_document_to_advisory(doc)
    return {
        "fetched": True,
        **meta,
        "scene_hints": raw_json,
    }


def _resolve_asr_runtime(
    cfg, *, require_align: bool = False
) -> tuple[str | None, Path | None, Path | None]:
    from mkv_episode_matcher.media.family_setup import (
        check_timing_runtime,
        detected_timing_tools,
    )

    remote_asr_url = (
        cfg.external_asr_url
        if cfg.external_ai_enabled
        and cfg.external_asr_url
        and (not require_align or cfg.external_asr_align_enabled)
        else None
    )
    python_raw = getattr(cfg, "family_timing_python", None)
    snap_raw = getattr(cfg, "family_crisper_snapshot", None)
    timing_python: Path | None = None
    snapshot: Path | None = None
    candidates: list[tuple[Path, Path | None]] = []
    if python_raw:
        candidates.append((Path(python_raw), Path(snap_raw) if snap_raw else None))
    else:
        for tool in detected_timing_tools():
            candidates.append((
                Path(tool["python"]),
                Path(tool["snapshot"]) if tool.get("snapshot") else None,
            ))
    for candidate_py, candidate_snap in candidates:
        try:
            check_timing_runtime(candidate_py, candidate_snap)
            timing_python = candidate_py
            snapshot = candidate_snap
            break
        except FamilyFilterError:
            if not remote_asr_url:
                raise
    if timing_python is None and not remote_asr_url:
        raise FamilyFilterError(
            "Set up the isolated Family timing runtime or enable an external ASR server first"
        )
    return remote_asr_url, timing_python, snapshot


_QUEUE_PLAN_CACHE: dict[tuple[str, int | None], tuple[float, dict[str, object]]] = {}
_QUEUE_PLAN_CACHE_TTL_S = 120.0


class ApplyQueueServerPlanRequest(BaseModel):
    plan: dict[str, object]
    run_audio_transcript: bool = True


def _find_queue_row(job_id: str, media_id: str, cfg) -> dict[str, object] | None:
    jobs = get_orchestration_store()
    default_mode = str(getattr(cfg, "family_scan_mode", "balanced"))
    rows = jobs.list_family_scan_queue(
        default=bool(cfg.automatic_family_scan),
        default_mode=default_mode,
    )
    return next(
        (
            row
            for row in rows
            if str(row["job_id"]) == job_id and str(row["media_id"]) == media_id
        ),
        None,
    )


def _queue_source_duration_ms(
    pipeline, media_id: str, fingerprint: str, cfg
) -> int | None:
    try:
        from mkv_episode_matcher.backend.family_scan import _verified_source
        from mkv_episode_matcher.media.family_render import _probe

        item = pipeline.get(media_id)
        if not cfg.rip_output_root:
            return None
        source = _verified_source(
            pipeline,
            item,
            fingerprint,
            cfg.rip_output_root,
            deletion_staging_root=getattr(cfg, "deletion_staging_root", None),
        )
        ffprobe = resolve_ffprobe_path(getattr(cfg, "ffprobe_path", None))
        payload = _probe(ffprobe, source)
        dur = payload.get("format", {}).get("duration")
        return round(float(dur) * 1000) if dur is not None else None
    except Exception:
        return None


@router.get("/queue/{job_id}/{media_id}/server-plans")
def lookup_queue_server_plans(
    job_id: str,
    media_id: str,
    refresh: Annotated[bool, Query()] = False,
) -> dict[str, object]:
    cfg = get_config_manager().load()
    row = _find_queue_row(job_id, media_id, cfg)
    if row is None:
        raise HTTPException(status_code=404, detail="Family queue item not found")
    if not cfg.ripweaver_catalogue_enabled:
        return {
            "supported": False,
            "plans": [],
            "source_duration_ms": None,
            "reason": "RipWeaver Catalogue is disabled in Settings",
        }
    token = load_environment_settings().ripweaver_catalogue_token
    if not token:
        return {
            "supported": False,
            "plans": [],
            "source_duration_ms": None,
            "reason": "Connect this installation in Settings first",
        }
    fingerprint = str(row["fingerprint"]).strip().lower()
    title_match = re.search(r"-title-(\d+)$", media_id)
    title_index = int(title_match.group(1)) if title_match else None
    cache_key = (fingerprint, title_index)
    now = time.monotonic()
    cached = _QUEUE_PLAN_CACHE.get(cache_key)
    if (
        not refresh
        and cached is not None
        and (now - cached[0]) < _QUEUE_PLAN_CACHE_TTL_S
    ):
        return cached[1]
    pipeline = get_pipeline_queue_store()
    duration_ms = _queue_source_duration_ms(pipeline, media_id, fingerprint, cfg)
    try:
        client = RipWeaverCatalogueClient(base_url=cfg.ripweaver_catalogue_url)
        capabilities = client.capabilities()
        if not capabilities.compatible or not capabilities.family_plans_supported:
            result: dict[str, object] = {
                "supported": False,
                "plans": [],
                "source_duration_ms": duration_ms,
                "reason": "RipWeaver server does not advertise Family Plan support yet",
            }
            _QUEUE_PLAN_CACHE[cache_key] = (now, result)
            return result
        found = client.lookup_family_plans(
            fingerprint,
            token=token,
            title_index=title_index,
            duration_ms=duration_ms,
        )
        plans_out = [
            {
                "plan_id": item.plan_id,
                "disc_fingerprint": item.disc_fingerprint,
                "content_hash": item.content_hash,
                "title_index": item.title_index,
                "state": item.state,
                "independent_support": item.independent_support,
                "duration_ms": item.duration_ms,
                "duration_delta_ms": (
                    abs(item.duration_ms - duration_ms)
                    if duration_ms is not None
                    else None
                ),
                "compatible": (
                    duration_ms is None or abs(item.duration_ms - duration_ms) <= 2000
                ),
                "effective_edit_count": len(
                    item.payload.get("effective_edits", [])
                    if isinstance(item.payload.get("effective_edits"), list)
                    else []
                ),
                "decision_count": len(
                    item.payload.get("decisions", [])
                    if isinstance(item.payload.get("decisions"), list)
                    else []
                ),
                "include_profanity": bool(item.payload.get("include_profanity", False)),
                "plan": item.payload,
            }
            for item in found
        ]
        result = {
            "supported": True,
            "plans": plans_out,
            "source_duration_ms": duration_ms,
            "reason": None,
        }
        _QUEUE_PLAN_CACHE[cache_key] = (now, result)
        return result
    except RipWeaverCatalogueError as exc:
        return {
            "supported": False,
            "plans": [],
            "source_duration_ms": duration_ms,
            "reason": str(exc),
        }


@router.post("/queue/{job_id}/{media_id}/apply-server-plan")
def apply_queue_server_plan(
    job_id: str,
    media_id: str,
    body: ApplyQueueServerPlanRequest,
    store: StoreDep,
) -> dict[str, object]:
    from mkv_episode_matcher.backend.family_scan import _verified_source

    cfg = get_config_manager().load()
    jobs = get_orchestration_store()
    pipeline = get_pipeline_queue_store()
    row = _find_queue_row(job_id, media_id, cfg)
    if row is None:
        raise HTTPException(status_code=404, detail="Family queue item not found")
    fingerprint = str(row["fingerprint"]).strip().lower()
    title_match = re.search(r"-title-(\d+)$", media_id)
    title_index = int(title_match.group(1)) if title_match else None
    try:
        if not cfg.rip_output_root:
            raise FamilyFilterError("Configure a rip output root first")
        item = pipeline.get(media_id)
        source = _verified_source(
            pipeline,
            item,
            fingerprint,
            cfg.rip_output_root,
            deletion_staging_root=getattr(cfg, "deletion_staging_root", None),
        )
        ffprobe = resolve_ffprobe_path(getattr(cfg, "ffprobe_path", None))
        detail = store.open_session_from_family_plan(
            label=_queue_display_title(pipeline, media_id),
            source_path=source,
            plan=body.plan,
            ffprobe=ffprobe,
            disc_fingerprint=fingerprint,
            title_index=title_index,
            catalogue_store=get_catalogue_contribution_store(),
            library_relative=_safe_contract_library_relative(item),
        )
        if str(row["state"]) == "failed":
            jobs.requeue_family_scan(job_id, media_id)
        jobs.settle_family_scan(job_id, media_id, "ready")
        clear_family_scan_progress(job_id, media_id)
    except (
        FamilyPlanError,
        FamilyFilterError,
        FFprobeError,
        FileNotFoundError,
        OSError,
        ValidationError,
        ValueError,
    ) as exc:
        msg = (
            str(exc)
            if isinstance(exc, FamilyPlanError | FamilyFilterError | FFprobeError)
            else type(exc).__name__
        )
        raise HTTPException(status_code=400, detail=msg) from None

    session_id = str(detail["session"]["session_id"])
    transcribing = False
    transcribe_note: str | None = None
    if body.run_audio_transcript:
        try:
            ffmpeg = resolve_ffmpeg_path(None)
            remote_asr_url, timing_python, snapshot = _resolve_asr_runtime(cfg)
            store.start_session_audio_transcript(
                session_id,
                ffmpeg=ffmpeg,
                timing_python=timing_python,
                snapshot=snapshot,
                remote_asr_url=remote_asr_url,
                remote_asr_model=str(
                    getattr(cfg, "external_asr_family_model", None)
                    or "crisperwhisper-2-small"
                ),
                remote_align_enabled=bool(
                    getattr(cfg, "external_asr_align_enabled", True)
                ),
                fallback_local=bool(getattr(cfg, "external_ai_fallback_local", True)),
            )
            transcribing = True
        except (FamilyFilterError, TranscriptBatchError, OSError) as exc:
            transcribe_note = (
                str(exc)
                if isinstance(exc, FamilyFilterError)
                else "Audio transcription unavailable right now; plan was applied."
            )
    return {
        "session_id": session_id,
        "detail": detail,
        "transcribing": transcribing,
        "transcribe_note": transcribe_note,
    }


@router.post("/queue/{job_id}/{media_id}/retry")
def retry_family_queue_item(job_id: str, media_id: str) -> dict[str, object]:
    if not get_orchestration_store().requeue_family_scan(job_id, media_id):
        raise HTTPException(
            status_code=404, detail="Family queue item is not retryable"
        )
    clear_family_scan_progress(job_id, media_id)
    return {"requeued": True}


@router.post("/queue/{job_id}/{media_id}/skip")
def skip_family_queue_item(job_id: str, media_id: str) -> dict[str, object]:
    if not get_orchestration_store().skip_family_scan(job_id, media_id):
        raise HTTPException(
            status_code=404, detail="Family queue item is not waiting or failed"
        )
    clear_family_scan_progress(job_id, media_id)
    return {"skipped": True}


@router.post("/sessions/{session_id}/archive")
def archive_session(
    session_id: str, body: ArchiveSessionRequest, store: StoreDep
) -> dict:
    try:
        return store.set_session_archived(session_id, body.archived)
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except FamilyFilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/sessions")
def list_sessions(store: StoreDep) -> dict:
    return {"sessions": store.list_sessions()}


@router.get("/discover")
def discover_scans(store: StoreDep) -> dict:
    return {"scans": store.discover_local_scans()}


@router.post("/sessions/open-discovered")
def open_discovered(body: OpenDiscoveredRequest, store: StoreDep) -> dict:
    try:
        ffprobe = None
        if body.source_path:
            try:
                ffprobe = resolve_ffprobe_path(None)
            except Exception:
                ffprobe = None
        return store.open_discovered_scan(
            body.bundle_id,
            mode=body.mode,
            label=body.label,
            source_path=Path(body.source_path) if body.source_path else None,
            ffprobe=ffprobe,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, FileNotFoundError, OSError, ValidationError) as exc:
        detail = str(exc) if isinstance(exc, FamilyFilterError) else type(exc).__name__
        raise HTTPException(status_code=400, detail=detail) from None


@router.post("/sessions/open")
def open_session(body: OpenSessionRequest, store: StoreDep) -> dict:
    try:
        ffprobe = None
        if body.source_path:
            try:
                ffprobe = resolve_ffprobe_path(None)
            except Exception:
                ffprobe = None
        summary = store.open_local_session(
            label=body.label,
            words_path=Path(body.words_path),
            evidence_path=Path(body.evidence_path),
            metadata_path=Path(body.metadata_path) if body.metadata_path else None,
            source_path=Path(body.source_path) if body.source_path else None,
            ffprobe=ffprobe,
        )
    except (FamilyFilterError, FileNotFoundError, OSError, ValidationError) as exc:
        detail = str(exc) if isinstance(exc, FamilyFilterError) else type(exc).__name__
        raise HTTPException(status_code=400, detail=detail) from None
    return summary


@router.get("/sessions/{session_id}")
def get_session(session_id: str, store: StoreDep) -> dict:
    try:
        return store.get_session_detail(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except FamilyFilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/sessions/{session_id}/revise")
def revise_session(
    session_id: str, body: ReviseSessionRequest, store: StoreDep
) -> dict:
    try:
        return store.revise_session(session_id, body.model_dump())
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, ValidationError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, FamilyFilterError) else "Invalid edit"
        raise HTTPException(status_code=400, detail=detail) from None


@router.get("/sessions/{session_id}/preview")
def preview_clip(
    session_id: str,
    store: StoreDep,
    start_ms: Annotated[int, Query(ge=0, le=43_200_000)],
    end_ms: Annotated[int, Query(ge=1, le=43_200_000)],
    mode: Annotated[Literal["original", "edited"], Query()] = "original",
) -> FileResponse:
    try:
        ffmpeg = resolve_ffmpeg_path(None)
        ffprobe: Path | None = None
        stem_options = None
        default_transition = "cut"
        default_transition_ms = 500
        if mode == "edited":
            cfg = get_config_manager().load()
            default_transition = str(getattr(cfg, "family_skip_transition", "cut"))
            default_transition_ms = int(getattr(cfg, "family_skip_transition_ms", 500))
            if getattr(cfg, "family_preview_stem_mute", True):
                revision, words = store.load_session_revision_and_words(session_id)
                stem_options = _build_stem_options(
                    cfg, revision=revision, words=words, ffmpeg=ffmpeg
                )
            try:
                ffprobe = resolve_ffprobe_path(None)
            except FFprobeError:
                ffprobe = None
        clip = store.render_preview_clip(
            session_id,
            start_ms=start_ms,
            end_ms=end_ms,
            mode=mode,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            stem_options=stem_options,
            default_transition=default_transition,  # type: ignore[arg-type]
            default_transition_ms=default_transition_ms,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, TranscriptBatchError) as exc:
        detail = (
            str(exc) if isinstance(exc, FamilyFilterError) else "FFmpeg unavailable"
        )
        raise HTTPException(status_code=400, detail=detail) from None
    return FileResponse(clip, media_type="video/mp4")


@router.get("/sessions/{session_id}/preview-meta")
def preview_clip_meta(
    session_id: str,
    store: StoreDep,
    start_ms: Annotated[int, Query(ge=0, le=43_200_000)],
    end_ms: Annotated[int, Query(ge=1, le=43_200_000)],
    mode: Annotated[Literal["original", "edited"], Query()] = "original",
) -> dict[str, object]:
    try:
        stem_options = None
        default_transition = "cut"
        default_transition_ms = 500
        if mode == "edited":
            cfg = get_config_manager().load()
            default_transition = str(getattr(cfg, "family_skip_transition", "cut"))
            default_transition_ms = int(getattr(cfg, "family_skip_transition_ms", 500))
            if getattr(cfg, "family_preview_stem_mute", True):
                revision, words = store.load_session_revision_and_words(session_id)
                stem_options = _build_stem_options(
                    cfg, revision=revision, words=words, ffmpeg=None
                )
        return store.get_preview_meta(
            session_id,
            start_ms=start_ms,
            end_ms=end_ms,
            mode=mode,
            stem_options=stem_options,
            default_transition=default_transition,  # type: ignore[arg-type]
            default_transition_ms=default_transition_ms,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except FamilyFilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


class AlignWindowRequest(BaseModel):
    start_ms: int = Field(ge=0, le=43_200_000)
    end_ms: int = Field(ge=1, le=43_200_000)
    padding_ms: int = Field(default=60_000, ge=0, le=120_000)


@router.post("/sessions/{session_id}/align-window")
def align_window(session_id: str, body: AlignWindowRequest, store: StoreDep) -> dict:
    try:
        ffmpeg = resolve_ffmpeg_path(None)
        cfg = get_config_manager().load()
        remote_asr_url, timing_python, snapshot = _resolve_asr_runtime(
            cfg, require_align=True
        )
        return store.align_window(
            session_id,
            start_ms=body.start_ms,
            end_ms=body.end_ms,
            padding_ms=body.padding_ms,
            ffmpeg=ffmpeg,
            timing_python=timing_python,
            snapshot=snapshot,
            remote_asr_url=remote_asr_url,
            remote_align_enabled=cfg.external_asr_align_enabled,
            fallback_local=cfg.external_ai_fallback_local,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, TranscriptBatchError, OSError) as exc:
        detail = str(exc) if isinstance(exc, FamilyFilterError) else type(exc).__name__
        raise HTTPException(status_code=400, detail=detail) from None


@router.post("/sessions/{session_id}/transcribe-audio")
def transcribe_session_audio(session_id: str, store: StoreDep) -> dict:
    try:
        ffmpeg = resolve_ffmpeg_path(None)
        cfg = get_config_manager().load()
        remote_asr_url, timing_python, snapshot = _resolve_asr_runtime(cfg)
        return store.start_session_audio_transcript(
            session_id,
            ffmpeg=ffmpeg,
            timing_python=timing_python,
            snapshot=snapshot,
            remote_asr_url=remote_asr_url,
            remote_asr_model=str(
                getattr(cfg, "external_asr_family_model", None)
                or "crisperwhisper-2-small"
            ),
            remote_align_enabled=bool(getattr(cfg, "external_asr_align_enabled", True)),
            fallback_local=bool(getattr(cfg, "external_ai_fallback_local", True)),
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, TranscriptBatchError, OSError) as exc:
        detail = str(exc) if isinstance(exc, FamilyFilterError) else type(exc).__name__
        raise HTTPException(status_code=400, detail=detail) from None


@router.get("/sessions/{session_id}/transcribe-status")
def session_transcribe_status(session_id: str, store: StoreDep) -> dict:
    try:
        return store.get_transcribe_status(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None


@router.get("/sessions/{session_id}/audio-snippet")
def audio_snippet(
    session_id: str,
    store: StoreDep,
    start_ms: Annotated[int, Query(ge=0, le=43_200_000)],
    end_ms: Annotated[int, Query(ge=1, le=43_200_000)],
) -> FileResponse:
    try:
        ffmpeg = resolve_ffmpeg_path(None)
        wav = store.render_audio_snippet(
            session_id,
            start_ms=start_ms,
            end_ms=end_ms,
            ffmpeg=ffmpeg,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, TranscriptBatchError) as exc:
        detail = (
            str(exc) if isinstance(exc, FamilyFilterError) else "FFmpeg unavailable"
        )
        raise HTTPException(status_code=400, detail=detail) from None
    return FileResponse(wav, media_type="audio/wav")


@router.get("/sessions/{session_id}/waveform")
def waveform_peaks(
    session_id: str,
    store: StoreDep,
    start_ms: Annotated[int, Query(ge=0, le=43_200_000)],
    end_ms: Annotated[int, Query(ge=1, le=43_200_000)],
    bins: Annotated[int, Query(ge=40, le=800)] = 400,
) -> dict:
    try:
        ffmpeg = resolve_ffmpeg_path(None)
        return store.render_waveform(
            session_id,
            start_ms=start_ms,
            end_ms=end_ms,
            bins=bins,
            ffmpeg=ffmpeg,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, TranscriptBatchError) as exc:
        detail = (
            str(exc) if isinstance(exc, FamilyFilterError) else "FFmpeg unavailable"
        )
        raise HTTPException(status_code=400, detail=detail) from None


class MergeEvidenceRequest(BaseModel):
    evidence_path: str = Field(min_length=1, max_length=1024)


class RenderRequest(BaseModel):
    revision_sha256: str = Field(min_length=64, max_length=64)
    destination_path: str | None = Field(default=None, max_length=1024)
    destination_mode: Literal["jellyfin", "custom"] = "custom"
    media_kind: Literal["movie", "tv"] = "movie"
    library_title: str | None = Field(default=None, max_length=160)
    library_year: str | None = Field(default=None, max_length=8)
    edition_label: str | None = Field(default=None, max_length=80)
    season_number: int | None = Field(default=None, ge=1, le=99)
    episode_id: str | None = Field(default=None, max_length=16)
    profile: Literal["compatible", "lossless"] = "compatible"
    confirm_render: bool = False
    allow_incomplete: bool = False
    render_mode: (
        Literal["single_pass_ffmpeg", "two_pass_handbrake", "compatible", "lossless"]
        | None
    ) = None
    render_threads: int = Field(default=0, ge=0, le=64)
    handbrake_profile_id: str | None = Field(default=None, max_length=64)
    selective_decomb: bool | None = None
    nlmeans_preset: (
        Literal["none", "ultralight", "light", "medium", "strong"] | None
    ) = None
    nlmeans_tune: (
        Literal["none", "film", "grain", "highmotion", "animation", "tape", "sprite"]
        | None
    ) = None


def _resolve_render_profile(
    body: RenderRequest, cfg, profile_store
) -> HandBrakeProfile:
    target_id = body.handbrake_profile_id or cfg.default_handbrake_profile
    stored = next(
        (item for item in profile_store.list() if item.profile_id == target_id),
        None,
    )
    if stored is None:
        raise FamilyFilterError("Selected HandBrake profile was not found")
    profile = stored.profile
    if body.selective_decomb is not None:
        profile = replace(profile, selective_decomb=body.selective_decomb)
    if body.nlmeans_preset == "none":
        profile = replace(profile, nlmeans_preset=None, nlmeans_tune="none")
    elif body.nlmeans_preset is not None:
        tune = (
            body.nlmeans_tune
            if body.nlmeans_tune and body.nlmeans_tune != "none"
            else "film"
        )
        profile = replace(
            profile,
            nlmeans_preset=body.nlmeans_preset,
            nlmeans_tune=tune,
            content_kind="live_action",
        )
    elif body.nlmeans_tune is not None and profile.nlmeans_preset is not None:
        profile = replace(profile, nlmeans_tune=body.nlmeans_tune)
    try:
        validate_handbrake_profile(profile)
    except HandBrakeError as exc:
        raise FamilyFilterError(str(exc)) from None
    return profile


@router.get("/sessions/{session_id}/render-options")
def render_options(session_id: str, store: StoreDep) -> dict:
    try:
        try:
            ffprobe = resolve_ffprobe_path(None)
        except Exception:
            ffprobe = None
        cfg = get_config_manager().load()
        profile_store = get_handbrake_profile_store()
        try:
            resolve_handbrake_path(cfg.handbrake_path)
            hb_available = True
        except HandBrakeError:
            hb_available = False
        return store.get_render_options(
            session_id,
            ffprobe=ffprobe,
            config=cfg,
            profile_store=profile_store,
            handbrake_available=hb_available,
            pipeline_store=get_pipeline_queue_store(),
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, HandBrakeProfileStoreError, OSError) as exc:
        detail = (
            str(exc)
            if isinstance(exc, FamilyFilterError | HandBrakeProfileStoreError)
            else type(exc).__name__
        )
        raise HTTPException(status_code=400, detail=detail) from None


@router.post("/sessions/{session_id}/merge-evidence")
def merge_evidence(
    session_id: str, body: MergeEvidenceRequest, store: StoreDep
) -> dict:
    try:
        return store.merge_evidence(session_id, evidence_path=Path(body.evidence_path))
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, FileNotFoundError, OSError, ValidationError) as exc:
        detail = str(exc) if isinstance(exc, FamilyFilterError) else type(exc).__name__
        raise HTTPException(status_code=400, detail=detail) from None


@router.get("/sessions/{session_id}/render-status")
def render_status(session_id: str, store: StoreDep) -> dict:
    try:
        return store.get_render_status(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except FamilyFilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _record_plan_after_render(
    store: FamilyReviewStore,
    session_id: str,
    body: RenderRequest,
    cfg,
) -> None:
    try:
        year_int = (
            int(body.library_year)
            if body.library_year and body.library_year.strip().isdigit()
            else None
        )
        plan_payload = store.build_family_plan(
            session_id,
            media_title=body.library_title,
            media_year=year_int,
            catalogue_store=get_catalogue_contribution_store(),
        )
        get_family_plan_store().record_plan(
            plan_payload,
            queue_for_upload=bool(
                cfg.ripweaver_catalogue_enabled
                and cfg.ripweaver_family_plan_sharing_enabled
            ),
        )
    except (FamilyPlanError, FamilyFilterError, KeyError, OSError, ValueError):
        pass


def _build_stem_options(cfg, *, revision=None, words=None, ffmpeg: Path | None = None):
    if getattr(cfg, "family_audio_mute_mode", "full") != "stem":
        return None
    from mkv_episode_matcher.media.family_audio_stem import (
        StemAudioOptions,
        build_default_separator,
    )

    word_replacer = None
    if revision is not None:
        from mkv_episode_matcher.media.family_filter import effective_edits
        from mkv_episode_matcher.media.family_word_replace import (
            ConfiguredWordReplacer,
            build_span_replacement_specs,
            resolve_local_speech_replace_python,
        )

        specs = build_span_replacement_specs(effective_edits(revision), words)
        remote_url = (
            getattr(cfg, "external_speech_replace_url", None)
            if getattr(cfg, "external_ai_enabled", False)
            else None
        )
        local_python = (
            resolve_local_speech_replace_python(cfg)
            if (not remote_url or getattr(cfg, "external_ai_fallback_local", True))
            else None
        )
        if (
            specs
            and (remote_url or local_python)
            and (getattr(cfg, "family_word_replace_enabled", False) or remote_url)
        ):
            word_replacer = ConfiguredWordReplacer(
                specs,
                remote_url=remote_url,
                local_python=local_python,
                model=str(getattr(cfg, "external_speech_replace_model", "f5-tts-v1")),
                mode=getattr(cfg, "family_word_replace_mode", "inpaint"),
                ffmpeg=ffmpeg,
            )

    return StemAudioOptions(
        mode="stem",
        surround_mode=getattr(cfg, "family_surround_mute_mode", "front_lcr"),
        fade_ms=int(getattr(cfg, "family_audio_fade_ms", 20)),
        separator=build_default_separator(cfg),
        word_replacer=word_replacer,
        fallback_to_full_mute=True,
    )


class UpdateSurroundModeRequest(BaseModel):
    surround_mute_mode: Literal["front_lcr", "full_mix", "center_only"]


@router.put("/settings/surround-mode")
def update_surround_mute_mode(body: UpdateSurroundModeRequest) -> dict[str, str]:
    manager = get_config_manager()
    cfg = manager.load()
    updated = cfg.model_copy(
        update={"family_surround_mute_mode": body.surround_mute_mode}
    )
    manager.save(updated)
    return {"surround_mute_mode": body.surround_mute_mode}


@router.post("/sessions/{session_id}/suggest-replacements")
def suggest_replacements(
    session_id: str,
    body: SuggestReplacementsRequest,
    store: StoreDep,
) -> dict:
    try:
        cfg = get_config_manager().load() if body.use_llm else None
        return store.suggest_replacements_for_span(
            session_id,
            start_ms=body.start_ms,
            end_ms=body.end_ms,
            use_llm=body.use_llm,
            config=cfg,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except FamilyFilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/sessions/{session_id}/render")
def start_render(session_id: str, body: RenderRequest, store: StoreDep) -> dict:
    try:
        ffmpeg = resolve_ffmpeg_path(None)
        ffprobe = resolve_ffprobe_path(None)
        cfg = get_config_manager().load()
        hb_profile: HandBrakeProfile | None = None
        hb_exec: Path | None = None
        profile_arg = body.profile
        if body.render_mode in ("single_pass_ffmpeg", "two_pass_handbrake"):
            hb_profile = _resolve_render_profile(
                body, cfg, get_handbrake_profile_store()
            )
            if body.render_mode == "two_pass_handbrake":
                try:
                    hb_exec = resolve_handbrake_path(cfg.handbrake_path)
                except HandBrakeError as exc:
                    raise FamilyFilterError(str(exc)) from None
        elif body.render_mode in ("compatible", "lossless"):
            profile_arg = body.render_mode
        jf_target: Path | None = None
        jf_root: Path | None = None
        dest_rel: str | None = None
        custom_dest: Path | None = None
        if body.destination_mode == "jellyfin":
            if not body.library_title or not body.library_title.strip():
                raise FamilyFilterError("Enter a title for the Jellyfin destination")
            jf_target, jf_root, dest_rel = _resolve_jellyfin_destination(
                config=cfg,
                media_kind=body.media_kind,
                title=body.library_title,
                year=body.library_year,
                edition=body.edition_label,
                season=body.season_number,
                episode_id=body.episode_id,
            )
        else:
            if not body.destination_path or not body.destination_path.strip():
                raise FamilyFilterError("Enter a destination MKV path")
            custom_dest = Path(body.destination_path)
        revision, words = store.load_session_revision_and_words(session_id)
        stem_options = _build_stem_options(
            cfg, revision=revision, words=words, ffmpeg=ffmpeg
        )
        result = store.start_render(
            session_id,
            revision_sha256=body.revision_sha256,
            destination_path=custom_dest,
            profile=profile_arg,
            confirm_render=body.confirm_render,
            allow_incomplete=body.allow_incomplete,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            render_mode=body.render_mode,
            handbrake_profile=hb_profile,
            handbrake_executable=hb_exec,
            jellyfin_destination=jf_target,
            jellyfin_root=jf_root,
            destination_relative=dest_rel,
            stem_options=stem_options,
            default_skip_transition=getattr(cfg, "family_skip_transition", "cut"),
            default_skip_transition_ms=int(
                getattr(cfg, "family_skip_transition_ms", 500)
            ),
            render_threads=body.render_threads,
        )
        _record_plan_after_render(store, session_id, body, cfg)
        return result
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (
        FamilyFilterError,
        HandBrakeError,
        HandBrakeProfileStoreError,
        TranscriptBatchError,
        OSError,
    ) as exc:
        detail = (
            str(exc)
            if isinstance(
                exc,
                FamilyFilterError
                | HandBrakeError
                | HandBrakeProfileStoreError
                | TranscriptBatchError,
            )
            else type(exc).__name__
        )
        raise HTTPException(status_code=400, detail=detail) from None


class RecordPlanRequest(BaseModel):
    disc_fingerprint: str | None = Field(default=None, max_length=32)
    content_hash: str | None = Field(default=None, max_length=64)
    title_index: int | None = Field(default=None, ge=0, le=9999)
    media_title: str | None = Field(default=None, max_length=300)
    media_year: int | None = Field(default=None, ge=1880, le=2100)
    queue_for_server: bool = False


class ApplyPlanRequest(BaseModel):
    plan: dict[str, object] | None = None
    payload_sha256: str | None = Field(default=None, min_length=64, max_length=64)


class ApplyPlanToSourceRequest(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    source_path: str = Field(min_length=1, max_length=1024)
    plan: dict[str, object] | None = None
    payload_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    disc_fingerprint: str | None = Field(default=None, max_length=32)
    content_hash: str | None = Field(default=None, max_length=64)
    title_index: int | None = Field(default=None, ge=0, le=9999)


def _resolve_plan_payload(
    *, plan: dict[str, object] | None, payload_sha256: str | None
) -> dict[str, object]:
    if plan is not None:
        return plan
    if payload_sha256:
        stored = get_family_plan_store().get_payload(payload_sha256)
        if stored is None:
            raise FamilyPlanError("Saved local family plan was not found")
        return stored
    raise FamilyPlanError("Provide a family plan payload or local payload_sha256")


@router.get("/plans/local")
def list_local_family_plans(
    disc_fingerprint: Annotated[str | None, Query(max_length=32)] = None,
) -> dict[str, object]:
    plan_store = get_family_plan_store()
    try:
        plans = plan_store.list_records(disc_fingerprint=disc_fingerprint)
    except FamilyPlanError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"status": plan_store.status(), "plans": plans}


@router.post("/sessions/{session_id}/record-plan")
def record_session_family_plan(
    session_id: str, body: RecordPlanRequest, store: StoreDep
) -> dict[str, object]:
    cfg = get_config_manager().load()
    if body.queue_for_server and not (
        cfg.ripweaver_catalogue_enabled and cfg.ripweaver_family_plan_sharing_enabled
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "Enable RipWeaver Catalogue and Family Plan sharing in Settings "
                "before queueing plans for upload"
            ),
        )
    try:
        payload = store.build_family_plan(
            session_id,
            disc_fingerprint=body.disc_fingerprint,
            content_hash=body.content_hash,
            title_index=body.title_index,
            media_title=body.media_title,
            media_year=body.media_year,
            catalogue_store=get_catalogue_contribution_store(),
        )
        plan_store = get_family_plan_store()
        record = plan_store.record_plan(payload, queue_for_upload=body.queue_for_server)
        return {"plan": record, "outbox": plan_store.status()}
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyPlanError, FamilyFilterError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/plans/server")
def lookup_server_family_plans(
    disc_fingerprint: Annotated[str, Query(min_length=16, max_length=16)],
    content_hash: Annotated[str | None, Query(max_length=32)] = None,
    title_index: Annotated[int | None, Query(ge=0, le=9999)] = None,
    duration_ms: Annotated[int | None, Query(ge=1, le=43_200_000)] = None,
) -> dict[str, object]:
    cfg = get_config_manager().load()
    if not cfg.ripweaver_catalogue_enabled:
        return {
            "supported": False,
            "plans": [],
            "reason": "RipWeaver Catalogue is disabled in Settings",
        }
    try:
        client = RipWeaverCatalogueClient(base_url=cfg.ripweaver_catalogue_url)
        capabilities = client.capabilities()
        if not capabilities.compatible:
            return {
                "supported": False,
                "plans": [],
                "reason": "RipWeaver Catalogue server protocol is incompatible",
            }
        if not capabilities.family_plans_supported:
            return {
                "supported": False,
                "plans": [],
                "reason": "RipWeaver server does not advertise Family Plan support yet",
            }
        token = load_environment_settings().ripweaver_catalogue_token
        if not token:
            return {
                "supported": False,
                "plans": [],
                "reason": "Connect this installation in Settings first",
            }
        found = client.lookup_family_plans(
            disc_fingerprint,
            token=token,
            content_hash=content_hash,
            title_index=title_index,
            duration_ms=duration_ms,
        )
        return {
            "supported": True,
            "plans": [
                {
                    "plan_id": item.plan_id,
                    "disc_fingerprint": item.disc_fingerprint,
                    "content_hash": item.content_hash,
                    "title_index": item.title_index,
                    "state": item.state,
                    "independent_support": item.independent_support,
                    "duration_ms": item.duration_ms,
                    "effective_edit_count": len(
                        item.payload.get("effective_edits", [])
                        if isinstance(item.payload.get("effective_edits"), list)
                        else []
                    ),
                    "decision_count": len(
                        item.payload.get("decisions", [])
                        if isinstance(item.payload.get("decisions"), list)
                        else []
                    ),
                    "include_profanity": bool(
                        item.payload.get("include_profanity", False)
                    ),
                    "plan": item.payload,
                }
                for item in found
            ],
            "reason": None,
        }
    except RipWeaverCatalogueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.post("/sessions/{session_id}/apply-plan")
def apply_family_plan(session_id: str, body: ApplyPlanRequest, store: StoreDep) -> dict:
    try:
        plan_payload = _resolve_plan_payload(
            plan=body.plan, payload_sha256=body.payload_sha256
        )
        return store.apply_family_plan_to_session(session_id, plan_payload)
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyPlanError, FamilyFilterError, ValidationError, ValueError) as exc:
        detail = (
            str(exc)
            if isinstance(exc, FamilyPlanError | FamilyFilterError)
            else "Invalid family plan"
        )
        raise HTTPException(status_code=400, detail=detail) from None


@router.post("/plans/apply-to-source")
def apply_family_plan_to_source(
    body: ApplyPlanToSourceRequest, store: StoreDep
) -> dict:
    try:
        ffprobe = resolve_ffprobe_path(None)
        plan_payload = _resolve_plan_payload(
            plan=body.plan, payload_sha256=body.payload_sha256
        )
        return store.open_session_from_family_plan(
            label=body.label,
            source_path=Path(body.source_path),
            plan=plan_payload,
            ffprobe=ffprobe,
            disc_fingerprint=body.disc_fingerprint,
            content_hash=body.content_hash,
            title_index=body.title_index,
            catalogue_store=get_catalogue_contribution_store(),
        )
    except (
        FamilyPlanError,
        FamilyFilterError,
        FileNotFoundError,
        OSError,
        ValidationError,
        ValueError,
    ) as exc:
        detail = (
            str(exc)
            if isinstance(exc, FamilyPlanError | FamilyFilterError)
            else type(exc).__name__
        )
        raise HTTPException(status_code=400, detail=detail) from None
