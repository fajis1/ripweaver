"""Multi-part movie inspection, seam preview, waveform, and guarded joining."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from uuid import uuid4

from mkv_episode_matcher.media.family_render import _probe

JoinMode = Literal["mkvmerge_lossless", "ffmpeg_reencode"]
PreviewMode = Literal["part1_tail", "part2_head", "seam"]
_MKVMERGE_PCT = re.compile(r"Progress:\s*(\d{1,3})%")
_SEAM_HALF_MS = 5000


class MultiPartJoinError(RuntimeError):
    """Sanitized error raised during multi-part inspection or joining."""


@dataclass(frozen=True)
class JoinResult:
    destination: Path
    duration_ms: int
    size_bytes: int
    mode: JoinMode
    warnings: tuple[str, ...]


def _fmt_sec(ms: int) -> str:
    return f"{max(0, ms) / 1000.0:.3f}"


def _fmt_hms(ms: int) -> str:
    total = max(0, int(ms))
    hours, rem = divmod(total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _file_sig(path: Path) -> str:
    st = path.stat()
    return f"{path.name}:{st.st_size}:{st.st_mtime_ns}"


def _summarize_probe(path: Path, probed: dict[str, Any]) -> dict[str, Any]:
    streams = probed.get("streams", [])
    fmt = probed.get("format", {})
    dur_raw = fmt.get("duration")
    duration_ms = round(float(dur_raw) * 1000) if dur_raw else 0
    if duration_ms <= 0:
        raise MultiPartJoinError(f"Could not determine duration for {path.name}")

    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise MultiPartJoinError(f"No video stream found in {path.name}")
    audio = [
        {
            "index": int(s.get("index", 0)),
            "codec_name": str(s.get("codec_name") or "unknown"),
            "channels": int(s.get("channels") or 0),
            "sample_rate": int(s.get("sample_rate") or 0),
            "language": str((s.get("tags") or {}).get("language") or "und"),
        }
        for s in streams
        if s.get("codec_type") == "audio"
    ]
    sub_count = sum(1 for s in streams if s.get("codec_type") == "subtitle")
    return {
        "path": str(path),
        "name": path.name,
        "duration_ms": duration_ms,
        "size_bytes": int(path.stat().st_size),
        "video": {
            "codec_name": str(video.get("codec_name") or "unknown"),
            "width": int(video.get("width") or 0),
            "height": int(video.get("height") or 0),
            "r_frame_rate": str(video.get("r_frame_rate") or ""),
        },
        "audio": audio,
        "subtitle_count": sub_count,
    }


def _audio_compat_warnings(
    a1: list[dict[str, Any]], a2: list[dict[str, Any]]
) -> tuple[bool, list[str]]:
    warnings: list[str] = []
    if bool(a1) != bool(a2):
        return False, ["One part has audio streams and the other does not."]
    if not a1:
        return True, warnings
    if len(a1) != len(a2):
        warnings.append(
            f"Audio track count differs ({len(a1)} vs {len(a2)}). Check track order."
        )
    p1a, p2a = a1[0], a2[0]
    match = (p1a["codec_name"], p1a["channels"], p1a["sample_rate"]) == (
        p2a["codec_name"],
        p2a["channels"],
        p2a["sample_rate"],
    )
    if not match:
        warnings.append(
            "Primary audio format differs "
            f"({p1a['codec_name']} {p1a['channels']}ch {p1a['sample_rate']}Hz vs "
            f"{p2a['codec_name']} {p2a['channels']}ch {p2a['sample_rate']}Hz)."
        )
    return match, warnings


def probe_join_compatibility(
    part1: Path, part2: Path, *, ffprobe: Path
) -> dict[str, Any]:
    """Probe two MKV files and report lossless-append compatibility warnings."""
    if not part1.is_file():
        raise MultiPartJoinError("Part 1 file does not exist")
    if not part2.is_file():
        raise MultiPartJoinError("Part 2 file does not exist")
    if part1.resolve() == part2.resolve():
        raise MultiPartJoinError("Part 1 and Part 2 must be different files")
    info1 = _summarize_probe(part1, _probe(ffprobe, part1))
    info2 = _summarize_probe(part2, _probe(ffprobe, part2))
    warnings: list[str] = []
    v1, v2 = info1["video"], info2["video"]
    if v1["codec_name"] != v2["codec_name"]:
        warnings.append(
            f"Video codec differs ({v1['codec_name']} vs {v2['codec_name']}). Use FFmpeg re-encode."
        )
    if (v1["width"], v1["height"]) != (v2["width"], v2["height"]):
        warnings.append(
            f"Resolution differs ({v1['width']}x{v1['height']} vs {v2['width']}x{v2['height']}). Use FFmpeg re-encode."
        )
    if v1["r_frame_rate"] != v2["r_frame_rate"]:
        warnings.append(
            f"Frame rate differs ({v1['r_frame_rate']} vs {v2['r_frame_rate']})."
        )
    audio_ok, audio_warnings = _audio_compat_warnings(info1["audio"], info2["audio"])
    warnings.extend(audio_warnings)
    lossless_ok = (
        v1["codec_name"] == v2["codec_name"]
        and (v1["width"], v1["height"]) == (v2["width"], v2["height"])
        and audio_ok
    )
    return {
        "part1": info1,
        "part2": info2,
        "compatibility": {
            "lossless_compatible": lossless_ok,
            "warnings": warnings,
            "combined_duration_ms": info1["duration_ms"] + info2["duration_ms"],
        },
    }


def _run_ffmpeg_preview(
    ffmpeg: Path, args: list[str], partial: Path, cached: Path
) -> None:
    cmd = [str(ffmpeg), "-v", "error", "-nostdin", "-y", *args, str(partial)]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        partial.unlink(missing_ok=True)
        raise MultiPartJoinError("Could not render seam preview clip") from exc
    if proc.returncode != 0 or not partial.is_file():
        partial.unlink(missing_ok=True)
        raise MultiPartJoinError("FFmpeg failed to render the seam preview clip")
    partial.replace(cached)


def _single_preview_args(source: Path, start_ms: int, dur_ms: int) -> list[str]:
    return [
        "-ss",
        _fmt_sec(start_ms),
        "-t",
        _fmt_sec(dur_ms),
        "-i",
        str(source),
        "-sn",
        "-dn",
        "-map",
        "0:V:0",
        "-map",
        "0:a:0?",
        "-vf",
        "scale='min(960,iw)':-2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
    ]


def render_seam_preview(
    part1: Path,
    part2: Path,
    *,
    mode: PreviewMode,
    part1_end_ms: int | None,
    part2_start_ms: int,
    window_ms: int = 60_000,
    ffmpeg: Path,
    ffprobe: Path,
    cache_dir: Path,
) -> Path:
    """Render and cache a browser-playable preview of Part 1 tail, Part 2 head, or seam."""
    window = max(5_000, min(180_000, int(window_ms)))
    p1_dur = _summarize_probe(part1, _probe(ffprobe, part1))["duration_ms"]
    p2_dur = _summarize_probe(part2, _probe(ffprobe, part2))["duration_ms"]
    cut1 = p1_dur if part1_end_ms is None else max(1000, min(p1_dur, int(part1_end_ms)))
    cut2 = max(0, min(max(0, p2_dur - 1000), int(part2_start_ms)))

    key_material = (
        f"{mode}:{_file_sig(part1)}:{_file_sig(part2)}:{window}:{cut1}:{cut2}"
    )
    cache_key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:24]
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"join-{mode}-{cache_key}.mp4"
    if cached.is_file() and cached.stat().st_size > 0:
        return cached
    partial = cache_dir / f"join-{mode}-{cache_key}-{uuid4().hex[:6]}.partial.mp4"

    if mode == "part1_tail":
        s1 = max(0, p1_dur - window)
        _run_ffmpeg_preview(
            ffmpeg, _single_preview_args(part1, s1, p1_dur - s1), partial, cached
        )
        return cached
    if mode == "part2_head":
        d2 = min(p2_dur, window)
        _run_ffmpeg_preview(ffmpeg, _single_preview_args(part2, 0, d2), partial, cached)
        return cached

    s1 = max(0, cut1 - _SEAM_HALF_MS)
    d1 = cut1 - s1
    d2 = min(_SEAM_HALF_MS, p2_dur - cut2)
    graph = (
        "[0:V:0]scale=640:360:force_original_aspect_ratio=decrease,"
        "pad=640:360:(ow-iw)/2:(oh-ih)/2,fps=24,setsar=1[v0];"
        "[1:V:0]scale=640:360:force_original_aspect_ratio=decrease,"
        "pad=640:360:(ow-iw)/2:(oh-ih)/2,fps=24,setsar=1[v1];"
        "[0:a:0]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[a0];"
        "[1:a:0]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[a1];"
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[vout][aout]"
    )
    args = [
        "-ss",
        _fmt_sec(s1),
        "-t",
        _fmt_sec(d1),
        "-i",
        str(part1),
        "-ss",
        _fmt_sec(cut2),
        "-t",
        _fmt_sec(d2),
        "-i",
        str(part2),
        "-filter_complex",
        graph,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
    ]
    _run_ffmpeg_preview(ffmpeg, args, partial, cached)
    return cached


def render_seam_waveform(
    source: Path,
    *,
    start_ms: int,
    end_ms: int,
    bins: int = 240,
    ffmpeg: Path,
    cache_dir: Path,
) -> dict[str, Any]:
    """Compute normalized audio peaks for a bounded window around a disc seam."""
    if not source.is_file():
        raise MultiPartJoinError("Source MKV does not exist")
    if end_ms <= start_ms or end_ms - start_ms > 240_000:
        raise MultiPartJoinError("Waveform window must be between 1ms and 240 seconds")
    bins = max(40, min(600, int(bins)))
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_key = hashlib.sha256(
        f"{_file_sig(source)}:{start_ms}:{end_ms}:{bins}".encode()
    ).hexdigest()[:24]
    cached = cache_dir / f"join-wave-{cache_key}.json"
    if cached.is_file() and cached.stat().st_size > 0:
        try:
            return json.loads(cached.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-nostdin",
        "-ss",
        _fmt_sec(start_ms),
        "-t",
        _fmt_sec(end_ms - start_ms),
        "-i",
        str(source),
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "s16le",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=45,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MultiPartJoinError("Could not compute seam waveform") from exc
    if proc.returncode != 0:
        raise MultiPartJoinError("FFmpeg failed to extract seam audio")
    samples = array("h")
    usable = len(proc.stdout) - (len(proc.stdout) % 2)
    samples.frombytes(proc.stdout[:usable])
    peaks: list[float] = []
    if samples:
        step = max(1, len(samples) / bins)
        for i in range(bins):
            lo = int(i * step)
            hi = min(len(samples), max(lo + 1, int((i + 1) * step)))
            peak = (
                max(abs(samples[j]) for j in range(lo, hi)) if lo < len(samples) else 0
            )
            peaks.append(round(peak / 32768.0, 4))
    payload = {"start_ms": start_ms, "end_ms": end_ms, "peaks": peaks}
    temp = cache_dir / f"join-wave-{cache_key}-{uuid4().hex[:6]}.partial.json"
    temp.write_text(json.dumps(payload), encoding="utf-8")
    temp.replace(cached)
    return payload


def _run_mkvmerge_with_progress(
    command: list[str],
    *,
    stage: str,
    pct_start: float,
    pct_end: float,
    progress_callback: Callable[[str, float], None] | None,
) -> int:
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            match = _MKVMERGE_PCT.search(line)
            if match and progress_callback is not None:
                frac = min(100, max(0, int(match.group(1)))) / 100.0
                pct = round(pct_start + (pct_end - pct_start) * frac, 1)
                progress_callback(stage, pct)
        proc.wait(timeout=7200)
        return int(proc.returncode)


def _join_with_mkvmerge(
    *,
    mkvmerge: Path,
    part1: Path,
    part2: Path,
    partial: Path,
    p1_dur: int,
    part1_end_ms: int | None,
    part2_start_ms: int,
    progress_callback: Callable[[str, float], None] | None,
) -> None:
    trim_p1 = part1_end_ms is not None and part1_end_ms < p1_dur - 250
    trim_p2 = part2_start_ms > 250
    with TemporaryDirectory(prefix="rw-join-") as tmp:
        tmp_dir = Path(tmp)
        p1_use = part1
        p2_use = part2
        if trim_p1:
            assert part1_end_ms is not None
            p1_out = tmp_dir / "part1-trim.mkv"
            if progress_callback:
                progress_callback("Trimming end of Part 1 (lossless)…", 5.0)
            rc = _run_mkvmerge_with_progress(
                [
                    str(mkvmerge),
                    "--split",
                    f"parts:-{_fmt_hms(part1_end_ms)}",
                    "-o",
                    str(p1_out),
                    str(part1),
                ],
                stage="Trimming end of Part 1 (lossless)…",
                pct_start=5.0,
                pct_end=28.0,
                progress_callback=progress_callback,
            )
            if rc not in (0, 1) or not p1_out.is_file():
                raise MultiPartJoinError(f"mkvmerge trim failed on Part 1 (exit {rc})")
            p1_use = p1_out
        if trim_p2:
            p2_out = tmp_dir / "part2-trim.mkv"
            if progress_callback:
                progress_callback("Trimming start of Part 2 (lossless)…", 30.0)
            rc = _run_mkvmerge_with_progress(
                [
                    str(mkvmerge),
                    "--split",
                    f"parts:{_fmt_hms(part2_start_ms)}-",
                    "-o",
                    str(p2_out),
                    str(part2),
                ],
                stage="Trimming start of Part 2 (lossless)…",
                pct_start=30.0,
                pct_end=52.0,
                progress_callback=progress_callback,
            )
            if rc not in (0, 1) or not p2_out.is_file():
                raise MultiPartJoinError(f"mkvmerge trim failed on Part 2 (exit {rc})")
            p2_use = p2_out
        start_pct = 55.0 if (trim_p1 or trim_p2) else 5.0
        if progress_callback:
            progress_callback("Joining Part 1 + Part 2 with MKVToolNix…", start_pct)
        rc = _run_mkvmerge_with_progress(
            [str(mkvmerge), "-o", str(partial), str(p1_use), "+", str(p2_use)],
            stage="Joining Part 1 + Part 2 with MKVToolNix…",
            pct_start=start_pct,
            pct_end=95.0,
            progress_callback=progress_callback,
        )
        # mkvmerge returns 0 (ok) or 1 (warnings); 2 is fatal error.
        if rc not in (0, 1) or not partial.is_file():
            raise MultiPartJoinError(f"mkvmerge failed to join files (exit {rc})")


def _join_with_ffmpeg_reencode(
    *,
    ffmpeg: Path,
    part1: Path,
    part2: Path,
    partial: Path,
    p1_info: dict[str, Any],
    p1_dur: int,
    p2_dur: int,
    part1_end_ms: int | None,
    part2_start_ms: int,
    progress_callback: Callable[[str, float], None] | None,
) -> None:
    cut1 = p1_dur if part1_end_ms is None else part1_end_ms
    cut2 = part2_start_ms
    width = p1_info["video"]["width"] or 1920
    height = p1_info["video"]["height"] or 1080
    total_us = max(1, (cut1 + (p2_dur - cut2)) * 1000)
    graph = (
        f"[0:V:0]trim=start=0:end={_fmt_sec(cut1)},setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1[v0];"
        f"[1:V:0]trim=start={_fmt_sec(cut2)}:end={_fmt_sec(p2_dur)},setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1[v1];"
        f"[0:a:0]atrim=start=0:end={_fmt_sec(cut1)},asetpts=PTS-STARTPTS,"
        f"aformat=sample_rates=48000:channel_layouts=stereo[a0];"
        f"[1:a:0]atrim=start={_fmt_sec(cut2)}:end={_fmt_sec(p2_dur)},asetpts=PTS-STARTPTS,"
        f"aformat=sample_rates=48000:channel_layouts=stereo[a1];"
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[vout][aout]"
    )
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(part1),
        "-i",
        str(part2),
        "-filter_complex",
        graph,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "256k",
        "-progress",
        "pipe:1",
        "-nostats",
        str(partial),
    ]
    if progress_callback:
        progress_callback("Frame-exact FFmpeg join & encode…", 5.0)
    with subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                val = line.split("=", 1)[1].strip()
                if val.isdigit() and progress_callback is not None:
                    frac = min(1.0, int(val) / total_us)
                    progress_callback(
                        "Frame-exact FFmpeg join & encode…",
                        round(5.0 + frac * 90.0, 1),
                    )
        proc.wait(timeout=21_600)
        if proc.returncode != 0 or not partial.is_file():
            raise MultiPartJoinError(f"FFmpeg join failed (exit {proc.returncode})")


def execute_multipart_join(
    *,
    part1: Path,
    part2: Path,
    destination: Path,
    part1_end_ms: int | None = None,
    part2_start_ms: int = 0,
    mode: JoinMode = "mkvmerge_lossless",
    ffmpeg: Path,
    ffprobe: Path,
    mkvmerge: Path | None = None,
    confirm_join: bool = False,
    progress_callback: Callable[[str, float], None] | None = None,
) -> JoinResult:
    """Safely join two MKVs into a new verified destination without altering originals."""
    if confirm_join is not True:
        raise MultiPartJoinError("Confirm the multi-part join before executing")
    if destination.exists():
        raise MultiPartJoinError(
            "Destination file already exists; choose a new filename"
        )
    inspected = probe_join_compatibility(part1, part2, ffprobe=ffprobe)
    p1_info = inspected["part1"]
    p2_info = inspected["part2"]
    p1_dur = int(p1_info["duration_ms"])
    p2_dur = int(p2_info["duration_ms"])
    if part1_end_ms is not None and not (1000 <= part1_end_ms <= p1_dur):
        raise MultiPartJoinError("Part 1 end cut is outside its duration")
    if not (0 <= part2_start_ms <= max(0, p2_dur - 1000)):
        raise MultiPartJoinError("Part 2 start cut is outside its duration")
    if mode == "mkvmerge_lossless" and (mkvmerge is None or not mkvmerge.is_file()):
        raise MultiPartJoinError(
            "MKVToolNix (mkvmerge) is not configured. Install it in Settings or choose FFmpeg re-encode."
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(
        f".{destination.stem}-{uuid4().hex[:8]}.partial.mkv"
    )
    try:
        if mode == "mkvmerge_lossless":
            assert mkvmerge is not None
            _join_with_mkvmerge(
                mkvmerge=mkvmerge,
                part1=part1,
                part2=part2,
                partial=partial,
                p1_dur=p1_dur,
                part1_end_ms=part1_end_ms,
                part2_start_ms=part2_start_ms,
                progress_callback=progress_callback,
            )
        else:
            _join_with_ffmpeg_reencode(
                ffmpeg=ffmpeg,
                part1=part1,
                part2=part2,
                partial=partial,
                p1_info=p1_info,
                p1_dur=p1_dur,
                p2_dur=p2_dur,
                part1_end_ms=part1_end_ms,
                part2_start_ms=part2_start_ms,
                progress_callback=progress_callback,
            )
        if progress_callback:
            progress_callback("Verifying joined MKV…", 96.0)
        verified = _summarize_probe(partial, _probe(ffprobe, partial))
        partial.replace(destination)
        if progress_callback:
            progress_callback("Completed", 100.0)
        return JoinResult(
            destination=destination,
            duration_ms=int(verified["duration_ms"]),
            size_bytes=int(destination.stat().st_size),
            mode=mode,
            warnings=tuple(inspected["compatibility"]["warnings"]),
        )
    except Exception:
        partial.unlink(missing_ok=True)
        raise
