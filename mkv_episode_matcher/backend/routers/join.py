"""Loopback-only multi-part movie inspection, seam preview, and join routes."""

from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from mkv_episode_matcher.backend.control_access import require_local_control
from mkv_episode_matcher.backend.routers.system import discover_tools
from mkv_episode_matcher.core.config_manager import get_config_manager
from mkv_episode_matcher.media.ffprobe_runner import FFprobeError, resolve_ffprobe_path
from mkv_episode_matcher.media.multipart_join import (
    JoinMode,
    MultiPartJoinError,
    execute_multipart_join,
    probe_join_compatibility,
    render_seam_preview,
    render_seam_waveform,
)
from mkv_episode_matcher.media.transcript_batch import (
    TranscriptBatchError,
    resolve_ffmpeg_path,
)

router = APIRouter(
    prefix="/join",
    tags=["join"],
    dependencies=[Depends(require_local_control)],
)

_JOIN_LOCK = threading.Lock()
_JOIN_JOBS: dict[str, dict[str, Any]] = {}
_PART_RX = re.compile(
    r"(?i)(?:[._\-\s]+)(?:part|pt|disc|disk|d|side)[._\-\s]*(1|2|a|b)\b"
)
_MIN_CANDIDATE_BYTES = 1024 * 1024


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_mkvmerge(cfg) -> Path | None:
    configured = getattr(cfg, "mkvmerge_path", None)
    if isinstance(configured, Path) and configured.is_file():
        return configured
    found = discover_tools(config=cfg)["tools"].get("mkvmerge_path")
    if found:
        path = Path(found)
        if path.is_file():
            return path
    return None


