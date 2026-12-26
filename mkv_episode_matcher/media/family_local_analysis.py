"""Feature-length local scan using isolated timing and sampled visual analysis."""

from __future__ import annotations

import json
import math
import os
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


def _read_words(path: Path, left: int, right: int) -> list[TimedWord]:
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_WORD_BYTES + 1)
        if len(data) > _MAX_WORD_BYTES:
            raise ValueError("Oversized timing result")
        words = _WORDS.validate_json(data)
    except (OSError, ValidationError, ValueError) as exc:
        raise FamilyFilterError("Invalid local timing results") from exc
    result = []
    previous = 0.0
    for word in words:
        if not 0 <= word.start <= word.end <= (right - left) / 1000 + 0.025:
            raise FamilyFilterError("Local timing fell outside the extracted audio")
        if word.start < previous:
            raise FamilyFilterError("Local timing words arrived out of order")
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


class LocalMovieAnalysis:
    def __init__(
        self,
        *,
        ffmpeg: Path,
        timing_python: Path,
        snapshot: Path | None,
        environment: dict[str, str],
        stop: threading.Event,
    ):
        self.ffmpeg = ffmpeg
        self.command = timing_command(timing_python, snapshot)
        self.environment = environment
        self.stop = stop

    @contextmanager
    def _timing_process(self, attempt: Path) -> Iterator:
        with subprocess.Popen(
            self.command,
            # On Windows a child can keep its working directory locked until
            # every launcher process has exited. Use the stable parent so the
            # per-run directory can always be cleaned independently.
            cwd=attempt.parent,
            env=self.environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as timing:
            try:
                yield timing
            finally:
                if timing.poll() is None:
                    try:
                        if timing.stdin is not None:
                            timing.stdin.close()
                        timing.wait(timeout=10)
                    except (OSError, subprocess.TimeoutExpired):
                        if timing.poll() is None:
                            timing.kill()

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

    def scan(
        self,
        source: Path,
        attempt: Path,
        *,
        duration: int,
        audio_index: int,
        video_index: int,
    ) -> tuple[Finding, ...]:
        deadline = time.monotonic() + _MAX_SCAN_SECONDS
        findings = []
        with LocalVision() as vision, self._timing_process(attempt) as timing:
            vision.check()
            for start in range(0, duration, CHUNK_MS):
                findings.extend(
                    self._scan_chunk(
                        timing,
                        vision,
                        source,
                        attempt,
                        start=start,
                        duration=duration,
                        audio_index=audio_index,
                        video_index=video_index,
                        deadline=deadline,
                    )
                )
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
        if timing.poll() is not None:
            raise FamilyFilterError(
                "The local timing runtime stopped before accepting audio"
            )
        with TemporaryDirectory(prefix="audio-", dir=attempt) as working:
            wav, timed = Path(working) / "input.wav", Path(working) / "words.json"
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
            try:
                timing.stdin.write(
                    json.dumps({"wav": str(wav), "out": str(timed)}) + "\n"
                )
                timing.stdin.flush()
            except OSError as exc:
                raise FamilyFilterError(
                    "The local timing runtime could not accept the audio chunk"
                ) from exc
            word_deadline = min(deadline, time.monotonic() + 1200)
            while not timed.exists():
                self._check_stop(word_deadline)
                if timing.poll() is not None:
                    raise FamilyFilterError(
                        "The local timing runtime stopped before returning words"
                    )
                self.stop.wait(0.25)
            words = _read_words(timed, left, right)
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
        words = self._transcribe_chunk(
            timing,
            source,
            attempt,
            start=start,
            duration=duration,
            audio_index=audio_index,
            deadline=deadline,
        )
        findings = []
        for window in range(start, min(start + CHUNK_MS, duration), WINDOW_MS):
            self._check_stop(deadline)
            end = min(window + WINDOW_MS, duration)
            nearby = [
                word
                for word in words
                if word.end_ms >= window - 1000 and word.start_ms < end + 1000
            ]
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
                result = vision.classify(frames, [word.text for word in nearby])
                findings.extend(_window_findings(result, nearby, window, duration))
        return findings

    def _check_stop(self, deadline: float) -> None:
        if self.stop.is_set() or time.monotonic() >= deadline:
            raise FamilyFilterError("Local Family analysis stopped or timed out")
