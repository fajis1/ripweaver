"""Loopback-only Family review and manual adjustment routes."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

from mkv_episode_matcher.backend.control_access import require_local_control
from mkv_episode_matcher.backend.family_review_store import FamilyReviewStore
from mkv_episode_matcher.media.family_filter import Category, FamilyFilterError
from mkv_episode_matcher.media.ffprobe_runner import resolve_ffprobe_path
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


class ReviseSessionRequest(BaseModel):
    op: Literal[
        "override",
        "restore_range",
        "add_manual",
        "set_profanity",
        "toggle_tier",
        "undo",
    ]
    finding_id: str | None = None
    decision: Literal["restore", "mute", "skip"] | None = None
    action: Literal["mute", "skip"] | None = None
    category: Category | None = None
    start_ms: int | None = Field(default=None, ge=0, le=43_200_000)
    end_ms: int | None = Field(default=None, ge=0, le=43_200_000)
    uncertain: bool = False
    include_profanity: bool | None = None
    tier: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None


@router.get("/sessions")
def list_sessions(store: StoreDep) -> dict:
    return {"sessions": store.list_sessions()}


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
        clip = store.render_preview_clip(
            session_id,
            start_ms=start_ms,
            end_ms=end_ms,
            mode=mode,
            ffmpeg=ffmpeg,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    except (FamilyFilterError, TranscriptBatchError) as exc:
        detail = (
            str(exc) if isinstance(exc, FamilyFilterError) else "FFmpeg unavailable"
        )
        raise HTTPException(status_code=400, detail=detail) from None
    return FileResponse(clip, media_type="video/mp4")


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