def _resolve_media_tools(cfg) -> tuple[Path, Path]:
    try:
        ffmpeg = resolve_ffmpeg_path(getattr(cfg, "ffmpeg_path", None))
        ffprobe = resolve_ffprobe_path(getattr(cfg, "ffprobe_path", None))
        return ffmpeg, ffprobe
    except (TranscriptBatchError, FFprobeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _preview_cache_dir(cfg) -> Path:
    return cfg.cache_dir.parent / "orchestration" / "multipart-join-cache"


def _candidate_row(child: Path, seen: set[str]) -> dict[str, Any] | None:
    if child.suffix.casefold() != ".mkv":
        return None
    low = child.name.casefold()
    if low.endswith(".partial.mkv") or low.startswith("triage-"):
        return None
    size = int(child.stat().st_size)
    if size < _MIN_CANDIDATE_BYTES:
        return None
    key = str(child.resolve()).casefold()
    if key in seen:
        return None
    seen.add(key)
    return {
        "path": str(child),
        "name": child.name,
        "folder": child.parent.name,
        "size_bytes": size,
    }


def _scan_root_mkvs(
    root: Path, seen: set[str], items: list[dict[str, Any]], max_depth: int
) -> None:
    if not root.is_dir():
        return
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and len(items) < 250:
        cur, depth = stack.pop()
        try:
            children = sorted(cur.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if child.is_symlink():
                    continue
                if child.is_dir():
                    if depth < max_depth:
                        stack.append((child, depth + 1))
                    continue
                row = _candidate_row(child, seen)
                if row is not None:
                    items.append(row)
            except OSError:
                continue


def _scan_candidate_mkvs(
    roots: list[Path], *, max_depth: int = 4
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in roots:
        _scan_root_mkvs(root, seen, items, max_depth)
    return sorted(items, key=lambda row: row["name"].casefold())


def detect_suggested_pairs(files: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Pair staged MKVs that share a base title and have Part/Disc/Side 1 & 2 tokens."""
    buckets: dict[str, dict[str, dict[str, Any]]] = {}
    for row in files:
        stem = Path(row["name"]).stem
        match = _PART_RX.search(stem)
        if not match:
            continue
        token = match.group(1).lower()
        slot = "1" if token in ("1", "a") else "2"
        base = re.sub(r"[._\-\s]+", " ", _PART_RX.sub(" ", stem)).strip().casefold()
        if not base:
            continue
        buckets.setdefault(base, {})
        buckets[base].setdefault(slot, row)
    pairs: list[dict[str, str]] = []
    for base, slots in sorted(buckets.items()):
        if "1" in slots and "2" in slots:
            pairs.append({
                "label": base.title(),
                "part1_path": str(slots["1"]["path"]),
                "part2_path": str(slots["2"]["path"]),
            })
    return pairs


def _suggested_destination(cfg, part1: Path) -> str:
    stem = _PART_RX.sub("", part1.stem)
    stem = re.sub(r"-disc-\d+-[0-9a-f]{16}-title-\d+$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"[\s._-]+", " ", stem).strip() or part1.stem
    base_dir = (
        Path(cfg.rip_output_root) / "Joined"
        if getattr(cfg, "rip_output_root", None)
        else part1.parent
    )
    candidate = base_dir / f"{stem} (Joined).mkv"
    counter = 2
    while candidate.exists():
        candidate = base_dir / f"{stem} (Joined {counter}).mkv"
        counter += 1
    return str(candidate)


@router.get("/candidates")
def list_join_candidates() -> dict[str, Any]:
    cfg = get_config_manager().load()
    roots: list[Path] = []
    for raw in (
        getattr(cfg, "rip_output_root", None),
        getattr(cfg, "deletion_staging_root", None),
    ):
        if raw:
            roots.append(Path(raw))
    files = _scan_candidate_mkvs(roots)
    return {
        "files": files,
        "suggested_pairs": detect_suggested_pairs(files),
        "mkvmerge_available": _resolve_mkvmerge(cfg) is not None,
    }


class JoinInspectRequest(BaseModel):
    part1_path: str = Field(min_length=1)
    part2_path: str = Field(min_length=1)


@router.post("/inspect")
def inspect_join_parts(request: JoinInspectRequest) -> dict[str, Any]:
    cfg = get_config_manager().load()
    _ffmpeg, ffprobe = _resolve_media_tools(cfg)
    p1 = Path(request.part1_path.strip())
    p2 = Path(request.part2_path.strip())
    try:
        result = probe_join_compatibility(p1, p2, ffprobe=ffprobe)
    except MultiPartJoinError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    mkvmerge = _resolve_mkvmerge(cfg)
    return {
        **result,
        "mkvmerge_available": mkvmerge is not None,
        "suggested_destination": _suggested_destination(cfg, p1),
    }


@router.get("/preview")
def preview_join_seam(
    part1_path: str = Query(min_length=1),
    part2_path: str = Query(min_length=1),
    mode: Literal["part1_tail", "part2_head", "seam"] = Query("seam"),
    part1_end_ms: int | None = Query(None, ge=1000),
    part2_start_ms: int = Query(0, ge=0),
    window_ms: int = Query(60_000, ge=5_000, le=180_000),
) -> FileResponse:
    cfg = get_config_manager().load()
    ffmpeg, ffprobe = _resolve_media_tools(cfg)
    try:
        clip = render_seam_preview(
            Path(part1_path),
            Path(part2_path),
            mode=mode,
            part1_end_ms=part1_end_ms,
            part2_start_ms=part2_start_ms,
            window_ms=window_ms,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            cache_dir=_preview_cache_dir(cfg),
        )
    except MultiPartJoinError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return FileResponse(clip, media_type="video/mp4")


@router.get("/waveform")
def join_seam_waveform(
    source_path: str = Query(min_length=1),
    start_ms: int = Query(ge=0),
    end_ms: int = Query(ge=1),
    bins: int = Query(240, ge=40, le=600),
) -> dict[str, Any]:
    cfg = get_config_manager().load()
    ffmpeg, _ffprobe = _resolve_media_tools(cfg)
    try:
        return render_seam_waveform(
            Path(source_path),
            start_ms=start_ms,
            end_ms=end_ms,
            bins=bins,
            ffmpeg=ffmpeg,
            cache_dir=_preview_cache_dir(cfg),
        )
    except MultiPartJoinError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


class JoinExecuteRequest(BaseModel):
    part1_path: str = Field(min_length=1)
    part2_path: str = Field(min_length=1)
    destination_path: str = Field(min_length=1)
    part1_end_ms: int | None = Field(default=None, ge=1000)
    part2_start_ms: int = Field(default=0, ge=0)
    mode: JoinMode = "mkvmerge_lossless"
    confirm_join: bool = False


def _update_join_job(job_id: str, **updates: Any) -> None:
    with _JOIN_LOCK:
        if job_id in _JOIN_JOBS:
            _JOIN_JOBS[job_id].update(updates)
            _JOIN_JOBS[job_id]["updated_at"] = _utc_now()


@router.post("/execute")
def execute_join(request: JoinExecuteRequest) -> dict[str, Any]:
    if request.confirm_join is not True:
        raise HTTPException(
            status_code=400, detail="Confirm the multi-part join before executing"
        )
    cfg = get_config_manager().load()
    ffmpeg, ffprobe = _resolve_media_tools(cfg)
    mkvmerge = _resolve_mkvmerge(cfg)
    part1 = Path(request.part1_path.strip())
    part2 = Path(request.part2_path.strip())
    destination = Path(request.destination_path.strip())
    if destination.exists():
        raise HTTPException(
            status_code=409,
            detail="Destination file already exists; choose a new filename",
        )
    if request.mode == "mkvmerge_lossless" and mkvmerge is None:
        raise HTTPException(
            status_code=400,
            detail="MKVToolNix (mkvmerge) is not configured. Install it in Settings or choose FFmpeg re-encode.",
        )

    job_id = f"join-{uuid4().hex[:10]}"
    now = _utc_now()
    entry: dict[str, Any] = {
        "job_id": job_id,
        "status": "running",
        "stage": "Starting multi-part join…",
        "progress_pct": 0.0,
        "destination_path": str(destination),
        "duration_ms": None,
        "size_bytes": None,
        "mode": request.mode,
        "error": None,
        "started_at": now,
        "updated_at": now,
    }
    with _JOIN_LOCK:
        _JOIN_JOBS[job_id] = entry

    def _run() -> None:
        try:
            result = execute_multipart_join(
                part1=part1,
                part2=part2,
                destination=destination,
                part1_end_ms=request.part1_end_ms,
                part2_start_ms=request.part2_start_ms,
                mode=request.mode,
                ffmpeg=ffmpeg,
                ffprobe=ffprobe,
                mkvmerge=mkvmerge,
                confirm_join=True,
                progress_callback=lambda stage, pct: _update_join_job(
                    job_id, stage=stage, progress_pct=pct
                ),
            )
            _update_join_job(
                job_id,
                status="completed",
                stage="Completed",
                progress_pct=100.0,
                destination_path=str(result.destination),
                duration_ms=result.duration_ms,
                size_bytes=result.size_bytes,
            )
        except Exception as exc:
            detail = (
                str(exc)
                if isinstance(exc, MultiPartJoinError)
                else f"Join failed ({type(exc).__name__})"
            )
            _update_join_job(job_id, status="failed", stage="Failed", error=detail)

    threading.Thread(target=_run, name=job_id, daemon=True).start()
    return dict(entry)


@router.get("/status/{job_id}")
def get_join_status(job_id: str) -> dict[str, Any]:
    with _JOIN_LOCK:
        entry = _JOIN_JOBS.get(job_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Join job not found")
        return dict(entry)


@router.get("/status")
def list_join_statuses() -> dict[str, Any]:
    with _JOIN_LOCK:
        jobs = sorted(
            _JOIN_JOBS.values(),
            key=lambda row: str(row.get("updated_at") or ""),
            reverse=True,
        )
        return {"jobs": [dict(row) for row in jobs[:20]]}
