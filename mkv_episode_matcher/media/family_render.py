"""Explicit one-file Family MKV execution, independent of rip automation."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal

from mkv_episode_matcher.media.family_filter import (
    Edit,
    FamilyFilterError,
    FamilyRevision,
    Span,
    build_edits,
)

CutProfile = Literal["lossless", "compatible"]
LOSSLESS_FORMATS = {"yuv420p", "yuv422p", "yuv444p", "yuv420p10le", "yuv422p10le"}


def _run(command: list[str], timeout: int, operation: str) -> bytes:
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FamilyFilterError(f"{operation} failed ({type(exc).__name__})") from exc
    if result.returncode:
        raise FamilyFilterError(f"{operation} failed (exit {result.returncode})")
    return result.stdout


def _probe(executable: Path, path: Path) -> dict:
    raw = _run(
        [
            str(executable),
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            "-of",
            "json",
            "-i",
            str(path),
        ],
        60,
        "FFprobe",
    )
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except ValueError as exc:
        raise FamilyFilterError("FFprobe returned invalid metadata") from exc


def _tracks(payload: dict, audio_index: int | None) -> tuple[dict, dict]:
    streams = payload["streams"]
    video = [
        row
        for row in streams
        if row["codec_type"] == "video"
        and not row.get("disposition", {}).get("attached_pic")
    ]
    audio = [
        row
        for row in streams
        if row["codec_type"] == "audio"
        and (audio_index is None or row["index"] == audio_index)
    ]
    if len(video) != 1 or len(audio) != 1:
        raise FamilyFilterError(
            "Expected one primary video and the selected audio stream"
        )
    return video[0], audio[0]


def _seconds(ms: int) -> str:
    return f"{ms // 1000}.{ms % 1000:03d}"


def _kept_ranges(skips: list[Edit], duration_ms: int) -> list[Span]:
    ranges = []
    start = 0
    for skip in skips:
        if start < skip.start_ms:
            ranges.append(Span(start_ms=start, end_ms=skip.start_ms))
        start = skip.end_ms
    if start < duration_ms:
        ranges.append(Span(start_ms=start, end_ms=duration_ms))
    return ranges


def _mute_expression(mutes: list[Edit], sample_rate: int) -> str:
    if not mutes:
        return "0"
    mid = len(mutes) // 2
    span = mutes[mid]
    start = span.start_ms * sample_rate // 1000
    end = (span.end_ms * sample_rate + 999) // 1000
    before = _mute_expression(mutes[:mid], sample_rate)
    after = _mute_expression(mutes[mid + 1 :], sample_rate)
    return f"if(lt(n,{start}),{before},if(lt(n,{end}),1,{after}))"


def _filter_graph(
    edits: tuple[Edit, ...],
    duration_ms: int,
    video_index: int,
    audio_index: int,
    sample_rate: int,
) -> str:
    graph = []
    skips = [edit for edit in edits if edit.action == "skip"]
    mutes = [edit for edit in edits if edit.action == "mute"]
    audio = f"[0:{audio_index}]"
    if mutes:
        mute = _mute_expression(mutes, sample_rate)
        graph.append(f"{audio}aeval=exprs='if({mute},0,val(ch))':c=same[muted]")
        audio = "[muted]"
    if not skips:
        return ";".join(graph)
    select = "+".join(
        f"gte(t,{_seconds(edit.start_ms)})*lt(t,{_seconds(edit.end_ms)})"
        for edit in skips
    )
    shift = "+".join(
        f"gte(PTS*TB,{_seconds(edit.end_ms)})*{_seconds(edit.end_ms - edit.start_ms)}"
        for edit in skips
    )
    graph.append(
        f"[0:{video_index}]select='not({select})',setpts='PTS-({shift})/TB'[video]"
    )
    keep = _kept_ranges(skips, duration_ms)
    if len(keep) > 1:
        graph.append(
            f"{audio}asplit={len(keep)}" + "".join(f"[a{i}]" for i in range(len(keep)))
        )
    for index, span in enumerate(keep):
        source = audio if len(keep) == 1 else f"[a{index}]"
        destination = "[edited]" if len(keep) == 1 else f"[aout{index}]"
        start = (span.start_ms * sample_rate + 999) // 1000
        end = span.end_ms * sample_rate // 1000
        graph.append(
            f"{source}atrim=start_sample={start}:end_sample={end},"
            f"asettb=1/{sample_rate},asetpts=N{destination}"
        )
    if len(keep) > 1:
        joins = "".join(f"[aout{i}]" for i in range(len(keep)))
        graph.append(f"{joins}concat=n={len(keep)}:v=0:a=1[edited]")
    return ";".join(graph)


@dataclass(frozen=True)
class RenderSource:
    video: dict
    audio: dict
    size: int
    mtime_ns: int


def _inspect_source(
    source: Path, ffprobe: Path, revision: FamilyRevision, filtered: bool
) -> RenderSource:
    size = source.stat()
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != revision.evidence.source_sha256:
        raise FamilyFilterError("The source SHA-256 does not match this edition")
    try:
        payload = _probe(ffprobe, source)
        video, audio = _tracks(payload, revision.evidence.audio_stream_index)
        container = payload["format"]
        duration_ms = round(float(container["duration"]) * 1000)
        starts = (
            [float(row["start_time"]) for row in (container, video, audio)]
            if filtered
            else []
        )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise FamilyFilterError(
            "The source is missing required timing metadata"
        ) from exc
    if duration_ms != revision.evidence.duration_ms:
        raise FamilyFilterError("The source duration does not match the analysis")
    if any(start != 0 for start in starts):
        raise FamilyFilterError(
            "Filtered output currently requires a zero-start source timeline"
        )
    return RenderSource(video, audio, size.st_size, size.st_mtime_ns)


def _cut_options(video: dict, profile: CutProfile) -> list[str]:
    pixel_format = video.get("pix_fmt")
    if (
        pixel_format not in LOSSLESS_FORMATS
        or video.get("field_order") != "progressive"
        or video.get("color_transfer") in {"smpte2084", "arib-std-b67"}
        or video.get("color_primaries") == "bt2020"
        or video.get("side_data_list")
    ):
        raise FamilyFilterError(
            "Scene cuts currently require supported progressive SDR video"
        )
    if profile == "compatible" and pixel_format != "yuv420p":
        raise FamilyFilterError(
            "Compatible scene cuts currently require 8-bit 4:2:0 video"
        )
    encoder = ["-c:v", "ffv1", "-level", "3"]
    if profile == "compatible":
        encoder = ["-c:v", "libx264", "-crf", "18", "-preset", "medium"]
    return [*encoder, "-pix_fmt", pixel_format, "-fps_mode", "passthrough"]


def _verify_output(
    ffprobe: Path,
    output: Path,
    source: RenderSource,
    size_ms: int,
    video_codec: str,
    audio_codec: str,
) -> None:
    try:
        payload = _probe(ffprobe, output)
        video, audio = _tracks(payload, None)
        output_ms = round(float(payload["format"]["duration"]) * 1000)
        fps = Fraction(source.video["avg_frame_rate"])
        tolerance_ms = max(100, 2_000 / fps)
        video_keys = (
            "width",
            "height",
            "pix_fmt",
            "sample_aspect_ratio",
            "color_space",
            "color_range",
            "color_primaries",
            "color_transfer",
        )
        audio_keys = ("channels", "sample_rate", "channel_layout")
        same_video = all(video.get(key) == source.video.get(key) for key in video_keys)
        same_audio = all(
            audio.get(key) == source.audio.get(key)
            for key in audio_keys
            if source.audio.get(key) is not None
        )
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise FamilyFilterError(
            "The output is missing required verification metadata"
        ) from exc
    if (
        len(payload["streams"]) != 2
        or payload.get("chapters")
        or video["codec_name"] != video_codec
        or audio["codec_name"] != audio_codec
        or abs(output_ms - size_ms) > tolerance_ms
        or not same_video
        or not same_audio
    ):
        raise FamilyFilterError("The Family MKV failed duration or stream verification")


def _output_stream_options(
    source: RenderSource, *, cuts: bool, filtered: bool, profile: CutProfile
) -> tuple[list[str], str, str]:
    video = ["-map", f"0:{source.video['index']}", "-c:v", "copy"]
    audio = ["-map", f"0:{source.audio['index']}", "-c:a", "copy"]
    video_codec = source.video["codec_name"]
    audio_codec = source.audio["codec_name"]
    if cuts:
        video = ["-map", "[video]", *_cut_options(source.video, profile)]
        video_codec = "ffv1" if profile == "lossless" else "h264"
    if filtered:
        audio = [
            "-map",
            "[edited]" if cuts else "[muted]",
            "-c:a",
            "flac",
            "-sample_fmt",
            "s32",
        ]
        audio_codec = "flac"
    return [*video, *audio], video_codec, audio_codec


def render_family_mkv(  # noqa: C901
    source: Path,
    destination: Path,
    revision: FamilyRevision,
    *,
    ffmpeg: Path,
    ffprobe: Path,
    profile: CutProfile,
    confirm_render: bool,
    allow_incomplete: bool = False,
    timeout: int = 21_600,
) -> None:
    """Produce a new staged MKV. Preserve the original and any failed partial."""
    if not confirm_render:
        raise FamilyFilterError("Explicit Family render confirmation is required")
    if not 1 <= timeout <= 86_400 or profile not in ("lossless", "compatible"):
        raise FamilyFilterError("Invalid render profile or timeout")
    edits = build_edits(revision, allow_incomplete=allow_incomplete)
    skipped_ms = sum(
        edit.end_ms - edit.start_ms for edit in edits if edit.action == "skip"
    )
    ffmpeg, ffprobe = ffmpeg.resolve(strict=True), ffprobe.resolve(strict=True)
    if not ffmpeg.is_file() or not ffprobe.is_file():
        raise FamilyFilterError("FFmpeg and FFprobe must be existing executables")
    source = source.resolve(strict=True)
    if source.suffix.lower() != ".mkv" or not source.is_file():
        raise FamilyFilterError("Select one existing source MKV")
    parent = destination.parent.resolve(strict=True)
    destination = parent / destination.name
    work = destination.with_suffix(".family-work")
    partial = work / "output.partial.mkv"
    graph_path = work / "filters.txt"
    if destination.suffix.lower() != ".mkv" or parent == source.parent:
        raise FamilyFilterError("Select a new MKV path in a separate staging directory")
    if any(path.exists() or path.is_symlink() for path in (destination, work)):
        raise FamilyFilterError("A Family output or partial already exists")
    info = _inspect_source(source, ffprobe, revision, bool(edits))
    if shutil.disk_usage(parent).free < info.size + 256 * 1024 * 1024:
        raise FamilyFilterError("Insufficient staging space for the Family render")
    options, video_codec, audio_codec = _output_stream_options(
        info, cuts=bool(skipped_ms), filtered=bool(edits), profile=profile
    )
    work.mkdir()
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-xerror",
        "-nostdin",
        "-n",
        "-noautorotate",
        "-threads",
        "4",
        "-filter_complex_threads",
        "2",
        "-i",
        str(source),
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ]
    if edits:
        try:
            sample_rate = int(info.audio["sample_rate"])
        except (KeyError, TypeError, ValueError) as exc:
            raise FamilyFilterError(
                "The selected track has no usable sample rate"
            ) from exc
        if sample_rate <= 0:
            raise FamilyFilterError("The selected track has no usable sample rate")
        graph = _filter_graph(
            edits,
            revision.evidence.duration_ms,
            info.video["index"],
            info.audio["index"],
            sample_rate,
        )
        with graph_path.open("x", encoding="ascii") as stream:
            stream.write(graph)
        cmd.extend(["-/filter_complex", str(graph_path)])
    _run([*cmd, *options, "-threads", "4", str(partial)], timeout, "Family render")
    _verify_output(
        ffprobe,
        partial,
        info,
        revision.evidence.duration_ms - skipped_ms,
        video_codec,
        audio_codec,
    )
    _run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-xerror",
            "-nostdin",
            "-threads",
            "4",
            "-i",
            str(partial),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-f",
            "null",
            "-",
        ],
        timeout,
        "Family output decode",
    )
    current = source.stat()
    if (current.st_size, current.st_mtime_ns) != (info.size, info.mtime_ns):
        raise FamilyFilterError("The original changed during rendering")
    destination.hardlink_to(partial)
    partial.unlink()
    if edits:
        graph_path.unlink()
    work.rmdir()
