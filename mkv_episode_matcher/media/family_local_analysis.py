"""Feature-length local scan using isolated timing and sampled visual analysis."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from mkv_episode_matcher.core.external_ai import (
    ExternalAIError,
    align_remote_audio,
    transcribe_remote_audio,
)
from mkv_episode_matcher.media.family_filter import (
    FamilyFilterError,
    FamilyRecord,
    Finding,
)
from mkv_episode_matcher.media.family_vision import LocalVision, WindowFindings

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


def _write_scan_chunk_checkpoint(
    path: Path, findings: list[Finding], words: list[TimedWord]
) -> None:
    if path.is_symlink():
        raise FamilyFilterError("Invalid Family scan checkpoint")
    payload = json.dumps(
        {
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
    path: Path, duration: int
) -> tuple[list[Finding], list[TimedWord]] | None:
    if not path.exists() or path.is_symlink() or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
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
    for index, hit in enumerate(result.scenes):
        findings.append(
            Finding(
                finding_id=f"scene-{start}-{index}",
                category="sexual_scene",
                start_ms=max(0, start + hit.first * 1000 - 1000),
                end_ms=min(duration_ms, start + hit.last * 1000 + 2000),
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
            LocalVision(base_url=self.remote_ollama_url) as vision,
            self._timing_process(attempt) as timing,
        ):
            vision.check()
            for idx, start in enumerate(range(0, duration, CHUNK_MS)):
                chunk_end = min(start + CHUNK_MS, duration)
                ckpt_path = (
                    checkpoint_root / f"scan-chunk-{start:09d}.json"
                    if checkpoint_root is not None
                    else None
                )
                cached = (
                    _read_scan_chunk_checkpoint(ckpt_path, duration)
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
                        _write_scan_chunk_checkpoint(ckpt_path, chunk_findings, owned)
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
        if progress_callback is not None:
            progress_callback(
                f"Analyzing scenes & dialogue ({chunk_index + 1}/{total_chunks})…",
                round(5.0 + ((chunk_index + 0.5) / total_chunks) * 90.0, 1),
            )
        findings = []
        for window in range(start, min(start + CHUNK_MS, duration), WINDOW_MS):
            self._check_stop(deadline)
            end = min(window + WINDOW_MS, duration)
            nearby_indices = [
                index
                for index, word in enumerate(words)
                if word.end_ms >= window - 1000 and word.start_ms < end + 1000
            ]
            nearby = [words[index] for index in nearby_indices]
            with TemporaryDirectory(prefix="frames-", dir=attempt) as working:
                count = math.ceil((end - window) / 1000)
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
                        "select='isnan(prev_selected_t)+gt(floor(t),floor(prev_selected_t))',scale=320:-2",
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
                if len(frames) != count:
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
            findings.extend(_window_findings(result, nearby, window, duration))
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
