"""Explicit, local full-track transcription with a private word timeline."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from mkv_episode_matcher.media.family_filter import FamilyFilterError, write_record
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    TimedWord,
)
from mkv_episode_matcher.media.family_render import _probe
from mkv_episode_matcher.media.family_setup import tool_environment
from mkv_episode_matcher.media.family_words import WordTimeline
from mkv_episode_matcher.media.probe import ProbedMedia


def _selected_track(media: ProbedMedia, preferred: int | None) -> int:
    usable = [
        stream
        for stream in media.audio_streams
        if not stream.is_commentary
        and not re.search(r"descript|visually impaired", stream.title or "", re.I)
        and (stream.language or "und").casefold() in {"eng", "en", "english", "und"}
    ]
    if preferred is not None:
        matching = [stream for stream in usable if stream.index == preferred]
    else:
        matching = [stream for stream in usable if stream.is_default] or usable
    if len(matching) != 1:
        raise FamilyFilterError("Select one unambiguous English dialogue stream")
    return matching[0].index


def _verify_track(ffprobe: Path, source: Path, media: ProbedMedia, track: int) -> int:
    try:
        payload = _probe(ffprobe, source)
        container = payload["format"]
        duration = round(float(container["duration"]) * 1000)
        stream = next(row for row in payload["streams"] if row["index"] == track)
        start = (float(container["start_time"]), float(stream["start_time"]))
    except (ArithmeticError, KeyError, StopIteration, TypeError, ValueError) as exc:
        raise FamilyFilterError(
            "The source is missing required dialogue timing data"
        ) from exc
    if (
        not 0 < duration <= 43_200_000
        or duration != round(media.duration_seconds * 1000)
        or stream.get("codec_type") != "audio"
        or stream.get("disposition", {}).get("visual_impaired")
        or any(item != 0 for item in start)
    ):
        raise FamilyFilterError(
            "Source audio or timeline differs from the reviewed zero-start probe"
        )
    return duration


def _timeline_words(words: list[TimedWord]) -> list[dict]:
    result = []
    for word in words:
        start, end = word.start_ms / 1000, word.end_ms / 1000
        item = {"text": word.text, "start": start, "end": end}
        if word.aligned:
            item["nyraTiming"] = {"start": start, "end": end}
        result.append(item)
    return result


def _checkpoint_dir(report_out: Path, identity: dict[str, object]) -> Path:
    root = report_out.with_suffix(".chunks")
    if root.is_symlink():
        raise FamilyFilterError("The Family timing checkpoint directory is invalid")
    root.mkdir(exist_ok=True)
    binding = root / "binding.json"
    encoded = json.dumps(identity, sort_keys=True).encode()
    if binding.exists():
        if (
            binding.is_symlink()
            or binding.stat().st_size != len(encoded)
            or binding.read_bytes() != encoded
        ):
            raise FamilyFilterError(
                "Saved timing chunks belong to a different source or setup"
            )
    else:
        if any(root.iterdir()):
            raise FamilyFilterError(
                "The Family timing checkpoint directory is missing its binding"
            )
        with binding.open("xb") as output:
            output.write(encoded)
    return root


def collect_full_family_transcript(
    *,
    source: Path,
    media_id: str,
    media: ProbedMedia,
    report_out: Path,
    metrics_out: Path,
    ffmpeg: Path,
    ffprobe: Path,
    timing_python: Path,
    snapshot: Path | None,
    preferred_stream: int | None,
    progress: Callable[[int, int], None],
) -> dict[str, object]:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", media_id) is None:
        raise FamilyFilterError("A path-free media ID is required")
    source = source.resolve(strict=True)
    if source.suffix.casefold() != ".mkv" or not source.is_file():
        raise FamilyFilterError("Choose exactly one existing source MKV")
    stat = source.stat()
    if media.size_bytes != stat.st_size or stat.st_size <= 0:
        raise FamilyFilterError("The MKV size differs from the reviewed probe")
    track = _selected_track(media, preferred_stream)
    duration = _verify_track(ffprobe, source, media, track)
    worker = LocalMovieAnalysis(
        ffmpeg=ffmpeg,
        timing_python=timing_python,
        snapshot=snapshot,
        environment=tool_environment(),
        stop=threading.Event(),
    )
    checkpoint = _checkpoint_dir(
        report_out,
        {
            "schema_version": 1,
            "source_identity": hashlib.sha256(str(source).encode()).hexdigest(),
            "source_size": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
            "duration_ms": duration,
            "audio_stream_index": track,
            "timing_runtime": hashlib.sha256(
                json.dumps(worker.command).encode()
            ).hexdigest(),
        },
    )
    with TemporaryDirectory(prefix="family-timing-", dir=report_out.parent) as tmp:
        words = worker.transcribe(
            source,
            Path(tmp),
            duration=duration,
            audio_index=track,
            progress=progress,
            checkpoint_root=checkpoint,
        )
    if not words:
        raise FamilyFilterError("No words were recognized on the selected track")
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    current = source.stat()
    if (stat.st_size, stat.st_mtime_ns) != (current.st_size, current.st_mtime_ns):
        raise FamilyFilterError("The source changed during transcription")
    timeline = WordTimeline.model_validate({
        "mode": "family-filter-words",
        "schema_version": 1,
        "source_sha256": digest.hexdigest(),
        "duration_ms": duration,
        "audio_stream_index": track,
        "words": _timeline_words(words),
    })
    report_sha = write_record(report_out, timeline, compact=True)
    metrics = {
        "mode": "family-full-transcript-metrics",
        "media_id": media_id,
        "duration_ms": duration,
        "audio_stream_index": track,
        "word_count": len(words),
        "nyra_aligned_words": sum(word.aligned for word in words),
        "private_report_sha256": report_sha,
    }
    with metrics_out.open("x", encoding="utf-8") as output:
        json.dump(metrics, output, indent=2)
    return metrics
