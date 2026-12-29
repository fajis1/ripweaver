"""Fast Vision Scout pre-filter adapters (NudeNet + SigLIP remote or local ONNX)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from mkv_episode_matcher.core.external_ai import (
    ExternalAIError,
    scout_remote_frames_batch,
)

_NUDENET_FLAGGED_CLASSES = frozenset({
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "FEMALE_BREAST_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
    "FEMALE_GENITALIA_COVERED",
    "FEMALE_BREAST_COVERED",
    "BUTTOCKS_COVERED",
})
_REMOTE_BATCH_SIZE = 48


class VisionScoutUnavailableError(RuntimeError):
    """Raised when no remote or local Vision Scout backend can score frames."""


@dataclass(frozen=True)
class ScoutFrameHit:
    frame_index: int
    timestamp_ms: int
    score: float
    reason: str


class VisionScout(Protocol):
    def score_frames(self, frames: list[tuple[Path, int]]) -> list[ScoutFrameHit]: ...


class RemoteVisionScout:
    """Batch-scores sampled frames via a guarded LAN NudeNet + SigLIP server."""

    def __init__(
        self,
        base_url: str,
        *,
        nudenet_threshold: float = 0.45,
        siglip_threshold: float = 0.22,
        batch_size: int = _REMOTE_BATCH_SIZE,
        project_id: str = "ripweaver",
        timeout: float = 120.0,
    ) -> None:
        self.base_url = base_url
        self.nudenet_threshold = float(nudenet_threshold)
        self.siglip_threshold = float(siglip_threshold)
        self.batch_size = max(1, min(64, int(batch_size)))
        self.project_id = project_id
        self.timeout = float(timeout)

    def score_frames(self, frames: list[tuple[Path, int]]) -> list[ScoutFrameHit]:
        if not frames:
            return []
        hits: list[ScoutFrameHit] = []
        for offset in range(0, len(frames), self.batch_size):
            batch = frames[offset : offset + self.batch_size]
            jpegs = [path.read_bytes() for path, _ts in batch]
            results = scout_remote_frames_batch(
                self.base_url,
                jpegs,
                nudenet_threshold=self.nudenet_threshold,
                siglip_threshold=self.siglip_threshold,
                project_id=self.project_id,
                timeout=self.timeout,
            )
            for local_idx, (row, (_path, ts_ms)) in enumerate(
                zip(results, batch, strict=True)
            ):
                nn_score = float(row.get("nudenet_score", 0.0))
                sl_score = float(row.get("siglip_score", 0.0))
                flagged = bool(row.get("flagged", False))
                if not (
                    flagged
                    or nn_score >= self.nudenet_threshold
                    or sl_score >= self.siglip_threshold
                ):
                    continue
                score = max(nn_score, sl_score)
                reason = str(row.get("label") or "").strip()
                if not reason:
                    reason = (
                        "nudenet"
                        if nn_score >= self.nudenet_threshold
                        else "siglip"
                    )
                hits.append(
                    ScoutFrameHit(
                        frame_index=offset + local_idx,
                        timestamp_ms=int(ts_ms),
                        score=score,
                        reason=reason[:80],
                    )
                )
        return hits


class LocalOnnxVisionScout:
    """Optional local NudeNet ONNX detector (zero dependency if not installed)."""

    def __init__(self, *, nudenet_threshold: float = 0.45) -> None:
        self.nudenet_threshold = float(nudenet_threshold)
        self._detector = None

    @staticmethod
    def is_available() -> bool:
        try:
            import nudenet  # noqa: F401

            return True
        except ImportError:
            return False

    def _get_detector(self):
        if self._detector is None:
            try:
                from nudenet import NudeDetector
            except ImportError as exc:
                raise VisionScoutUnavailableError(
                    "Local NudeNet package is not installed"
                ) from exc
            self._detector = NudeDetector()
        return self._detector

    def score_frames(self, frames: list[tuple[Path, int]]) -> list[ScoutFrameHit]:
        if not frames:
            return []
        detector = self._get_detector()
        hits: list[ScoutFrameHit] = []
        for idx, (path, ts_ms) in enumerate(frames):
            detections = detector.detect(str(path))
            best_score = 0.0
            best_label = ""
            for det in detections if isinstance(detections, list) else []:
                if not isinstance(det, dict):
                    continue
                label = str(det.get("class") or "")
                score = det.get("score")
                if (
                    label in _NUDENET_FLAGGED_CLASSES
                    and isinstance(score, int | float)
                    and not isinstance(score, bool)
                    and float(score) >= self.nudenet_threshold
                    and float(score) > best_score
                ):
                    best_score = float(score)
                    best_label = label
            if best_score > 0.0:
                hits.append(
                    ScoutFrameHit(
                        frame_index=idx,
                        timestamp_ms=int(ts_ms),
                        score=best_score,
                        reason=best_label.lower(),
                    )
                )
        return hits


class FallbackVisionScout:
    """Try remote NudeNet+SigLIP scout first, falling back cleanly to local."""

    def __init__(
        self,
        remote: RemoteVisionScout,
        local: LocalOnnxVisionScout | None = None,
    ) -> None:
        self.remote = remote
        self.local = local

    def score_frames(self, frames: list[tuple[Path, int]]) -> list[ScoutFrameHit]:
        for attempt in range(2):
            try:
                return self.remote.score_frames(frames)
            except ExternalAIError as exc:
                if attempt == 0:
                    time.sleep(1.5)
                    continue
                if self.local is not None and self.local.is_available():
                    return self.local.score_frames(frames)
                raise VisionScoutUnavailableError(
                    "External Vision Scout unavailable and no local fallback installed"
                ) from exc
        raise VisionScoutUnavailableError("External Vision Scout failed")


def build_vision_scout(config) -> VisionScout | None:
    """Build the configured Vision Scout pre-filter or return None to disable."""
    if not getattr(config, "family_vision_scout_enabled", True):
        return None
    nn_thresh = float(getattr(config, "family_scout_nudenet_threshold", 0.45))
    sl_thresh = float(getattr(config, "family_scout_siglip_threshold", 0.22))
    external_enabled = bool(getattr(config, "external_ai_enabled", False))
    remote_url = (
        getattr(config, "external_vision_scout_url", None) if external_enabled else None
    )
    fallback_local = bool(getattr(config, "external_ai_fallback_local", True))
    if remote_url:
        remote = RemoteVisionScout(
            remote_url,
            nudenet_threshold=nn_thresh,
            siglip_threshold=sl_thresh,
        )
        local = (
            LocalOnnxVisionScout(nudenet_threshold=nn_thresh)
            if fallback_local and LocalOnnxVisionScout.is_available()
            else None
        )
        return FallbackVisionScout(remote, local)
    if LocalOnnxVisionScout.is_available():
        return LocalOnnxVisionScout(nudenet_threshold=nn_thresh)
    return None
