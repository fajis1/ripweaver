"""Feature-length local scan using isolated timing and sampled visual analysis."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError

from mkv_episode_matcher.core.external_ai import (
    ExternalAIError,
    align_remote_audio,
    transcribe_remote_audio,
)
from mkv_episode_matcher.media.family_advisory import (
    anchor_cues_to_windows,
    merge_intervals,
    subtract_intervals,
)
from mkv_episode_matcher.media.family_filter import (
    FamilyFilterError,
    FamilyRecord,
    Finding,
)
from mkv_episode_matcher.media.family_vision import LocalVision, WindowFindings
from mkv_episode_matcher.media.family_vision_scout import (
    VisionScout,
    VisionScoutUnavailableError,
)

TIMING_WORKER = Path(__file__).with_name("family_timing_worker.py")
CHUNK_MS = 120_000
OVERLAP_MS = 3_000
# Qwen vision on Ollama consumed roughly 13k prompt tokens for 12 images at
# our input size, beyond the 8,192-token request. Keep the same sampling rate
# with fewer images in each request and leave space for nearby dialogue.
WINDOW_MS = 6_000
_MAX_SCAN_SECONDS = 21_600
_MAX_WORD_BYTES = 2 * 1024 * 1024
ALIGN_PADDING_MS = 60_000
SCAN_ALIGN_PADDING_MS = 5_000
MAX_ALIGN_CLIP_MS = 120_000
_SPEECH = re.compile(r"\w")
_WORKER_STAGES = frozenset({"audio", "transcribe", "align", "refine", "write"})
_ERROR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_REMOTE_RETRY_DELAYS: tuple[float, ...] = (3.0, 10.0)
_VISION_RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0)


def _clamp_remote_words(
    rows: list[dict[str, object]],
    clip_sec: float,
    *,
    max_overshoot: float = 0.5,
) -> list[dict[str, object]]:
    """Clamp minor codec/boundary overshoot (<= 0.5s) while leaving wild errors intact."""
    clamped: list[dict[str, object]] = []
    prev_start = 0.0
    for row in rows:
        raw_start = row.get("start")
        raw_end = row.get("end")
        if (
            isinstance(raw_start, bool)
            or isinstance(raw_end, bool)
            or not isinstance(raw_start, int | float)
            or not isinstance(raw_end, int | float)
        ):
            clamped.append(dict(row))
            continue
        start = float(raw_start)
        end = float(raw_end)
        if not (math.isfinite(start) and math.isfinite(end)):
            clamped.append(dict(row))
            continue
        if end > clip_sec + max_overshoot or start > clip_sec + max_overshoot:
            # Leave wildly out-of-range timings untouched so _read_words rejects them.
            clamped.append(dict(row))
            continue
        start = min(clip_sec, max(prev_start, start))
        end = min(clip_sec, max(start, end))
        updated = dict(row)
        updated["start"] = start
        updated["end"] = end
        clamped.append(updated)
        prev_start = start
    return clamped


FamilyScanMode = Literal[
    "guided_vision",
    "coarse_to_fine",
    "split_dialogue_vision",
    "balanced",
    "fast_vision",
    "thorough",
    "audio_only",
]


@dataclass(frozen=True)
class ScanModeSpec:
    frame_step_ms: int
    window_ms: int
    include_vision: bool
    dedup_frames: bool = False
    split_passes: bool = False
    coarse_to_fine: bool = False
    advisory_guided: bool = False


SCAN_MODE_SPECS: dict[str, ScanModeSpec] = {
    "guided_vision": ScanModeSpec(
        frame_step_ms=1000,
        window_ms=6_000,
        include_vision=True,
        dedup_frames=True,
        split_passes=True,
        coarse_to_fine=True,
        advisory_guided=True,
    ),
    "coarse_to_fine": ScanModeSpec(
        frame_step_ms=1000,
        window_ms=6_000,
        include_vision=True,
        dedup_frames=True,
        split_passes=True,
        coarse_to_fine=True,
        advisory_guided=False,
    ),
    "thorough": ScanModeSpec(
        frame_step_ms=1000,
        window_ms=6_000,
        include_vision=True,
        dedup_frames=False,
        split_passes=False,
    ),
    "balanced": ScanModeSpec(
        frame_step_ms=2000,
        window_ms=12_000,
        include_vision=True,
        dedup_frames=True,
        split_passes=False,
    ),
    "fast_vision": ScanModeSpec(
        frame_step_ms=3000,
        window_ms=18_000,
        include_vision=True,
        dedup_frames=True,
        split_passes=False,
    ),
    "split_dialogue_vision": ScanModeSpec(
        frame_step_ms=2000,
        window_ms=12_000,
        include_vision=True,
        dedup_frames=True,
        split_passes=True,
    ),
    "audio_only": ScanModeSpec(
        frame_step_ms=0,
        window_ms=CHUNK_MS,
        include_vision=False,
        dedup_frames=False,
        split_passes=False,
    ),
}


def _filter_static_and_dark_frames(
    frames_with_ts: list[tuple[Path, int]],
    *,
    dark_luma: float = 12.0,
    diff_luma: float = 5.5,
) -> list[tuple[Path, int]]:
    """Drop near-black and visually near-identical consecutive frames."""
    if not frames_with_ts:
        return []
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return list(frames_with_ts)
    kept: list[tuple[Path, int]] = []
    prev_thumb = None
    for path, ts_ms in frames_with_ts:
        try:
            with Image.open(path) as img:
                thumb = np.asarray(img.convert("L").resize((32, 18)), dtype=np.float32)
        except Exception:
            # Keep unreadable/placeholder frames (e.g. synthetic test bytes).
            kept.append((path, ts_ms))
            continue
        if float(thumb.mean()) < dark_luma:
            continue
        if (
            prev_thumb is not None
            and float(np.abs(thumb - prev_thumb).mean()) < diff_luma
        ):
            continue
        kept.append((path, ts_ms))
        prev_thumb = thumb
    return kept


def resolve_scan_mode_spec(mode: str | None) -> tuple[str, ScanModeSpec]:
    normalized = (mode or "balanced").strip().lower()
    if normalized not in SCAN_MODE_SPECS:
        return "balanced", SCAN_MODE_SPECS["balanced"]
    return normalized, SCAN_MODE_SPECS[normalized]


def _write_scan_chunk_checkpoint(
    path: Path,
    findings: list[Finding],
    words: list[TimedWord],
    *,
    scan_mode: str = "thorough",
) -> None:
    if path.is_symlink():
        raise FamilyFilterError("Invalid Family scan checkpoint")
    payload = json.dumps(
        {
            "scan_mode": scan_mode,
            "findings": [item.model_dump() for item in findings],
            "words": [
                {
                    "text": w.text,
                    "start_ms": w.start_ms,
                    "end_ms": w.end_ms,
                    "aligned": w.aligned,
                }
                for w in words
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".partial", delete=False) as temp:
        staged = Path(temp.name)
        temp.write(payload)
    try:
        staged.replace(path)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def _read_scan_chunk_checkpoint(
    path: Path, duration: int, *, require_vision: bool = True
) -> tuple[list[Finding], list[TimedWord]] | None:
    if not path.exists() or path.is_symlink() or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        cached_mode = str(raw.get("scan_mode", "thorough"))
        if require_vision and cached_mode == "audio_only":
            return None
        raw_findings = raw.get("findings")
        raw_words = raw.get("words")
        if not isinstance(raw_findings, list) or not isinstance(raw_words, list):
            return None
        findings = [Finding.model_validate(item) for item in raw_findings]
        words: list[TimedWord] = []
        prev_start = 0
        for item in raw_words:
            if not isinstance(item, dict):
                return None
            text = item.get("text")
            s = item.get("start_ms")
            e = item.get("end_ms")
            aligned = item.get("aligned")
            if (
                not isinstance(text, str)
                or not text
                or type(s) is not int
                or type(e) is not int
                or type(aligned) is not bool
                or not (prev_start <= s <= e <= duration)
            ):
                return None
            words.append(TimedWord(text=text, start_ms=s, end_ms=e, aligned=aligned))
            prev_start = s
        return findings, words
    except (OSError, UnicodeDecodeError, ValidationError, ValueError):
        return None


class LocalWord(FamilyRecord):
    text: Annotated[str, Field(min_length=1, max_length=128)]
    start: Annotated[float, Field(ge=0, le=130, allow_inf_nan=False)]
    end: Annotated[float, Field(ge=0, le=130, allow_inf_nan=False)]
    aligned: Annotated[bool, Field(strict=True)]


_WORDS = TypeAdapter(Annotated[list[LocalWord], Field(max_length=6000)])


@dataclass(frozen=True)
class TimedWord:
    text: str
    start_ms: int
    end_ms: int
    aligned: bool


def owned_chunk_words(words: list[TimedWord], start: int, end: int) -> list[TimedWord]:
    return [
        word for word in words if 2 * start <= word.start_ms + word.end_ms < 2 * end
    ]


def merge_chunk_words(previous: list[TimedWord], current: list[TimedWord]) -> None:
    """Reconcile a word placed on opposite sides of one overlap seam."""
    if previous and current:
        last, first = previous[-1], current[0]
        if (
            last.text.strip(".,!? ").casefold() == first.text.strip(".,!? ").casefold()
            and abs(last.start_ms - first.start_ms) <= 200
            and min(last.end_ms, first.end_ms) > max(last.start_ms, first.start_ms)
        ):
            if first.aligned and not last.aligned:
                previous[-1] = first
            current = current[1:]
    previous.extend(current)


def merge_alignment_clips(
    spans: list[tuple[int, int]],
    duration_ms: int,
    *,
    padding_ms: int = ALIGN_PADDING_MS,
    max_clip_ms: int = MAX_ALIGN_CLIP_MS,
) -> list[tuple[int, int]]:
    """Pad flagged spans, merge overlaps, and split long unions evenly."""
    expanded = sorted(
        (max(0, start - padding_ms), min(duration_ms, end + padding_ms))
        for start, end in spans
        if 0 <= start < end
    )
    unions: list[tuple[int, int]] = []
    for left, right in expanded:
        if left >= right:
            continue
        if unions and left <= unions[-1][1]:
            unions[-1] = (unions[-1][0], max(unions[-1][1], right))
        else:
            unions.append((left, right))
    clips: list[tuple[int, int]] = []
    for left, right in unions:
        total = right - left
        if total <= max_clip_ms:
            clips.append((left, right))
            continue
        count = math.ceil(total / max_clip_ms)
        step = math.ceil(total / count)
        cursor = left
        while cursor < right:
            next_end = min(right, cursor + step)
            clips.append((cursor, next_end))
            cursor = next_end
    return clips


def apply_aligned_clip(
    timeline_words: list[TimedWord],
    clip_indices: list[int],
    aligned_words: list[TimedWord],
) -> list[TimedWord]:
    """Replace words only with Nyra timings that keep the timeline ordered."""
    if len(aligned_words) != len(clip_indices) or any(
        aligned.text != timeline_words[index].text
        for aligned, index in zip(aligned_words, clip_indices, strict=True)
    ):
        raise FamilyFilterError("Aligned timing words did not match the requested clip")
    updated = list(timeline_words)
    for candidate, index in zip(aligned_words, clip_indices, strict=True):
        before = updated[index - 1] if index else None
        after = updated[index + 1] if index + 1 < len(updated) else None
        if (
            candidate.aligned
            and candidate.start_ms < candidate.end_ms
            and (before is None or before.start_ms <= candidate.start_ms)
            and (after is None or candidate.start_ms <= after.start_ms)
        ):
            updated[index] = candidate
    return updated


def timing_command(python: Path, snapshot: Path | None) -> list[str]:
    allowed_names = (
        {"python.exe"} if os.name == "nt" else {"python", "python3", "python3.12"}
    )
    if (
        not python.is_absolute()
        or not python.is_file()
        or python.name.lower() not in allowed_names
        or (
            snapshot is not None
            and (not snapshot.is_absolute() or not snapshot.is_dir())
        )
        or not TIMING_WORKER.is_file()
    ):
        raise FamilyFilterError("Set up the isolated Family timing runtime first")
    command = [str(python), "-I", "-X", "utf8", "-B", str(TIMING_WORKER)]
    if snapshot is not None:
        command.extend(["--snapshot", str(snapshot)])
    return command


def _seconds(ms: int) -> str:
    return f"{ms // 1000}.{ms % 1000:03d}"


def _extract(
    ffmpeg: Path, source: Path, start: int, duration: int, output: list[str]
) -> None:
    try:
        result = subprocess.run(
            [
                str(ffmpeg),
                "-v",
                "error",
                "-xerror",
                "-nostdin",
                "-n",
                "-threads",
                "4",
                "-ss",
                _seconds(start),
                "-i",
                str(source),
                "-t",
                _seconds(duration),
                *output,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FamilyFilterError(
            "Could not extract a bounded Family analysis sample"
        ) from exc
    if result.returncode != 0:
        raise FamilyFilterError("FFmpeg could not read the Family analysis window")


def _read_error_report(path: Path) -> dict[str, object]:
    found: dict[str, object] = {}
    if not path.is_file() or path.is_symlink():
        return found
    with path.open("rb") as stream:
        payload = json.loads(stream.read(1024).decode("utf-8"))
    if not isinstance(payload, dict):
        return found
    stage = payload.get("stage")
    if isinstance(stage, str) and stage in _WORKER_STAGES:
        found["stage"] = stage
    error = payload.get("error")
    if isinstance(error, str) and _ERROR_NAME.fullmatch(error):
        found["error"] = error
    count = payload.get("word_count")
    if type(count) is int and 0 <= count <= 1_000_000:
        found["words"] = count
    return found


def _read_stage_marker(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    with path.open("rb") as stream:
        stage = stream.read(64).decode("utf-8").strip()
    return stage if stage in _WORKER_STAGES else None


def _read_worker_diagnostic(timed: Path) -> dict[str, object]:
    """Read only allowlisted, dialogue-free worker failure fields."""
    found: dict[str, object] = {}
    try:
        found = _read_error_report(timed.with_suffix(".error.json"))
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    if "stage" not in found:
        try:
            stage = _read_stage_marker(timed.with_suffix(".stage"))
        except (OSError, UnicodeDecodeError, ValueError):
            stage = None
        if stage is not None:
            found["stage"] = stage
    return found


def _format_worker_detail(
    *,
    start: int,
    timed: Path | None = None,
    returncode: int | None = None,
    extra: str | None = None,
) -> str:
    parts = [f"chunk {start}ms"]
    if timed is not None:
        found = _read_worker_diagnostic(timed)
        for key in ("stage", "error", "words"):
            if key in found:
                parts.append(f"{key}={found[key]}")
    if returncode is not None:
        parts.append(f"exit={returncode}")
    if extra:
        parts.append(extra)
    return f" ({', '.join(parts)})"


def _read_words(path: Path, left: int, right: int) -> list[TimedWord]:
    where = f"{left}..{right}ms"
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_WORD_BYTES + 1)
        if len(data) > _MAX_WORD_BYTES:
            raise FamilyFilterError(
                f"Invalid local timing results at {where} (exceeded byte limit)"
            )
        words = _WORDS.validate_json(data)
    except FamilyFilterError:
        raise
    except ValidationError as exc:
        # Report only validator categories; messages and inputs may hold dialogue.
        kinds = sorted({str(err.get("type", "invalid")) for err in exc.errors()})[:4]
        raise FamilyFilterError(
            f"Invalid local timing results at {where} ({', '.join(kinds)})"
        ) from exc
    except (OSError, ValueError) as exc:
        raise FamilyFilterError(
            f"Invalid local timing results at {where} ({type(exc).__name__})"
        ) from exc
    result = []
    previous = 0.0
    for word in words:
        if not 0 <= word.start <= word.end <= (right - left) / 1000 + 0.025:
            raise FamilyFilterError(
                f"Local timing fell outside the extracted audio at {where}"
            )
        if word.start < previous:
            raise FamilyFilterError(
                f"Local timing words arrived out of order at {where}"
            )
        start = min(right, left + math.floor(word.start * 1000))
        end = min(right, left + math.ceil(word.end * 1000))
        result.append(TimedWord(word.text, start, end, word.aligned and start < end))
        previous = word.start
    return result


def _window_findings(
    result: WindowFindings,
    words: list[TimedWord],
    start: int,
    duration_ms: int,
    frame_step_ms: int = 1000,
    frame_timestamps_ms: list[int] | None = None,
) -> list[Finding]:
    findings = []
    for index, hit in enumerate(result.dialogue):
        selected = words[hit.first : hit.last + 1]
        uncertain = hit.uncertain or not all(word.aligned for word in selected)
        padding = 500 if uncertain else 30
        findings.append(
            Finding(
                finding_id=f"dialogue-{start}-{index}",
                category="sexual_dialogue",
                start_ms=max(0, min(word.start_ms for word in selected) - padding),
                end_ms=min(
                    duration_ms, max(word.end_ms for word in selected) + padding
                ),
                uncertain=uncertain,
            )
        )
    step = frame_step_ms if frame_step_ms > 0 else 1000
    for index, hit in enumerate(result.scenes):
        if frame_timestamps_ms:
            i_first = max(0, min(len(frame_timestamps_ms) - 1, hit.first))
            i_last = max(i_first, min(len(frame_timestamps_ms) - 1, hit.last))
            t_first = frame_timestamps_ms[i_first]
            t_last = frame_timestamps_ms[i_last]
        else:
            t_first = start + hit.first * step
            t_last = start + hit.last * step
        findings.append(
            Finding(
                finding_id=f"scene-{start}-{index}",
                category="sexual_scene",
                start_ms=max(0, t_first - step),
                end_ms=min(duration_ms, t_last + 2 * step),
                uncertain=hit.uncertain,
            )
        )
    return findings


class _LazyTimingSession:
    """Spawn the local timing worker only when remote inference is unavailable."""

    def __init__(self, owner: LocalMovieAnalysis, attempt: Path) -> None:
        self._owner = owner
        self._attempt = attempt
        self._proc: subprocess.Popen | None = None

    def get_process(self) -> subprocess.Popen:
        if self._proc is None:
            if self._owner.command is None:
                raise FamilyFilterError(
                    "Local timing runtime is not configured for fallback"
                )
            self._proc = subprocess.Popen(
                self._owner.command,
                # On Windows a child can keep its working directory locked until
                # every launcher process has exited. Use the stable parent so the
                # per-run directory can always be cleaned independently.
                cwd=self._attempt.parent,
                env=self._owner.environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        return self._proc

    def close(self) -> None:
        timing = self._proc
        self._proc = None
        if timing is not None and timing.poll() is None:
            try:
                if timing.stdin is not None:
                    timing.stdin.close()
                timing.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                if timing.poll() is None:
                    timing.kill()


class LocalMovieAnalysis:
    def __init__(
        self,
        *,
        ffmpeg: Path,
        timing_python: Path | None = None,
        snapshot: Path | None = None,
        environment: dict[str, str] | None = None,
        stop: threading.Event,
        remote_asr_url: str | None = None,
        remote_asr_model: str = "crisperwhisper-2-small",
        remote_align_enabled: bool = True,
        fallback_local: bool = True,
        remote_ollama_url: str | None = None,
        vision_model: str | None = None,
        scan_mode: FamilyScanMode = "thorough",
        coarse_step_seconds: int = 12,
        guided_window_pad_seconds: int = 150,
        scene_cues: Sequence[str] = (),
        advisory_severity: str | None = None,
        direct_hint_windows: Sequence[tuple[int, int]] = (),
        vision_scout: VisionScout | None = None,
        scout_step_seconds: int = 2,
    ):
        if timing_python is None and not remote_asr_url:
            raise FamilyFilterError(
                "Configure a local timing runtime or an external ASR server first"
            )
        self.ffmpeg = ffmpeg
        self.command = (
            timing_command(timing_python, snapshot)
            if timing_python is not None
            else None
        )
        self.environment = dict(environment) if environment is not None else {}
        self.stop = stop
        self.remote_asr_url = remote_asr_url
        self.remote_asr_model = remote_asr_model
        self.remote_align_enabled = remote_align_enabled
        self.fallback_local = fallback_local
        self.remote_ollama_url = remote_ollama_url
        self.vision_model = vision_model
        normalized_mode, spec = resolve_scan_mode_spec(scan_mode)
        self.scan_mode = normalized_mode
        self._scan_spec = spec
        self.coarse_step_seconds = max(0, min(60, int(coarse_step_seconds)))
        self.guided_window_pad_seconds = max(
            30, min(600, int(guided_window_pad_seconds))
        )
        self.scene_cues = tuple(str(c).strip() for c in scene_cues if str(c).strip())
        self.advisory_severity = (
            str(advisory_severity).strip().lower() if advisory_severity else None
        )
        self.direct_hint_windows: tuple[tuple[int, int], ...] = tuple(
            (int(s), int(e)) for s, e in direct_hint_windows if int(e) > int(s)
        )
        self.vision_scout = vision_scout
        self.scout_step_seconds = max(1, min(10, int(scout_step_seconds)))

    @contextmanager
    def _timing_process(self, attempt: Path) -> Iterator[_LazyTimingSession]:
        session = _LazyTimingSession(self, attempt)
        try:
            yield session
        finally:
            session.close()

    def transcribe(
        self,
        source: Path,
        attempt: Path,
        *,
        duration: int,
        audio_index: int,
        progress: Callable[[int, int], None] | None = None,
        checkpoint_root: Path | None = None,
    ) -> list[TimedWord]:
        """Collect the full selected track without initializing a vision client."""
        attempt = attempt.resolve()
        deadline = time.monotonic() + _MAX_SCAN_SECONDS
        transcript: list[TimedWord] = []
        with self._timing_process(attempt) as timing:
            for start in range(0, duration, CHUNK_MS):
                end = min(duration, start + CHUNK_MS)
                words = self._transcribe_chunk(
                    timing,
                    source,
                    attempt,
                    start=start,
                    duration=duration,
                    audio_index=audio_index,
                    deadline=deadline,
                    checkpoint_root=checkpoint_root,
                )
                merge_chunk_words(transcript, owned_chunk_words(words, start, end))
                if progress is not None:
                    progress(end, duration)
        return sorted(transcript, key=lambda word: word.start_ms)

    def scan(  # noqa: C901
        self,
        source: Path,
        attempt: Path,
        *,
        duration: int,
        audio_index: int,
        video_index: int,
        progress_callback: Callable[[str, float], None] | None = None,
        words_out: list[TimedWord] | None = None,
        checkpoint_root: Path | None = None,
    ) -> tuple[Finding, ...]:
        attempt = attempt.resolve()
        deadline = time.monotonic() + _MAX_SCAN_SECONDS
        findings = []
        total_chunks = max(1, math.ceil(duration / CHUNK_MS))
        if checkpoint_root is not None:
            checkpoint_root = checkpoint_root.resolve()
            checkpoint_root.mkdir(parents=True, exist_ok=True)
        with (
            LocalVision(
                base_url=self.remote_ollama_url, model=self.vision_model
            ) as vision,
            self._timing_process(attempt) as timing,
        ):
            vision.check()
            if self._scan_spec.split_passes:
                return self._scan_split_passes(
                    timing,
                    vision,
                    source,
                    attempt,
                    duration=duration,
                    audio_index=audio_index,
                    video_index=video_index,
                    deadline=deadline,
                    progress_callback=progress_callback,
                    words_out=words_out,
                    checkpoint_root=checkpoint_root,
                )
            for idx, start in enumerate(range(0, duration, CHUNK_MS)):
                chunk_end = min(start + CHUNK_MS, duration)
                ckpt_path = (
                    checkpoint_root / f"scan-chunk-{start:09d}.json"
                    if checkpoint_root is not None
                    else None
                )
                cached = (
                    _read_scan_chunk_checkpoint(
                        ckpt_path,
                        duration,
                        require_vision=self._scan_spec.include_vision,
                    )
                    if ckpt_path is not None
                    else None
                )
                if cached is not None:
                    chunk_findings, owned = cached
                    if progress_callback is not None:
                        progress_callback(
                            f"Resuming chunk {idx + 1}/{total_chunks} (cached)…",
                            round(5.0 + ((idx + 1) / total_chunks) * 90.0, 1),
                        )
                else:
                    if progress_callback is not None:
                        progress_callback(
                            f"Transcribing audio chunk {idx + 1}/{total_chunks}…",
                            round(5.0 + (idx / total_chunks) * 90.0, 1),
                        )
                    chunk_findings, chunk_words = self._scan_chunk_with_words(
                        timing,
                        vision,
                        source,
                        attempt,
                        start=start,
                        duration=duration,
                        audio_index=audio_index,
                        video_index=video_index,
                        deadline=deadline,
                        chunk_index=idx,
                        total_chunks=total_chunks,
                        progress_callback=progress_callback,
                    )
                    owned = owned_chunk_words(chunk_words, start, chunk_end)
                    if ckpt_path is not None:
                        _write_scan_chunk_checkpoint(
                            ckpt_path,
                            chunk_findings,
                            owned,
                            scan_mode=self.scan_mode,
                        )
                findings.extend(chunk_findings)
                if words_out is not None:
                    merge_chunk_words(words_out, owned)
                if len(findings) > 5000:
                    raise FamilyFilterError(
                        "The movie exceeded the Family finding limit"
                    )
        return tuple(findings)

    def _transcribe_chunk(
        self,
        timing,
        source: Path,
        attempt: Path,
        *,
        start: int,
        duration: int,
        audio_index: int,
        deadline: float,
        checkpoint_root: Path | None = None,
        align: bool = False,
    ) -> list[TimedWord]:
        self._check_stop(deadline)
        left = max(0, start - OVERLAP_MS)
        right = min(duration, start + CHUNK_MS + OVERLAP_MS)
        checkpoint = (
            checkpoint_root / f"chunk-{start:09d}.json" if checkpoint_root else None
        )
        if checkpoint is not None and checkpoint.exists():
            if checkpoint.is_symlink():
                raise FamilyFilterError("Invalid Family audio checkpoint")
            return _read_words(checkpoint, left, right)
        with TemporaryDirectory(prefix="audio-", dir=attempt) as working:
            wav, timed = Path(working) / "input.wav", Path(working) / "words.json"
            self._extract_audio(source, left, right, audio_index, wav)
            words: list[TimedWord] | None = None
            if self.remote_asr_url:
                for attempt_idx in range(len(_REMOTE_RETRY_DELAYS) + 1):
                    try:
                        remote = transcribe_remote_audio(
                            self.remote_asr_url,
                            wav,
                            model=self.remote_asr_model,
                            language="en",
                            verbose_words=True,
                            project_id="ripweaver",
                            timeout=300.0,
                        )
                        serialized = _clamp_remote_words(
                            [
                                {
                                    "text": row["text"],
                                    "start": row["start"],
                                    "end": row["end"],
                                    "aligned": False,
                                }
                                for row in remote["words"]
                            ],
                            max(0.0, (right - left) / 1000.0),
                        )
                        timed.write_text(json.dumps(serialized), encoding="utf-8")
                        words = _read_words(timed, left, right)
                        break
                    except (ExternalAIError, FamilyFilterError, OSError):
                        if attempt_idx < len(_REMOTE_RETRY_DELAYS):
                            self._check_stop(deadline)
                            self.stop.wait(_REMOTE_RETRY_DELAYS[attempt_idx])
                            continue
                        if not (self.fallback_local and self.command is not None):
                            raise FamilyFilterError(
                                "External ASR transcription failed and local fallback is unavailable"
                            ) from None
            if words is None:
                proc = self._ensure_process(timing, start)
                words = self._run_worker_request(
                    proc,
                    start=start,
                    left=left,
                    right=right,
                    payload={
                        "mode": "transcribe",
                        "align": align,
                        "wav": str(wav.resolve()),
                        "out": str(timed.resolve()),
                    },
                    timed=timed,
                    deadline=deadline,
                )
            if checkpoint is not None:
                # Publish only a complete and parsed chunk, refusing collisions.
                with NamedTemporaryFile(
                    dir=checkpoint.parent, suffix=".partial", delete=False
                ) as temp:
                    staged = Path(temp.name)
                    temp.write(timed.read_bytes())
                checkpoint.hardlink_to(staged)
                staged.unlink()
            return words

    def _scan_chunk(
        self,
        timing,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        start: int,
        duration: int,
        audio_index: int,
        video_index: int,
        deadline: float,
    ) -> list[Finding]:
        findings, _ = self._scan_chunk_with_words(
            timing,
            vision,
            source,
            attempt,
            start=start,
            duration=duration,
            audio_index=audio_index,
            video_index=video_index,
            deadline=deadline,
            chunk_index=0,
            total_chunks=1,
            progress_callback=None,
        )
        return findings

    def _scan_chunk_with_words(
        self,
        timing,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        start: int,
        duration: int,
        audio_index: int,
        video_index: int,
        deadline: float,
        chunk_index: int,
        total_chunks: int,
        progress_callback: Callable[[str, float], None] | None,
    ) -> tuple[list[Finding], list[TimedWord]]:
        words = self._transcribe_chunk(
            timing,
            source,
            attempt,
            start=start,
            duration=duration,
            audio_index=audio_index,
            deadline=deadline,
        )
        spec = self._scan_spec
        if progress_callback is not None:
            label = (
                f"Analyzing dialogue only ({chunk_index + 1}/{total_chunks})…"
                if not spec.include_vision
                else f"Analyzing scenes & dialogue [{self.scan_mode}] ({chunk_index + 1}/{total_chunks})…"
            )
            progress_callback(
                label,
                round(5.0 + ((chunk_index + 0.5) / total_chunks) * 90.0, 1),
            )
        if not spec.include_vision:
            return self._scan_chunk_dialogue_only(
                timing,
                vision,
                source,
                attempt,
                words=words,
                start=start,
                duration=duration,
                audio_index=audio_index,
                deadline=deadline,
            )
        if spec.dedup_frames:
            return self._scan_chunk_dedup(
                timing,
                vision,
                source,
                attempt,
                words=words,
                start=start,
                duration=duration,
                audio_index=audio_index,
                video_index=video_index,
                step_ms=spec.frame_step_ms,
                deadline=deadline,
            )
        findings = []
        step_ms = spec.frame_step_ms
        step_sec = max(1, step_ms // 1000)
        select_expr = (
            "select='isnan(prev_selected_t)+gt(floor(t),floor(prev_selected_t))',scale=320:-2"
            if step_sec == 1
            else f"select='isnan(prev_selected_t)+gt(floor(t/{step_sec}),floor(prev_selected_t/{step_sec}))',scale=320:-2"
        )
        for window in range(start, min(start + CHUNK_MS, duration), spec.window_ms):
            self._check_stop(deadline)
            end = min(window + spec.window_ms, duration)
            nearby_indices = [
                index
                for index, word in enumerate(words)
                if word.end_ms >= window - 1000 and word.start_ms < end + 1000
            ]
            nearby = [words[index] for index in nearby_indices]
            with TemporaryDirectory(prefix="frames-", dir=attempt) as working:
                count = max(1, math.ceil((end - window) / step_ms))
                directory = Path(working)
                _extract(
                    self.ffmpeg,
                    source,
                    window,
                    end - window,
                    [
                        "-map",
                        f"0:{video_index}",
                        "-an",
                        "-vf",
                        select_expr,
                        "-fps_mode",
                        "passthrough",
                        "-frames:v",
                        str(count),
                        "-c:v",
                        "mjpeg",
                        "-q:v",
                        "5",
                        str(directory / "frame-%02d.jpg"),
                    ],
                )
                frames = sorted(directory.glob("frame-*.jpg"))
                if (step_sec == 1 and len(frames) != count) or (
                    step_sec > 1 and not (1 <= len(frames) <= count)
                ):
                    raise FamilyFilterError("A visual window is missing sampled frames")
                result = self._classify_with_retry(
                    vision, frames, [word.text for word in nearby], deadline
                )
            if result.dialogue:
                # Nyra tightens only the words a dialogue hit actually names.
                words = self._tighten_hits(
                    timing,
                    source,
                    attempt,
                    words=words,
                    nearby_indices=nearby_indices,
                    hits=result.dialogue,
                    duration=duration,
                    audio_index=audio_index,
                    deadline=deadline,
                )
                nearby = [words[index] for index in nearby_indices]
            if step_ms == 1000:
                findings.extend(_window_findings(result, nearby, window, duration))
            else:
                findings.extend(
                    _window_findings(result, nearby, window, duration, step_ms)
                )
        return findings, words

    def _scan_chunk_dialogue_only(
        self,
        timing,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        words: list[TimedWord],
        start: int,
        duration: int,
        audio_index: int,
        deadline: float,
    ) -> tuple[list[Finding], list[TimedWord]]:
        findings: list[Finding] = []
        chunk_end = min(start + CHUNK_MS, duration)
        eligible = [
            index
            for index, word in enumerate(words)
            if word.end_ms >= start - 1000 and word.start_ms < chunk_end + 1000
        ]
        batch_size = 400
        for offset in range(0, len(eligible), batch_size):
            self._check_stop(deadline)
            batch_indices = eligible[offset : offset + batch_size]
            batch_words = [words[index] for index in batch_indices]
            if not batch_words:
                continue
            result = self._classify_dialogue_with_retry(
                vision, [word.text for word in batch_words], deadline
            )
            if result.dialogue:
                words = self._tighten_hits(
                    timing,
                    source,
                    attempt,
                    words=words,
                    nearby_indices=batch_indices,
                    hits=result.dialogue,
                    duration=duration,
                    audio_index=audio_index,
                    deadline=deadline,
                )
                batch_words = [words[index] for index in batch_indices]
            window_start = max(start, batch_words[0].start_ms)
            findings.extend(
                _window_findings(
                    WindowFindings(dialogue=result.dialogue, scenes=()),
                    batch_words,
                    window_start,
                    duration,
                )
            )
        return findings, words

    def _tighten_hits(
        self,
        timing,
        source: Path,
        attempt: Path,
        *,
        words: list[TimedWord],
        nearby_indices: list[int],
        hits,
        duration: int,
        audio_index: int,
        deadline: float,
    ) -> list[TimedWord]:
        selected = sorted({
            nearby_indices[position]
            for hit in hits
            for position in range(hit.first, hit.last + 1)
            if 0 <= position < len(nearby_indices)
        })
        if not selected or all(words[index].aligned for index in selected):
            return words
        left = max(0, words[selected[0]].start_ms - SCAN_ALIGN_PADDING_MS)
        right = min(
            duration,
            words[selected[-1]].end_ms + SCAN_ALIGN_PADDING_MS,
            left + MAX_ALIGN_CLIP_MS,
        )
        try:
            return self._align_range(
                timing,
                source,
                attempt,
                words=words,
                left=left,
                right=right,
                audio_index=audio_index,
                deadline=deadline,
            )
        except FamilyFilterError:
            # Keep unaligned words (conservatively marked uncertain with wider padding)
            # instead of aborting an entire multi-hour movie scan on one alignment clip.
            return words

    def _align_range(
        self,
        timing,
        source: Path,
        attempt: Path,
        *,
        words: list[TimedWord],
        left: int,
        right: int,
        audio_index: int,
        deadline: float,
    ) -> list[TimedWord]:
        indices = [
            index
            for index, word in enumerate(words)
            if word.end_ms > left and word.start_ms < right
        ]
        if not any(_SPEECH.search(words[index].text) for index in indices):
            return words
        aligned = self._align_clip(
            timing,
            source,
            attempt,
            left=left,
            right=right,
            clip_words=[words[index] for index in indices],
            audio_index=audio_index,
            deadline=deadline,
        )
        return apply_aligned_clip(words, indices, aligned)

    def _ensure_process(self, timing, start: int):
        proc = (
            timing.get_process() if isinstance(timing, _LazyTimingSession) else timing
        )
        self._require_running(proc, start)
        return proc

    def _require_running(self, timing, start: int) -> None:
        if timing.poll() is not None:
            detail = _format_worker_detail(start=start, returncode=timing.returncode)
            raise FamilyFilterError(
                f"The local timing runtime stopped before accepting audio{detail}"
            )

    def _extract_audio(
        self, source: Path, left: int, right: int, audio_index: int, wav: Path
    ) -> None:
        _extract(
            self.ffmpeg,
            source,
            left,
            right - left,
            [
                "-map",
                f"0:{audio_index}",
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(wav),
            ],
        )

    def _run_worker_request(
        self,
        timing,
        *,
        start: int,
        left: int,
        right: int,
        payload: dict[str, object],
        timed: Path,
        deadline: float,
    ) -> list[TimedWord]:
        try:
            timing.stdin.write(json.dumps(payload) + "\n")
            timing.stdin.flush()
        except OSError as exc:
            detail = _format_worker_detail(start=start, returncode=timing.poll())
            raise FamilyFilterError(
                f"The local timing runtime could not accept the audio chunk{detail}"
            ) from exc
        word_deadline = min(deadline, time.monotonic() + 1200)
        while not timed.exists():
            if self.stop.is_set():
                raise FamilyFilterError("Local Family analysis stopped")
            if time.monotonic() >= word_deadline:
                extra = (
                    "limit=1200s" if word_deadline < deadline else "overall scan limit"
                )
                detail = _format_worker_detail(start=start, timed=timed, extra=extra)
                raise FamilyFilterError(f"Local Family analysis timed out{detail}")
            if timing.poll() is not None:
                detail = _format_worker_detail(
                    start=start, timed=timed, returncode=timing.returncode
                )
                raise FamilyFilterError(
                    f"The local timing runtime stopped before returning words{detail}"
                )
            self.stop.wait(0.25)
        return _read_words(timed, left, right)

    def _classify_with_retry(
        self,
        vision: LocalVision,
        frames: list[Path],
        words: list[str],
        deadline: float,
    ) -> WindowFindings:
        for attempt_idx in range(len(_VISION_RETRY_DELAYS) + 1):
            self._check_stop(deadline)
            try:
                return vision.classify(frames, words)
            except FamilyFilterError:
                if attempt_idx >= len(_VISION_RETRY_DELAYS):
                    raise
                self.stop.wait(_VISION_RETRY_DELAYS[attempt_idx])
        raise FamilyFilterError("Vision classification failed")

    def _extract_chunk_frames(
        self,
        source: Path,
        directory: Path,
        *,
        start: int,
        chunk_end: int,
        video_index: int,
        step_ms: int,
    ) -> list[tuple[Path, int]]:
        step_sec = max(1, step_ms // 1000)
        select_expr = (
            "select='isnan(prev_selected_t)+gt(floor(t),floor(prev_selected_t))',scale=320:-2"
            if step_sec == 1
            else f"select='isnan(prev_selected_t)+gt(floor(t/{step_sec}),floor(prev_selected_t/{step_sec}))',scale=320:-2"
        )
        max_frames = max(1, math.ceil((chunk_end - start) / step_ms))
        _extract(
            self.ffmpeg,
            source,
            start,
            chunk_end - start,
            [
                "-map",
                f"0:{video_index}",
                "-an",
                "-vf",
                select_expr,
                "-fps_mode",
                "passthrough",
                "-frames:v",
                str(max_frames),
                "-c:v",
                "mjpeg",
                "-q:v",
                "5",
                str(directory / "frame-%03d.jpg"),
            ],
        )
        raw_frames = sorted(directory.glob("frame-*.jpg"))
        frames_with_ts = [
            (frame, min(chunk_end, start + idx * step_ms))
            for idx, frame in enumerate(raw_frames)
        ]
        return _filter_static_and_dark_frames(frames_with_ts)

    def _scan_chunk_dedup(
        self,
        timing,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        words: list[TimedWord],
        start: int,
        duration: int,
        audio_index: int,
        video_index: int,
        step_ms: int,
        deadline: float,
    ) -> tuple[list[Finding], list[TimedWord]]:
        chunk_end = min(start + CHUNK_MS, duration)
        with TemporaryDirectory(prefix="cframes-", dir=attempt) as working:
            unique_frames = self._extract_chunk_frames(
                source,
                Path(working),
                start=start,
                chunk_end=chunk_end,
                video_index=video_index,
                step_ms=step_ms,
            )
            if not unique_frames:
                return self._scan_chunk_dialogue_only(
                    timing,
                    vision,
                    source,
                    attempt,
                    words=words,
                    start=start,
                    duration=duration,
                    audio_index=audio_index,
                    deadline=deadline,
                )
            findings: list[Finding] = []
            batch_size = 6
            for offset in range(0, len(unique_frames), batch_size):
                self._check_stop(deadline)
                batch = unique_frames[offset : offset + batch_size]
                batch_paths = [p for p, _ in batch]
                batch_ts = [ts for _, ts in batch]
                win_start = batch_ts[0]
                win_end = min(duration, batch_ts[-1] + step_ms)
                nearby_indices = [
                    index
                    for index, word in enumerate(words)
                    if word.end_ms >= win_start - 1000
                    and word.start_ms < win_end + 1000
                ]
                nearby = [words[index] for index in nearby_indices]
                result = self._classify_with_retry(
                    vision, batch_paths, [w.text for w in nearby], deadline
                )
                if result.dialogue:
                    words = self._tighten_hits(
                        timing,
                        source,
                        attempt,
                        words=words,
                        nearby_indices=nearby_indices,
                        hits=result.dialogue,
                        duration=duration,
                        audio_index=audio_index,
                        deadline=deadline,
                    )
                    nearby = [words[index] for index in nearby_indices]
                findings.extend(
                    _window_findings(
                        result,
                        nearby,
                        win_start,
                        duration,
                        frame_step_ms=step_ms,
                        frame_timestamps_ms=batch_ts,
                    )
                )
            return findings, words

    def _scan_split_passes(
        self,
        timing,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        duration: int,
        audio_index: int,
        video_index: int,
        deadline: float,
        progress_callback: Callable[[str, float], None] | None,
        words_out: list[TimedWord] | None,
        checkpoint_root: Path | None,
    ) -> tuple[Finding, ...]:
        chunk_starts = list(range(0, duration, CHUNK_MS))
        chunk_words_map = self._run_split_audio_pass(
            timing,
            source,
            attempt,
            chunk_starts=chunk_starts,
            duration=duration,
            audio_index=audio_index,
            deadline=deadline,
            progress_callback=progress_callback,
            checkpoint_root=checkpoint_root,
        )
        all_findings, all_words = self._run_split_dialogue_pass(
            timing,
            vision,
            source,
            attempt,
            chunk_starts=chunk_starts,
            chunk_words_map=chunk_words_map,
            duration=duration,
            audio_index=audio_index,
            deadline=deadline,
            progress_callback=progress_callback,
            words_out=words_out,
            checkpoint_root=checkpoint_root,
        )
        if self._scan_spec.coarse_to_fine:
            vision_findings = self._run_guided_and_coarse_vision_pass(
                vision,
                source,
                attempt,
                all_words=all_words,
                duration=duration,
                video_index=video_index,
                deadline=deadline,
                progress_callback=progress_callback,
                checkpoint_root=checkpoint_root,
            )
        else:
            vision_findings = self._run_split_vision_pass(
                vision,
                source,
                attempt,
                chunk_starts=chunk_starts,
                duration=duration,
                video_index=video_index,
                deadline=deadline,
                progress_callback=progress_callback,
                checkpoint_root=checkpoint_root,
            )
        all_findings.extend(vision_findings)
        if len(all_findings) > 5000:
            raise FamilyFilterError("The movie exceeded the Family finding limit")
        return tuple(all_findings)

    def _run_split_audio_pass(
        self,
        timing,
        source: Path,
        attempt: Path,
        *,
        chunk_starts: list[int],
        duration: int,
        audio_index: int,
        deadline: float,
        progress_callback: Callable[[str, float], None] | None,
        checkpoint_root: Path | None,
    ) -> dict[int, list[TimedWord]]:
        total_chunks = max(1, len(chunk_starts))
        chunk_words_map: dict[int, list[TimedWord]] = {}
        pass_label = "Pass 1/4" if self._scan_spec.coarse_to_fine else "Pass 1/3"
        for idx, start in enumerate(chunk_starts):
            self._check_stop(deadline)
            chunk_end = min(start + CHUNK_MS, duration)
            ckpt = (
                checkpoint_root / f"audio-chunk-{start:09d}.json"
                if checkpoint_root is not None
                else None
            )
            cached = (
                _read_scan_chunk_checkpoint(ckpt, duration, require_vision=False)
                if ckpt is not None
                else None
            )
            if cached is not None:
                chunk_words_map[start] = cached[1]
            else:
                if progress_callback is not None:
                    progress_callback(
                        f"{pass_label} · Transcribing audio ({idx + 1}/{total_chunks})…",
                        round(5.0 + (idx / total_chunks) * 35.0, 1),
                    )
                raw_words = self._transcribe_chunk(
                    timing,
                    source,
                    attempt,
                    start=start,
                    duration=duration,
                    audio_index=audio_index,
                    deadline=deadline,
                )
                owned = owned_chunk_words(raw_words, start, chunk_end)
                if ckpt is not None:
                    _write_scan_chunk_checkpoint(
                        ckpt, [], owned, scan_mode="audio_only"
                    )
                chunk_words_map[start] = owned
        return chunk_words_map

    def _run_split_dialogue_pass(
        self,
        timing,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        chunk_starts: list[int],
        chunk_words_map: dict[int, list[TimedWord]],
        duration: int,
        audio_index: int,
        deadline: float,
        progress_callback: Callable[[str, float], None] | None,
        words_out: list[TimedWord] | None,
        checkpoint_root: Path | None,
    ) -> tuple[list[Finding], list[TimedWord]]:
        total_chunks = max(1, len(chunk_starts))
        findings: list[Finding] = []
        all_words: list[TimedWord] = []
        pass_label = "Pass 2/4" if self._scan_spec.coarse_to_fine else "Pass 2/3"
        for idx, start in enumerate(chunk_starts):
            self._check_stop(deadline)
            ckpt = (
                checkpoint_root / f"dialogue-chunk-{start:09d}.json"
                if checkpoint_root is not None
                else None
            )
            cached = (
                _read_scan_chunk_checkpoint(ckpt, duration, require_vision=False)
                if ckpt is not None
                else None
            )
            if cached is not None:
                d_findings, d_words = cached
            else:
                if progress_callback is not None:
                    progress_callback(
                        f"{pass_label} · Reviewing dialogue ({idx + 1}/{total_chunks})…",
                        round(40.0 + (idx / total_chunks) * 12.0, 1),
                    )
                d_findings, d_words = self._scan_chunk_dialogue_only(
                    timing,
                    vision,
                    source,
                    attempt,
                    words=list(chunk_words_map[start]),
                    start=start,
                    duration=duration,
                    audio_index=audio_index,
                    deadline=deadline,
                )
                if ckpt is not None:
                    _write_scan_chunk_checkpoint(
                        ckpt, d_findings, d_words, scan_mode="audio_only"
                    )
            findings.extend(d_findings)
            merge_chunk_words(all_words, d_words)
            if words_out is not None:
                merge_chunk_words(words_out, d_words)
        return findings, all_words

    def _scan_vision_segment(
        self,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        seg_start: int,
        seg_end: int,
        duration: int,
        video_index: int,
        step_ms: int,
        deadline: float,
        ckpt: Path | None,
    ) -> list[Finding]:
        if ckpt is not None:
            cached = _read_scan_chunk_checkpoint(ckpt, duration, require_vision=True)
            if cached is not None:
                return cached[0]
        v_findings: list[Finding] = []
        with TemporaryDirectory(prefix="vframes-", dir=attempt) as working:
            unique_frames = self._extract_chunk_frames(
                source,
                Path(working),
                start=seg_start,
                chunk_end=seg_end,
                video_index=video_index,
                step_ms=step_ms,
            )
            for offset in range(0, len(unique_frames), 6):
                self._check_stop(deadline)
                batch = unique_frames[offset : offset + 6]
                batch_paths = [p for p, _ in batch]
                batch_ts = [ts for _, ts in batch]
                result = self._classify_scenes_with_retry(vision, batch_paths, deadline)
                v_findings.extend(
                    _window_findings(
                        result,
                        [],
                        batch_ts[0],
                        duration,
                        frame_step_ms=step_ms,
                        frame_timestamps_ms=batch_ts,
                    )
                )
        if ckpt is not None:
            _write_scan_chunk_checkpoint(
                ckpt, v_findings, [], scan_mode=self.scan_mode
            )
        return v_findings

    def _run_split_vision_pass(
        self,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        chunk_starts: list[int],
        duration: int,
        video_index: int,
        deadline: float,
        progress_callback: Callable[[str, float], None] | None,
        checkpoint_root: Path | None,
    ) -> list[Finding]:
        total_chunks = max(1, len(chunk_starts))
        step_ms = self._scan_spec.frame_step_ms
        findings: list[Finding] = []
        for idx, start in enumerate(chunk_starts):
            self._check_stop(deadline)
            chunk_end = min(start + CHUNK_MS, duration)
            ckpt = (
                checkpoint_root / f"vision-chunk-{start:09d}.json"
                if checkpoint_root is not None
                else None
            )
            if progress_callback is not None:
                progress_callback(
                    f"Pass 3/3 · Scanning changing frames ({idx + 1}/{total_chunks})…",
                    round(52.0 + (idx / total_chunks) * 43.0, 1),
                )
            findings.extend(
                self._scan_vision_segment(
                    vision,
                    source,
                    attempt,
                    seg_start=start,
                    seg_end=chunk_end,
                    duration=duration,
                    video_index=video_index,
                    step_ms=step_ms,
                    deadline=deadline,
                    ckpt=ckpt,
                )
            )
            if len(findings) > 5000:
                raise FamilyFilterError("The movie exceeded the Family finding limit")
        return findings

    @staticmethod
    def _split_segments(
        intervals: Sequence[tuple[int, int]],
    ) -> list[tuple[int, int]]:
        segments: list[tuple[int, int]] = []
        for start, end in intervals:
            cursor = start
            while cursor < end:
                seg_end = min(end, cursor + CHUNK_MS)
                segments.append((cursor, seg_end))
                cursor = seg_end
        return segments

    def _effective_coarse_step_seconds(
        self, guided_windows: list[tuple[int, int]]
    ) -> int:
        if not self._scan_spec.advisory_guided:
            return max(4, int(self.coarse_step_seconds or 12))
        if self.coarse_step_seconds > 0:
            return max(4, int(self.coarse_step_seconds))
        if guided_windows or self.advisory_severity == "none":
            return 0
        return 12

    def _scan_segment_list(
        self,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        segments: list[tuple[int, int]],
        step_ms: int,
        label_prefix: str,
        ckpt_prefix: str,
        pct_start: float,
        pct_span: float,
        duration: int,
        video_index: int,
        deadline: float,
        progress_callback: Callable[[str, float], None] | None,
        checkpoint_root: Path | None,
    ) -> list[Finding]:
        collected: list[Finding] = []
        total = max(1, len(segments))
        for idx, (seg_start, seg_end) in enumerate(segments):
            self._check_stop(deadline)
            if progress_callback is not None:
                progress_callback(
                    f"{label_prefix} ({idx + 1}/{total})…",
                    round(pct_start + (idx / total) * pct_span, 1),
                )
            ckpt = (
                checkpoint_root / f"{ckpt_prefix}-{seg_start:09d}-{seg_end:09d}.json"
                if checkpoint_root is not None
                else None
            )
            collected.extend(
                self._scan_vision_segment(
                    vision,
                    source,
                    attempt,
                    seg_start=seg_start,
                    seg_end=seg_end,
                    duration=duration,
                    video_index=video_index,
                    step_ms=step_ms,
                    deadline=deadline,
                    ckpt=ckpt,
                )
            )
        return collected

    @staticmethod
    def _reconcile_coarse_and_zoom(
        guided_findings: list[Finding],
        zoom_findings: list[Finding],
        coarse_hits: list[Finding],
        *,
        duration: int,
        zoom_pad_ms: int,
    ) -> list[Finding]:
        refined_pool = guided_findings + zoom_findings
        kept: list[Finding] = list(guided_findings)
        kept.extend(zoom_findings)
        for hit in coarse_hits:
            win_s = max(0, hit.start_ms - zoom_pad_ms)
            win_e = min(duration, hit.end_ms + zoom_pad_ms)
            if not any(f.end_ms > win_s and f.start_ms < win_e for f in refined_pool):
                kept.append(hit.model_copy(update={"uncertain": True}))
        return kept

    @staticmethod
    def _read_scout_checkpoint(ckpt: Path | None) -> list[tuple[int, int]] | None:
        if ckpt is None or not ckpt.is_file() or ckpt.is_symlink():
            return None
        try:
            raw = json.loads(ckpt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, list):
            return None
        return [
            (pair[0], pair[1])
            for pair in raw
            if isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(v, int) for v in pair)
        ]

    def _run_scout_sweep(
        self,
        source: Path,
        attempt: Path,
        *,
        uncovered: list[tuple[int, int]],
        duration: int,
        video_index: int,
        deadline: float,
        progress_callback: Callable[[str, float], None] | None,
        checkpoint_root: Path | None,
    ) -> list[tuple[int, int]]:
        scout = self.vision_scout
        if scout is None or not uncovered:
            return []
        step_ms = self.scout_step_seconds * 1000
        segments = self._split_segments(uncovered)
        total = max(1, len(segments))
        flagged_windows: list[tuple[int, int]] = []
        pad_ms = 20_000
        for idx, (seg_start, seg_end) in enumerate(segments):
            self._check_stop(deadline)
            if progress_callback is not None:
                progress_callback(
                    f"Pass 3/4 · Fast Vision Scout (NudeNet + SigLIP) ({idx + 1}/{total})…",
                    round(52.0 + (idx / total) * 20.0, 1),
                )
            ckpt = (
                checkpoint_root / f"scout-seg-{seg_start:09d}-{seg_end:09d}.json"
                if checkpoint_root is not None
                else None
            )
            cached = self._read_scout_checkpoint(ckpt)
            if cached is not None:
                flagged_windows.extend(cached)
                continue
            with TemporaryDirectory(prefix="sframes-", dir=attempt) as working:
                frames = self._extract_chunk_frames(
                    source,
                    Path(working),
                    start=seg_start,
                    chunk_end=seg_end,
                    video_index=video_index,
                    step_ms=step_ms,
                )
                seg_hits = [
                    (
                        max(0, hit.timestamp_ms - pad_ms),
                        min(duration, hit.timestamp_ms + pad_ms),
                    )
                    for hit in scout.score_frames(frames)
                ]
            seg_merged = merge_intervals(seg_hits, max_end=duration)
            if ckpt is not None:
                ckpt.parent.mkdir(parents=True, exist_ok=True)
                ckpt.write_text(
                    json.dumps([[s, e] for s, e in seg_merged]), encoding="utf-8"
                )
            flagged_windows.extend(seg_merged)
        return flagged_windows

    def _collect_hint_windows(
        self,
        vision: LocalVision,
        all_words: list[TimedWord],
        duration: int,
        progress_callback: Callable[[str, float], None] | None,
    ) -> list[tuple[int, int]]:
        anchored: list[tuple[int, int]] = []
        if self._scan_spec.advisory_guided and self.scene_cues:
            if progress_callback is not None:
                progress_callback(
                    "Pass 3/4 · Matching advisory cues to transcript…",
                    52.0,
                )
            anchored = anchor_cues_to_windows(
                self.scene_cues,
                all_words,
                duration,
                matcher_fn=vision.locate_scene_cues,
                pad_ms=self.guided_window_pad_seconds * 1000,
            )
        return merge_intervals(
            list(self.direct_hint_windows) + anchored, max_end=duration
        )

    def _run_guided_and_coarse_vision_pass(
        self,
        vision: LocalVision,
        source: Path,
        attempt: Path,
        *,
        all_words: list[TimedWord],
        duration: int,
        video_index: int,
        deadline: float,
        progress_callback: Callable[[str, float], None] | None,
        checkpoint_root: Path | None,
    ) -> list[Finding]:
        guided_windows = self._collect_hint_windows(
            vision, all_words, duration, progress_callback
        )
        if self.vision_scout is not None:
            try:
                scout_windows = self._run_scout_sweep(
                    source,
                    attempt,
                    uncovered=subtract_intervals(duration, guided_windows),
                    duration=duration,
                    video_index=video_index,
                    deadline=deadline,
                    progress_callback=progress_callback,
                    checkpoint_root=checkpoint_root,
                )
                judge_windows = merge_intervals(
                    guided_windows + scout_windows, max_end=duration
                )
                return self._scan_segment_list(
                    vision,
                    source,
                    attempt,
                    segments=self._split_segments(judge_windows),
                    step_ms=1000,
                    label_prefix="Pass 4/4 · Verifying flagged windows with VLM 1fps",
                    ckpt_prefix="judge-seg",
                    pct_start=72.0,
                    pct_span=23.0,
                    duration=duration,
                    video_index=video_index,
                    deadline=deadline,
                    progress_callback=progress_callback,
                    checkpoint_root=checkpoint_root,
                )
            except (VisionScoutUnavailableError, ExternalAIError):
                pass

        guided_findings = (
            self._scan_segment_list(
                vision,
                source,
                attempt,
                segments=self._split_segments(guided_windows),
                step_ms=1000,
                label_prefix="Pass 3/4 · Scanning guided cue window",
                ckpt_prefix="guided-seg",
                pct_start=52.0,
                pct_span=18.0,
                duration=duration,
                video_index=video_index,
                deadline=deadline,
                progress_callback=progress_callback,
                checkpoint_root=checkpoint_root,
            )
            if guided_windows
            else []
        )

        effective_coarse_sec = self._effective_coarse_step_seconds(guided_windows)
        if effective_coarse_sec <= 0:
            return guided_findings

        coarse_hits = self._scan_segment_list(
            vision,
            source,
            attempt,
            segments=self._split_segments(subtract_intervals(duration, guided_windows)),
            step_ms=effective_coarse_sec * 1000,
            label_prefix=f"Pass 4/4 · Coarse safety sweep 1/{effective_coarse_sec}s",
            ckpt_prefix="coarse-seg",
            pct_start=70.0,
            pct_span=15.0,
            duration=duration,
            video_index=video_index,
            deadline=deadline,
            progress_callback=progress_callback,
            checkpoint_root=checkpoint_root,
        )
        if not coarse_hits:
            return guided_findings

        zoom_pad_ms = 30_000
        zoom_merged = merge_intervals(
            [
                (max(0, h.start_ms - zoom_pad_ms), min(duration, h.end_ms + zoom_pad_ms))
                for h in coarse_hits
            ],
            max_end=duration,
        )
        zoom_uncovered = [
            (z_start + u_start, z_start + u_end)
            for z_start, z_end in zoom_merged
            for u_start, u_end in subtract_intervals(
                z_end - z_start,
                [(g_s - z_start, g_e - z_start) for g_s, g_e in guided_windows],
            )
        ]
        zoom_findings = self._scan_segment_list(
            vision,
            source,
            attempt,
            segments=self._split_segments(zoom_uncovered),
            step_ms=1000,
            label_prefix="Pass 4/4 · Zooming flagged scene 1fps",
            ckpt_prefix="zoom-seg",
            pct_start=85.0,
            pct_span=10.0,
            duration=duration,
            video_index=video_index,
            deadline=deadline,
            progress_callback=progress_callback,
            checkpoint_root=checkpoint_root,
        )
        return self._reconcile_coarse_and_zoom(
            guided_findings,
            zoom_findings,
            coarse_hits,
            duration=duration,
            zoom_pad_ms=zoom_pad_ms,
        )

    def _classify_scenes_with_retry(
        self,
        vision: LocalVision,
        frames: list[Path],
        deadline: float,
    ) -> WindowFindings:
        for attempt_idx in range(len(_VISION_RETRY_DELAYS) + 1):
            self._check_stop(deadline)
            try:
                return vision.classify_scenes_only(frames)
            except FamilyFilterError:
                if attempt_idx >= len(_VISION_RETRY_DELAYS):
                    raise
                self.stop.wait(_VISION_RETRY_DELAYS[attempt_idx])
        raise FamilyFilterError("Scene classification failed")

    def _classify_dialogue_with_retry(
        self,
        vision: LocalVision,
        words: list[str],
        deadline: float,
    ) -> WindowFindings:
        for attempt_idx in range(len(_VISION_RETRY_DELAYS) + 1):
            self._check_stop(deadline)
            try:
                return vision.classify_dialogue_only(words)
            except FamilyFilterError:
                if attempt_idx >= len(_VISION_RETRY_DELAYS):
                    raise
                self.stop.wait(_VISION_RETRY_DELAYS[attempt_idx])
        raise FamilyFilterError("Dialogue classification failed")

    def _align_clip(
        self,
        timing,
        source: Path,
        attempt: Path,
        *,
        left: int,
        right: int,
        clip_words: list[TimedWord],
        audio_index: int,
        deadline: float,
    ) -> list[TimedWord]:
        self._check_stop(deadline)
        clip_sec = max(0.0, (right - left) / 1000.0)
        relative: list[dict[str, object]] = []
        prev_rel_start = 0.0
        for word in clip_words:
            rel_start = min(
                clip_sec, max(prev_rel_start, (word.start_ms - left) / 1000.0)
            )
            rel_end = min(clip_sec, max(rel_start, (word.end_ms - left) / 1000.0))
            relative.append({
                "text": word.text,
                "start": rel_start,
                "end": rel_end,
                "aligned": word.aligned,
            })
            prev_rel_start = rel_start
        with TemporaryDirectory(prefix="align-", dir=attempt) as working:
            wav, timed = Path(working) / "input.wav", Path(working) / "words.json"
            self._extract_audio(source, left, right, audio_index, wav)
            if self.remote_asr_url and self.remote_align_enabled:
                for attempt_idx in range(len(_REMOTE_RETRY_DELAYS) + 1):
                    try:
                        aligned_rows = _clamp_remote_words(
                            align_remote_audio(
                                self.remote_asr_url,
                                wav,
                                relative,
                                project_id="ripweaver",
                                timeout=300.0,
                            ),
                            clip_sec,
                        )
                        timed.write_text(json.dumps(aligned_rows), encoding="utf-8")
                        return _read_words(timed, left, right)
                    except (ExternalAIError, FamilyFilterError, OSError):
                        if attempt_idx < len(_REMOTE_RETRY_DELAYS):
                            self._check_stop(deadline)
                            self.stop.wait(_REMOTE_RETRY_DELAYS[attempt_idx])
                            continue
                        if not (self.fallback_local and self.command is not None):
                            raise FamilyFilterError(
                                "External alignment failed and local fallback is unavailable"
                            ) from None
            proc = self._ensure_process(timing, left)
            return self._run_worker_request(
                proc,
                start=left,
                left=left,
                right=right,
                payload={
                    "mode": "align",
                    "wav": str(wav.resolve()),
                    "out": str(timed.resolve()),
                    "words": relative,
                },
                timed=timed,
                deadline=deadline,
            )

    def align_spans(
        self,
        source: Path,
        attempt: Path,
        *,
        duration: int,
        audio_index: int,
        words: list[TimedWord],
        spans: list[tuple[int, int]],
        padding_ms: int = ALIGN_PADDING_MS,
        progress: Callable[[int, int], None] | None = None,
    ) -> list[TimedWord]:
        """Run Nyra only on short padded clips around the requested spans."""
        attempt = attempt.resolve()
        clips = merge_alignment_clips(spans, duration, padding_ms=padding_ms)
        updated = list(words)
        if not clips:
            return updated
        deadline = time.monotonic() + _MAX_SCAN_SECONDS
        with self._timing_process(attempt) as timing:
            for number, (left, right) in enumerate(clips, start=1):
                updated = self._align_range(
                    timing,
                    source,
                    attempt,
                    words=updated,
                    left=left,
                    right=right,
                    audio_index=audio_index,
                    deadline=deadline,
                )
                if progress is not None:
                    progress(number, len(clips))
        return updated

    def _check_stop(self, deadline: float) -> None:
        if self.stop.is_set() or time.monotonic() >= deadline:
            raise FamilyFilterError("Local Family analysis stopped or timed out")
