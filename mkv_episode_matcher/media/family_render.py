"""Explicit one-file Family MKV execution, independent of rip automation."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Literal

from mkv_episode_matcher.media.family_audio_stem import (
    PreparedStemSlices,
    StemAudioOptions,
    prepare_stem_muted_slices,
)
from mkv_episode_matcher.media.family_filter import (
    Edit,
    FamilyFilterError,
    FamilyRevision,
    SkipTransition,
    Span,
    build_edits,
)
from mkv_episode_matcher.media.handbrake import (
    _RESOLUTION_POLICIES,
    HandBrakeError,
    HandBrakeJob,
    HandBrakeProfile,
    _bitrate_for_profile,
    _bitrate_for_source_height,
    _configured_audio_layouts,
    _quality_for_profile,
    _quality_for_source_height,
    execute_handbrake_job,
    validate_handbrake_profile,
)

CutProfile = Literal["lossless", "compatible"]
RenderPipelineMode = Literal[
    "single_pass_ffmpeg", "two_pass_handbrake", "compatible", "lossless"
]
LOSSLESS_FORMATS = {"yuv420p", "yuv422p", "yuv444p", "yuv420p10le", "yuv422p10le"}
INTERLACED_ORDERS = {None, "unknown", "tt", "bb", "tb", "bt"}


def _emit_progress(
    callback: Callable[..., None] | None,
    stage: str,
    pct: float | None = None,
    metrics: dict[str, float | None] | None = None,
) -> None:
    if callback is None:
        return
    clamped = round(min(100.0, max(0.0, float(pct))), 1) if pct is not None else None
    try:
        params = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        params = []
    positional = [
        p
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_metrics_kw = any(
        p.name == "metrics" and p.kind == inspect.Parameter.KEYWORD_ONLY for p in params
    )
    if metrics is not None and (len(positional) >= 3 or has_var_pos):
        callback(stage, clamped, metrics)
    elif metrics is not None and (has_metrics_kw or has_var_kw):
        callback(stage, clamped, metrics=metrics)
    elif len(positional) >= 2 or has_var_pos:
        callback(stage, clamped)
    else:
        callback(stage)


def _ffmpeg_thread_flags(render_threads: int) -> tuple[list[str], list[str]]:
    if (
        isinstance(render_threads, bool)
        or not isinstance(render_threads, int)
        or not 0 <= render_threads <= 64
    ):
        raise FamilyFilterError("Render threads must be between 0 (auto) and 64")
    filter_threads = 0 if render_threads == 0 else max(1, render_threads // 2)
    return (
        [
            "-threads",
            str(render_threads),
            "-filter_complex_threads",
            str(filter_threads),
        ],
        ["-threads", str(render_threads)],
    )


def _parse_ffmpeg_progress_us(line: str) -> int | None:
    eq = line.find("=")
    if eq < 0:
        return None
    key = line[:eq].strip()
    if key not in ("out_time_us", "out_time_ms"):
        return None
    value = line[eq + 1 :].strip()
    if not value or value == "N/A":
        return None
    try:
        us = int(value)
    except ValueError:
        return None
    return us if us >= 0 else None


def _parse_positive_float(raw: str) -> float | None:
    cleaned = raw[:-1] if raw.endswith("x") else raw
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if value > 0 else None


def _parse_ffmpeg_telemetry(line: str, state: dict[str, float | None]) -> int | None:
    us = _parse_ffmpeg_progress_us(line)
    if us is not None:
        return us
    eq = line.find("=")
    if eq < 0:
        return None
    key = line[:eq].strip()
    if key not in ("fps", "speed"):
        return None
    value = _parse_positive_float(line[eq + 1 :].strip())
    if value is not None:
        state[key] = round(value, 1 if key == "fps" else 2)
    return None


def _start_stderr_drain(
    pipe, *, keep: bool = False
) -> tuple[threading.Thread, list[str]]:
    tail: list[str] = []

    def _drain() -> None:
        if pipe is None:
            return
        total = 0
        for chunk in pipe:
            if not keep:
                continue
            tail.append(chunk)
            total += len(chunk)
            while total > 4096 and tail:
                total -= len(tail.pop(0))

    thread = threading.Thread(target=_drain, daemon=True)
    thread.start()
    return thread, tail


def _read_ffmpeg_progress_lines(
    proc: subprocess.Popen[str],
    deadline: float,
    operation: str,
    *,
    denom: int,
    progress_callback: Callable[..., None],
    stage: str,
    pct_start: float,
    pct_end: float,
) -> None:
    last_emit_time = 0.0
    last_pct = pct_start
    telemetry: dict[str, float | None] = {
        "fps": None,
        "speed": None,
        "eta_seconds": None,
    }
    assert proc.stdout is not None
    for line in proc.stdout:
        if time.monotonic() > deadline:
            proc.kill()
            proc.wait(timeout=10)
            raise FamilyFilterError(f"{operation} failed (TimeoutExpired)")
        us = _parse_ffmpeg_telemetry(line, telemetry)
        if us is None:
            continue
        out_ms = us / 1000.0
        ratio = min(1.0, max(0.0, out_ms / denom))
        pct = pct_start + ratio * (pct_end - pct_start)
        now = time.monotonic()
        if (now - last_emit_time) >= 0.25 or (pct - last_pct) >= 0.2:
            speed = telemetry["speed"]
            if speed is not None and speed > 0:
                telemetry["eta_seconds"] = round(
                    max(0.0, (denom - out_ms) / 1000.0 / speed), 0
                )
            else:
                telemetry["eta_seconds"] = None
            _emit_progress(progress_callback, stage, pct, metrics=dict(telemetry))
            last_emit_time = now
            last_pct = pct


def _run_ffmpeg_progress(
    command: list[str],
    timeout: int,
    operation: str,
    *,
    expected_duration_ms: int,
    progress_callback: Callable[..., None] | None = None,
    stage: str = "",
    pct_start: float = 0.0,
    pct_end: float = 100.0,
) -> None:
    if progress_callback is None:
        _run(command, timeout, operation)
        return
    _emit_progress(progress_callback, stage, pct_start)
    progressed = [command[0], "-progress", "pipe:1", "-nostats", *command[1:]]
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(
            progressed,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise FamilyFilterError(f"{operation} failed ({type(exc).__name__})") from exc

    stderr_thread, _ = _start_stderr_drain(proc.stderr)
    try:
        _read_ffmpeg_progress_lines(
            proc,
            deadline,
            operation,
            denom=max(1, expected_duration_ms),
            progress_callback=progress_callback,
            stage=stage,
            pct_start=pct_start,
            pct_end=pct_end,
        )
        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.wait(timeout=10)
        raise FamilyFilterError(f"{operation} failed (TimeoutExpired)") from exc
    finally:
        stderr_thread.join(timeout=2)
    if proc.returncode:
        raise FamilyFilterError(f"{operation} failed (exit {proc.returncode})")
    _emit_progress(progress_callback, stage, pct_end)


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


@dataclass(frozen=True)
class ResolvedJunction:
    mode: SkipTransition
    duration_ms: int


def _kept_ranges(skips: Sequence[Edit], duration_ms: int) -> list[Span]:
    ranges = []
    start = 0
    for skip in skips:
        if start < skip.start_ms:
            ranges.append(Span(start_ms=start, end_ms=skip.start_ms))
        start = skip.end_ms
    if start < duration_ms:
        ranges.append(Span(start_ms=start, end_ms=duration_ms))
    return ranges


def resolve_skip_junctions(
    kept: Sequence[Span],
    skips: Sequence[Edit],
    *,
    default_transition: SkipTransition = "cut",
    default_transition_ms: int = 500,
) -> tuple[ResolvedJunction, ...]:
    """Resolve and clamp each kept-segment junction to safe video/audio overlap limits."""
    junctions: list[ResolvedJunction] = []
    for idx in range(len(kept) - 1):
        gap_start = kept[idx].end_ms
        gap_end = kept[idx + 1].start_ms
        matched = next(
            (s for s in skips if s.start_ms <= gap_start and s.end_ms >= gap_end),
            None,
        )
        req_mode: SkipTransition = (
            matched.transition
            if matched is not None and matched.transition is not None
            else default_transition
        )
        req_ms = (
            matched.transition_ms
            if matched is not None and matched.transition_ms is not None
            else default_transition_ms
        )
        if req_mode == "cut":
            junctions.append(ResolvedJunction("cut", 0))
            continue
        len_prev = kept[idx].end_ms - kept[idx].start_ms
        len_next = kept[idx + 1].end_ms - kept[idx + 1].start_ms
        budget_ms = min(int(len_prev * 0.4), int(len_next * 0.4))
        if req_mode == "dissolve":
            eff_ms = min(req_ms, budget_ms)
            junctions.append(
                ResolvedJunction("cut", 0)
                if eff_ms < 80
                else ResolvedJunction("dissolve", eff_ms)
            )
        else:
            half_ms = min(req_ms // 2, budget_ms)
            junctions.append(
                ResolvedJunction("cut", 0)
                if half_ms < 40
                else ResolvedJunction("dip_to_black", half_ms * 2)
            )
    return tuple(junctions)


def compute_expected_render_duration_ms(
    edits: Sequence[Edit],
    duration_ms: int,
    *,
    default_transition: SkipTransition = "cut",
    default_transition_ms: int = 500,
) -> int:
    """Return expected final duration after skips and any dissolve overlaps."""
    skips = sorted(
        (edit for edit in edits if edit.action == "skip"),
        key=lambda e: (e.start_ms, e.end_ms),
    )
    if not skips:
        return duration_ms
    kept = _kept_ranges(skips, duration_ms)
    junctions = resolve_skip_junctions(
        kept,
        skips,
        default_transition=default_transition,
        default_transition_ms=default_transition_ms,
    )
    skipped_ms = sum(edit.end_ms - edit.start_ms for edit in skips)
    overlap_ms = sum(j.duration_ms for j in junctions if j.mode == "dissolve")
    return max(0, duration_ms - skipped_ms - overlap_ms)


def _join_transition_segments(
    *,
    video_out: str,
    audio_out: str,
    kept: Sequence[Span],
    junctions: Sequence[ResolvedJunction],
) -> list[str]:
    count = len(kept)
    if count == 1:
        return []
    # Group contiguous non-dissolve segments into single multi-input concats so
    # FFmpeg does not chain redundant concat=n=2 nodes before xfade transitions.
    runs: list[list[int]] = [[0]]
    dissolve_junctions: list[ResolvedJunction] = []
    for j_idx, junction in enumerate(junctions):
        if junction.mode == "dissolve":
            dissolve_junctions.append(junction)
            runs.append([j_idx + 1])
        else:
            runs[-1].append(j_idx + 1)

    graph: list[str] = []
    run_labels: list[tuple[str, str, int]] = []
    only_one_run = len(runs) == 1
    for r_idx, indices in enumerate(runs):
        run_ms = sum(kept[i].end_ms - kept[i].start_ms for i in indices)
        if len(indices) == 1:
            i = indices[0]
            run_labels.append((f"[vo{i}]", f"[ao{i}]", run_ms))
            continue
        v_in = "".join(f"[vo{i}]" for i in indices)
        a_in = "".join(f"[ao{i}]" for i in indices)
        v_dst = video_out if only_one_run else f"[vr{r_idx}]"
        a_dst = audio_out if only_one_run else f"[ar{r_idx}]"
        v_tb = "" if only_one_run else ",settb=1/90000"
        graph.append(f"{v_in}concat=n={len(indices)}:v=1:a=0{v_tb}{v_dst}")
        graph.append(f"{a_in}concat=n={len(indices)}:v=0:a=1{a_dst}")
        run_labels.append((v_dst, a_dst, run_ms))

    if only_one_run:
        return graph

    cur_v, cur_a, running_ms = run_labels[0]
    for d_idx, junction in enumerate(dissolve_junctions):
        next_v, next_a, seg_len = run_labels[d_idx + 1]
        is_last = d_idx == len(dissolve_junctions) - 1
        out_v = video_out if is_last else f"[vx{d_idx}]"
        out_a = audio_out if is_last else f"[ax{d_idx}]"
        d_s = junction.duration_ms / 1000.0
        offset_s = max(0.0, (running_ms - junction.duration_ms) / 1000.0)
        graph.append(
            f"{cur_v}{next_v}xfade=transition=fade:duration={d_s:.3f}"
            f":offset={offset_s:.3f},settb=1/90000{out_v}"
        )
        graph.append(f"{cur_a}{next_a}acrossfade=d={d_s:.3f}:c1=qsin:c2=qsin{out_a}")
        running_ms = running_ms + seg_len - junction.duration_ms
        cur_v = out_v
        cur_a = out_a
    return graph


def build_transition_skip_graph(
    *,
    video_in: str,
    audio_in: str,
    video_out: str,
    audio_out: str,
    kept: Sequence[Span],
    junctions: Sequence[ResolvedJunction],
    sample_rate: int | None,
) -> list[str]:
    """Build FFmpeg trim + dip/dissolve transition filtergraph segments."""
    count = len(kept)
    if count == 0:
        return []
    graph: list[str] = []
    if count > 1:
        v_labels = "".join(f"[vs{i}]" for i in range(count))
        a_labels = "".join(f"[as{i}]" for i in range(count))
        graph.append(f"{video_in}split={count}{v_labels}")
        graph.append(f"{audio_in}asplit={count}{a_labels}")
    for index, span in enumerate(kept):
        vin = f"[vs{index}]" if count > 1 else video_in
        ain = f"[as{index}]" if count > 1 else audio_in
        vout = video_out if count == 1 else f"[vo{index}]"
        aout = audio_out if count == 1 else f"[ao{index}]"
        seg_ms = span.end_ms - span.start_ms
        left_j = junctions[index - 1] if index > 0 else None
        right_j = junctions[index] if index < count - 1 else None
        v_filters = [
            f"trim=start={_seconds(span.start_ms)}:end={_seconds(span.end_ms)}",
            "setpts=PTS-STARTPTS",
            "settb=1/90000",
        ]
        if sample_rate is not None:
            start_s = (span.start_ms * sample_rate + 999) // 1000
            end_s = span.end_ms * sample_rate // 1000
            a_filters = [
                f"atrim=start_sample={start_s}:end_sample={end_s}",
                f"asettb=1/{sample_rate}",
                "asetpts=N",
            ]
        else:
            a_filters = [
                f"atrim=start={_seconds(span.start_ms)}:end={_seconds(span.end_ms)}",
                "asetpts=PTS-STARTPTS",
            ]
        if left_j is not None and left_j.mode == "dip_to_black":
            half_s = (left_j.duration_ms / 2) / 1000.0
            v_filters.append(f"fade=t=in:st=0:d={half_s:.3f}")
            a_filters.append(f"afade=t=in:st=0:d={half_s:.3f}:curve=qsin")
        if right_j is not None and right_j.mode == "dip_to_black":
            half_s = (right_j.duration_ms / 2) / 1000.0
            st_out = max(0.0, seg_ms / 1000.0 - half_s)
            v_filters.append(f"fade=t=out:st={st_out:.3f}:d={half_s:.3f}")
            a_filters.append(f"afade=t=out:st={st_out:.3f}:d={half_s:.3f}:curve=qsin")
        graph.append(f"{vin}{','.join(v_filters)}{vout}")
        graph.append(f"{ain}{','.join(a_filters)}{aout}")
    graph.extend(
        _join_transition_segments(
            video_out=video_out,
            audio_out=audio_out,
            kept=kept,
            junctions=junctions,
        )
    )
    return graph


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


def _build_stem_splice_graph(
    stem_slices: PreparedStemSlices,
    duration_ms: int,
    audio_index: int,
    sample_rate: int,
) -> str:
    total_samples = round(duration_ms * sample_rate / 1000)
    layout_suffix = (
        f":channel_layouts={stem_slices.channel_layout}"
        if stem_slices.channel_layout
        else ""
    )
    fmt = f"aformat=sample_fmts=fltp:sample_rates={sample_rate}{layout_suffix}"
    segments: list[tuple[str, int, int]] = []
    cursor = 0
    for win in stem_slices.windows:
        if cursor < win.start_sample:
            segments.append(("orig", cursor, win.start_sample))
        segments.append(("stem", win.packed_offset, win.packed_end))
        cursor = win.end_sample
    if cursor < total_samples:
        segments.append(("orig", cursor, total_samples))

    orig_segs = [idx for idx, (kind, _, _) in enumerate(segments) if kind == "orig"]
    stem_segs = [idx for idx, (kind, _, _) in enumerate(segments) if kind == "stem"]
    graph: list[str] = []
    if len(orig_segs) == 1:
        graph.append(f"[0:{audio_index}]{fmt}[orig_src_0]")
        orig_map = {orig_segs[0]: "[orig_src_0]"}
    elif len(orig_segs) > 1:
        labels = "".join(f"[orig_src_{i}]" for i in range(len(orig_segs)))
        graph.append(f"[0:{audio_index}]{fmt},asplit={len(orig_segs)}{labels}")
        orig_map = {seg_idx: f"[orig_src_{i}]" for i, seg_idx in enumerate(orig_segs)}
    else:
        orig_map = {}

    if len(stem_segs) == 1:
        graph.append(f"[1:a]{fmt}[stem_src_0]")
        stem_map = {stem_segs[0]: "[stem_src_0]"}
    else:
        labels = "".join(f"[stem_src_{i}]" for i in range(len(stem_segs)))
        graph.append(f"[1:a]{fmt},asplit={len(stem_segs)}{labels}")
        stem_map = {seg_idx: f"[stem_src_{i}]" for i, seg_idx in enumerate(stem_segs)}

    for seg_idx, (kind, start_s, end_s) in enumerate(segments):
        src_label = orig_map[seg_idx] if kind == "orig" else stem_map[seg_idx]
        dst_label = "[muted]" if len(segments) == 1 else f"[mseg_{seg_idx}]"
        graph.append(
            f"{src_label}atrim=start_sample={start_s}:end_sample={end_s},"
            f"asettb=1/{sample_rate},asetpts=N{dst_label}"
        )
    if len(segments) > 1:
        joins = "".join(f"[mseg_{i}]" for i in range(len(segments)))
        graph.append(f"{joins}concat=n={len(segments)}:v=0:a=1[muted]")
    return ";".join(graph)


def _filter_graph(
    edits: tuple[Edit, ...],
    duration_ms: int,
    video_index: int,
    audio_index: int,
    sample_rate: int,
    *,
    stem_slices: PreparedStemSlices | None = None,
    default_skip_transition: SkipTransition = "cut",
    default_skip_transition_ms: int = 500,
) -> str:
    graph = []
    skips = sorted(
        (edit for edit in edits if edit.action == "skip"),
        key=lambda e: (e.start_ms, e.end_ms),
    )
    mutes = [edit for edit in edits if edit.action == "mute"]
    audio = f"[0:{audio_index}]"
    if mutes:
        if stem_slices is not None and stem_slices.used_stem_separation:
            graph.append(
                _build_stem_splice_graph(
                    stem_slices, duration_ms, audio_index, sample_rate
                )
            )
        else:
            mute = _mute_expression(mutes, sample_rate)
            graph.append(f"{audio}aeval=exprs='if({mute},0,val(ch))':c=same[muted]")
        audio = "[muted]"
    if not skips:
        return ";".join(graph)
    keep = _kept_ranges(skips, duration_ms)
    junctions = resolve_skip_junctions(
        keep,
        skips,
        default_transition=default_skip_transition,
        default_transition_ms=default_skip_transition_ms,
    )
    if any(j.mode != "cut" for j in junctions):
        graph.extend(
            build_transition_skip_graph(
                video_in=f"[0:{video_index}]",
                audio_in=audio,
                video_out="[video]",
                audio_out="[edited]",
                kept=keep,
                junctions=junctions,
                sample_rate=sample_rate,
            )
        )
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
    source: Path,
    ffprobe: Path,
    revision: FamilyRevision,
    filtered: bool,
    *,
    progress_callback: Callable[..., None] | None = None,
    pct_start: float = 0.0,
    pct_end: float = 8.0,
) -> RenderSource:
    size = source.stat()
    _emit_progress(
        progress_callback, "Verifying source integrity (SHA-256)...", pct_start
    )
    digest = hashlib.sha256()
    bytes_read = 0
    next_report = 32 * 1024 * 1024
    total_bytes = max(1, size.st_size)
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            bytes_read += len(block)
            if progress_callback is not None and bytes_read >= next_report:
                ratio = min(1.0, bytes_read / total_bytes)
                _emit_progress(
                    progress_callback,
                    "Verifying source integrity (SHA-256)...",
                    pct_start + ratio * (pct_end - pct_start),
                )
                next_report = bytes_read + 32 * 1024 * 1024
    if digest.hexdigest() != revision.evidence.source_sha256:
        raise FamilyFilterError("The source SHA-256 does not match this edition")
    _emit_progress(progress_callback, "Inspecting source streams...", pct_end)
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
    field_order = video.get("field_order")
    field_ok = field_order == "progressive" or (
        profile == "lossless" and field_order in INTERLACED_ORDERS
    )
    if (
        pixel_format not in LOSSLESS_FORMATS
        or not field_ok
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


def _audio_language_options(audio: dict, count: int) -> list[str]:
    tags = audio.get("tags")
    language = tags.get("language") if isinstance(tags, dict) else None
    if not isinstance(language, str) or not re.fullmatch(r"[a-z]{3}", language):
        return []
    options: list[str] = []
    for index in range(count):
        options.extend([f"-metadata:s:a:{index}", f"language={language}"])
    return options


def _maybe_prepare_stem_slices(
    *,
    ffmpeg: Path,
    source: Path,
    audio_stream: dict,
    edits: tuple[Edit, ...],
    duration_ms: int,
    work: Path,
    stem_options: StemAudioOptions | None,
    timeout: int,
    progress_callback: Callable[..., None] | None,
) -> PreparedStemSlices | None:
    if stem_options is None or stem_options.mode != "stem":
        return None
    mutes = [edit for edit in edits if edit.action == "mute"]
    if not mutes:
        return None
    return prepare_stem_muted_slices(
        ffmpeg=ffmpeg,
        source=source,
        audio_stream=audio_stream,
        mutes=mutes,
        duration_ms=duration_ms,
        work=work,
        options=stem_options,
        timeout=timeout,
        progress_callback=(
            (lambda stage, pct=None: _emit_progress(progress_callback, stage, pct))
            if progress_callback is not None
            else None
        ),
    )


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
    progress_callback: Callable[..., None] | None = None,
    stem_options: StemAudioOptions | None = None,
    default_skip_transition: SkipTransition = "cut",
    default_skip_transition_ms: int = 500,
    render_threads: int = 0,
) -> None:
    """Produce a new staged MKV. Preserve the original and any failed partial."""
    if not confirm_render:
        raise FamilyFilterError("Explicit Family render confirmation is required")
    if not 1 <= timeout <= 86_400 or profile not in ("lossless", "compatible"):
        raise FamilyFilterError("Invalid render profile or timeout")
    in_threads, out_threads = _ffmpeg_thread_flags(render_threads)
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
    info = _inspect_source(
        source,
        ffprobe,
        revision,
        bool(edits),
        progress_callback=progress_callback,
        pct_start=0.0,
        pct_end=8.0,
    )
    if shutil.disk_usage(parent).free < info.size + 256 * 1024 * 1024:
        raise FamilyFilterError("Insufficient staging space for the Family render")
    options, video_codec, audio_codec = _output_stream_options(
        info, cuts=bool(skipped_ms), filtered=bool(edits), profile=profile
    )
    options.extend(_audio_language_options(info.audio, 1))
    work.mkdir()
    stem_slices = _maybe_prepare_stem_slices(
        ffmpeg=ffmpeg,
        source=source,
        audio_stream=info.audio,
        edits=edits,
        duration_ms=revision.evidence.duration_ms,
        work=work,
        stem_options=stem_options,
        timeout=timeout,
        progress_callback=progress_callback,
    )
    use_stem = bool(stem_slices and stem_slices.used_stem_separation)
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-xerror",
        "-nostdin",
        "-n",
        "-noautorotate",
        *in_threads,
        "-i",
        str(source),
    ]
    if use_stem and stem_slices is not None:
        cmd.extend(["-i", str(stem_slices.packed_wav_path)])
    cmd.extend([
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ])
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
            stem_slices=stem_slices if use_stem else None,
            default_skip_transition=default_skip_transition,
            default_skip_transition_ms=default_skip_transition_ms,
        )
        with graph_path.open("x", encoding="ascii") as stream:
            stream.write(graph)
        cmd.extend(["-/filter_complex", str(graph_path)])
    expected_ms = compute_expected_render_duration_ms(
        edits,
        revision.evidence.duration_ms,
        default_transition=default_skip_transition,
        default_transition_ms=default_skip_transition_ms,
    )
    _run_ffmpeg_progress(
        [*cmd, *options, *out_threads, str(partial)],
        timeout,
        "Family render",
        expected_duration_ms=expected_ms,
        progress_callback=progress_callback,
        stage="Rendering Family MKV...",
        pct_start=8.0,
        pct_end=80.0,
    )
    _emit_progress(progress_callback, "Verifying output streams...", 80.0)
    _verify_output(
        ffprobe,
        partial,
        info,
        expected_ms,
        video_codec,
        audio_codec,
    )
    _run_ffmpeg_progress(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-xerror",
            "-nostdin",
            *out_threads,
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
        expected_duration_ms=expected_ms,
        progress_callback=progress_callback,
        stage="Verifying output decode...",
        pct_start=82.0,
        pct_end=96.0,
    )
    _emit_progress(progress_callback, "Finalizing staged Family MKV...", 96.0)
    current = source.stat()
    if (current.st_size, current.st_mtime_ns) != (info.size, info.mtime_ns):
        raise FamilyFilterError("The original changed during rendering")
    destination.hardlink_to(partial)
    partial.unlink()
    if edits:
        graph_path.unlink()
    if stem_slices is not None:
        stem_slices.packed_wav_path.unlink(missing_ok=True)
    work.rmdir()


_QSV_PRESETS = {"speed": "veryfast", "balanced": "medium", "quality": "slow"}
_NVENC_PRESETS = {"fast": "p3", "medium": "p4", "slow": "p6"}
_AUDIO_LAYOUT_CHANNELS = {"stereo": 2, "2.1": 3, "5.1": 6, "7.1": 8}
_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


def _encoder_table(
    q: str, preset: str, pix: str | None
) -> dict[str, tuple[list[str], str, str]]:
    sdr_or_10 = pix if pix in ("yuv420p", "yuv420p10le") else "yuv420p"
    amf = ["-rc", "qvbr", "-qvbr_quality_level", q, "-quality", preset]
    nvenc = ["-rc", "vbr", "-cq", q, "-preset", _NVENC_PRESETS.get(preset, "p4")]
    qsv = ["-global_quality", q, "-preset", _QSV_PRESETS.get(preset, "medium")]
    return {
        "vce_h265": (["-c:v", "hevc_amf", *amf], "hevc", "yuv420p"),
        "vce_h265_10bit": (
            ["-c:v", "hevc_amf", "-profile", "main10", "-bitdepth", "10", *amf],
            "hevc",
            "p010le",
        ),
        "vce_h264": (["-c:v", "h264_amf", *amf], "h264", "yuv420p"),
        "nvenc_h265": (
            ["-c:v", "hevc_nvenc", *nvenc],
            "hevc",
            pix if pix in ("yuv420p", "p010le") else "yuv420p",
        ),
        "nvenc_h264": (["-c:v", "h264_nvenc", *nvenc], "h264", "yuv420p"),
        "qsv_h265": (["-c:v", "hevc_qsv", *qsv], "hevc", "yuv420p"),
        "qsv_h264": (["-c:v", "h264_qsv", *qsv], "h264", "yuv420p"),
        "x265": (["-c:v", "libx265", "-crf", q, "-preset", preset], "hevc", sdr_or_10),
        "x264": (["-c:v", "libx264", "-crf", q, "-preset", preset], "h264", "yuv420p"),
        "svt_av1": (
            ["-c:v", "libsvtav1", "-crf", q, "-preset", preset],
            "av1",
            sdr_or_10,
        ),
    }


def _vbr_encoder_table(
    bitrate_kbps: int, preset: str, pix: str | None
) -> dict[str, tuple[list[str], str, str]]:
    sdr_or_10 = pix if pix in ("yuv420p", "yuv420p10le") else "yuv420p"
    maxrate = round(bitrate_kbps * 1.5)
    bufsize = bitrate_kbps * 2
    common = [
        "-b:v",
        f"{bitrate_kbps}k",
        "-maxrate",
        f"{maxrate}k",
        "-bufsize",
        f"{bufsize}k",
    ]
    amf = ["-rc", "vbr_peak", *common, "-quality", preset]
    nvenc = ["-rc", "vbr", *common, "-preset", _NVENC_PRESETS.get(preset, "p4")]
    qsv = [*common, "-preset", _QSV_PRESETS.get(preset, "medium")]
    cpu = [*common, "-preset", preset]
    return {
        "vce_h265": (["-c:v", "hevc_amf", *amf], "hevc", "yuv420p"),
        "vce_h265_10bit": (
            ["-c:v", "hevc_amf", "-profile", "main10", "-bitdepth", "10", *amf],
            "hevc",
            "p010le",
        ),
        "vce_h264": (["-c:v", "h264_amf", *amf], "h264", "yuv420p"),
        "nvenc_h265": (
            ["-c:v", "hevc_nvenc", *nvenc],
            "hevc",
            pix if pix in ("yuv420p", "p010le") else "yuv420p",
        ),
        "nvenc_h264": (["-c:v", "h264_nvenc", *nvenc], "h264", "yuv420p"),
        "qsv_h265": (["-c:v", "hevc_qsv", *qsv], "hevc", "yuv420p"),
        "qsv_h264": (["-c:v", "h264_qsv", *qsv], "h264", "yuv420p"),
        "x265": (["-c:v", "libx265", *cpu], "hevc", sdr_or_10),
        "x264": (["-c:v", "libx264", *cpu], "h264", "yuv420p"),
        "svt_av1": (["-c:v", "libsvtav1", *cpu], "av1", sdr_or_10),
    }


def _is_hdr(video: dict) -> bool:
    return (
        video.get("color_transfer") in _HDR_TRANSFERS
        or video.get("color_primaries") == "bt2020"
        or bool(video.get("side_data_list"))
    )


def _ffmpeg_video_options_for_profile(
    video: dict, profile: HandBrakeProfile
) -> tuple[list[str], str, int | None]:
    """Translate a RipWeaver HandBrake profile to FFmpeg video options."""
    height = int(video["height"])
    if profile.rate_control == "vbr":
        bitrate = (
            _bitrate_for_source_height(profile, height)
            if profile.resolution_policy == "source"
            else _bitrate_for_profile(profile)
        )
        entry = _vbr_encoder_table(
            bitrate, profile.encoder_preset, video.get("pix_fmt")
        ).get(profile.encoder)
    else:
        quality = round(
            _quality_for_source_height(profile, height)
            if profile.resolution_policy == "source"
            else _quality_for_profile(profile)
        )
        entry = _encoder_table(
            str(quality), profile.encoder_preset, video.get("pix_fmt")
        ).get(profile.encoder)
    if entry is None:
        raise FamilyFilterError("This HandBrake encoder has no single-pass equivalent")
    options, codec, pix_fmt = entry
    if _is_hdr(video) and pix_fmt not in ("p010le", "yuv420p10le"):
        raise FamilyFilterError(
            "HDR or tagged-metadata sources need a 10-bit encoder profile or 2-Pass"
        )
    options = [*options, "-pix_fmt", pix_fmt, "-fps_mode", "passthrough"]
    for key, flag in (
        ("color_primaries", "-color_primaries"),
        ("color_transfer", "-color_trc"),
        ("color_space", "-colorspace"),
    ):
        value = video.get(key)
        if isinstance(value, str) and value and value != "unknown":
            options.extend([flag, value])
    cap = _RESOLUTION_POLICIES[profile.resolution_policy]
    return options, codec, (cap if cap and height > cap else None)


def _ffmpeg_audio_plan_for_profile(
    audio: dict, profile: HandBrakeProfile
) -> list[tuple[int, int]]:
    """Ordered (channels, bitrate_kbps) AAC outputs; never invent channels."""
    source_channels = int(audio.get("channels") or 2)
    bitrates = {
        "stereo": profile.audio_bitrate_stereo,
        "2.1": profile.audio_bitrate_2_1,
        "5.1": profile.audio_bitrate_5_1,
        "7.1": profile.audio_bitrate_7_1,
    }
    plan: list[tuple[int, int]] = []
    seen: set[int] = set()
    for layout in _configured_audio_layouts(profile):
        if layout in _AUDIO_LAYOUT_CHANNELS:
            channels = min(_AUDIO_LAYOUT_CHANNELS[layout], source_channels)
            bitrate = bitrates[layout]
        else:
            channels = source_channels
            bitrate = (
                profile.audio_bitrate_5_1
                if source_channels >= 6
                else profile.audio_bitrate_stereo
            )
        if channels not in seen:
            seen.add(channels)
            plan.append((channels, bitrate))
    return plan


def _stream_ref(label: str) -> str:
    return label[1:-1] if label.startswith("[0:") else label


def _profile_graph(
    edits: tuple[Edit, ...],
    info: RenderSource,
    duration_ms: int,
    sample_rate: int,
    scale_height: int | None,
    audio_count: int,
    *,
    stem_slices: PreparedStemSlices | None = None,
    default_skip_transition: SkipTransition = "cut",
    default_skip_transition_ms: int = 500,
) -> tuple[str, str, list[str]]:
    pieces: list[str] = []
    skips = any(edit.action == "skip" for edit in edits)
    mutes = any(edit.action == "mute" for edit in edits)
    if edits:
        pieces.append(
            _filter_graph(
                edits,
                duration_ms,
                info.video["index"],
                info.audio["index"],
                sample_rate,
                stem_slices=stem_slices,
                default_skip_transition=default_skip_transition,
                default_skip_transition_ms=default_skip_transition_ms,
            )
        )
    video = "[video]" if skips else f"[0:{info.video['index']}]"
    audio = (
        "[edited]" if skips else "[muted]" if mutes else f"[0:{info.audio['index']}]"
    )
    if scale_height:
        pieces.append(f"{video}scale=-2:'min(ih,{scale_height})'[vscaled]")
        video = "[vscaled]"
    audio_labels = [audio]
    if audio_count > 1:
        audio_labels = [f"[af_{index}]" for index in range(audio_count)]
        pieces.append(f"{audio}asplit={audio_count}" + "".join(audio_labels))
    return ";".join(pieces), video, audio_labels


def _verify_profile_output(
    ffprobe: Path,
    output: Path,
    source: RenderSource,
    expected_ms: int,
    video_codec: str,
    audio_channels: list[int],
    *,
    scaled: bool,
) -> None:
    try:
        payload = _probe(ffprobe, output)
        streams = payload["streams"]
        videos = [row for row in streams if row["codec_type"] == "video"]
        audios = [row for row in streams if row["codec_type"] == "audio"]
        output_ms = round(float(payload["format"]["duration"]) * 1000)
        tolerance_ms = max(150, 2_000 / Fraction(source.video["avg_frame_rate"]))
        same_size = scaled or all(
            videos[0].get(key) == source.video.get(key) for key in ("width", "height")
        )
        audio_ok = [(row["codec_name"], int(row["channels"])) for row in audios] == [
            ("aac", channels) for channels in audio_channels
        ]
    except (ArithmeticError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise FamilyFilterError(
            "The output is missing required verification metadata"
        ) from exc
    if (
        len(videos) != 1
        or len(streams) != 1 + len(audios)
        or payload.get("chapters")
        or videos[0]["codec_name"] != video_codec
        or not audio_ok
        or not same_size
        or abs(output_ms - expected_ms) > tolerance_ms
    ):
        raise FamilyFilterError("The Family MKV failed duration or stream verification")


def _verify_decode(
    ffmpeg: Path,
    output: Path,
    timeout: int,
    *,
    expected_duration_ms: int = 0,
    progress_callback: Callable[..., None] | None = None,
    pct_start: float = 82.0,
    pct_end: float = 96.0,
    render_threads: int = 0,
) -> None:
    _in_t, out_threads = _ffmpeg_thread_flags(render_threads)
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-xerror",
        "-nostdin",
        *out_threads,
        "-i",
        str(output),
        "-map",
        "0:v:0",
        "-map",
        "0:a",
        "-f",
        "null",
        "-",
    ]
    if progress_callback is not None and expected_duration_ms > 0:
        _run_ffmpeg_progress(
            cmd,
            timeout,
            "Family output decode",
            expected_duration_ms=expected_duration_ms,
            progress_callback=progress_callback,
            stage="Verifying output decode...",
            pct_start=pct_start,
            pct_end=pct_end,
        )
        return
    _run(cmd, timeout, "Family output decode")


def _prepare_profile_render(
    source: Path, destination: Path, ffmpeg: Path, ffprobe: Path
) -> tuple[Path, Path, Path, Path, Path]:
    ffmpeg, ffprobe = ffmpeg.resolve(strict=True), ffprobe.resolve(strict=True)
    if not ffmpeg.is_file() or not ffprobe.is_file():
        raise FamilyFilterError("FFmpeg and FFprobe must be existing executables")
    source = source.resolve(strict=True)
    if source.suffix.lower() != ".mkv" or not source.is_file():
        raise FamilyFilterError("Select one existing source MKV")
    parent = destination.parent.resolve(strict=True)
    destination = parent / destination.name
    work = destination.with_suffix(".family-work")
    if destination.suffix.lower() != ".mkv" or parent == source.parent:
        raise FamilyFilterError("Select a new MKV path in a separate staging directory")
    if any(path.exists() or path.is_symlink() for path in (destination, work)):
        raise FamilyFilterError("A Family output or partial already exists")
    return ffmpeg, ffprobe, source, destination, work


def _single_pass_render(
    source: Path,
    destination: Path,
    work: Path,
    revision: FamilyRevision,
    edits: tuple[Edit, ...],
    info: RenderSource,
    *,
    ffmpeg: Path,
    ffprobe: Path,
    profile: HandBrakeProfile,
    timeout: int,
    progress_callback: Callable[..., None] | None = None,
    stem_options: StemAudioOptions | None = None,
    default_skip_transition: SkipTransition = "cut",
    default_skip_transition_ms: int = 500,
    render_threads: int = 0,
) -> None:
    if profile.nlmeans_preset is not None:
        raise FamilyFilterError(
            "NLMeans grain cleanup requires 2-Pass via HandBrakeCLI"
        )
    in_threads, out_threads = _ffmpeg_thread_flags(render_threads)
    video_options, video_codec, scale_height = _ffmpeg_video_options_for_profile(
        info.video, profile
    )
    plan = _ffmpeg_audio_plan_for_profile(info.audio, profile)
    try:
        sample_rate = int(info.audio["sample_rate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FamilyFilterError("The selected track has no usable sample rate") from exc
    partial = work / "output.partial.mkv"
    graph_path = work / "filters.txt"
    work.mkdir()
    stem_slices = _maybe_prepare_stem_slices(
        ffmpeg=ffmpeg,
        source=source,
        audio_stream=info.audio,
        edits=edits,
        duration_ms=revision.evidence.duration_ms,
        work=work,
        stem_options=stem_options,
        timeout=timeout,
        progress_callback=progress_callback,
    )
    use_stem = bool(stem_slices and stem_slices.used_stem_separation)
    graph, video_label, audio_labels = _profile_graph(
        edits,
        info,
        revision.evidence.duration_ms,
        sample_rate,
        scale_height,
        len(plan),
        stem_slices=stem_slices if use_stem else None,
        default_skip_transition=default_skip_transition,
        default_skip_transition_ms=default_skip_transition_ms,
    )
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-xerror",
        "-nostdin",
        "-n",
        "-noautorotate",
        *in_threads,
        "-i",
        str(source),
    ]
    if use_stem and stem_slices is not None:
        cmd.extend(["-i", str(stem_slices.packed_wav_path)])
    cmd.extend([
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ])
    if graph:
        with graph_path.open("x", encoding="ascii") as stream:
            stream.write(graph)
        cmd.extend(["-/filter_complex", str(graph_path)])
    cmd.extend(["-map", _stream_ref(video_label), *video_options])
    for index, (channels, bitrate) in enumerate(plan):
        cmd.extend([
            "-map",
            _stream_ref(audio_labels[index]),
            f"-c:a:{index}",
            "aac",
            f"-b:a:{index}",
            f"{bitrate}k",
            f"-ac:a:{index}",
            str(channels),
        ])
    cmd.extend(_audio_language_options(info.audio, len(plan)))
    expected_ms = compute_expected_render_duration_ms(
        edits,
        revision.evidence.duration_ms,
        default_transition=default_skip_transition,
        default_transition_ms=default_skip_transition_ms,
    )
    _run_ffmpeg_progress(
        [*cmd, *out_threads, str(partial)],
        timeout,
        "Family render",
        expected_duration_ms=expected_ms,
        progress_callback=progress_callback,
        stage="Encoding Family MKV (1-Pass)...",
        pct_start=8.0,
        pct_end=80.0,
    )
    _emit_progress(progress_callback, "Verifying output streams...", 80.0)
    _verify_profile_output(
        ffprobe,
        partial,
        info,
        expected_ms,
        video_codec,
        [channels for channels, _ in plan],
        scaled=scale_height is not None,
    )
    _verify_decode(
        ffmpeg,
        partial,
        timeout,
        expected_duration_ms=expected_ms,
        progress_callback=progress_callback,
        pct_start=82.0,
        pct_end=96.0,
        render_threads=render_threads,
    )
    _emit_progress(progress_callback, "Finalizing staged Family MKV...", 96.0)
    current = source.stat()
    if (current.st_size, current.st_mtime_ns) != (info.size, info.mtime_ns):
        raise FamilyFilterError("The original changed during rendering")
    destination.hardlink_to(partial)
    partial.unlink()
    if graph:
        graph_path.unlink()
    if stem_slices is not None:
        stem_slices.packed_wav_path.unlink(missing_ok=True)
    work.rmdir()


def _two_pass_render(
    source: Path,
    destination: Path,
    work: Path,
    revision: FamilyRevision,
    info: RenderSource,
    *,
    ffmpeg: Path,
    ffprobe: Path,
    profile: HandBrakeProfile,
    handbrake_executable: Path | None,
    allow_incomplete: bool,
    timeout: int,
    progress_callback: Callable[..., None] | None,
    handbrake_runner,
    stem_options: StemAudioOptions | None = None,
    default_skip_transition: SkipTransition = "cut",
    default_skip_transition_ms: int = 500,
    render_threads: int = 0,
) -> None:
    if handbrake_executable is None or not handbrake_executable.is_file():
        raise FamilyFilterError("HandBrakeCLI is required for 2-Pass rendering")
    work.mkdir()
    edited = work / "edited-intermediate.mkv"
    run_dir = work / "handbrake-run"
    run_dir.mkdir()
    _emit_progress(
        progress_callback,
        "Pass 1/2: Applying frame cuts and audio mutes (lossless)...",
        5.0,
    )

    def _pass1_progress(
        stage: str,
        pct: float | None = None,
        metrics: dict[str, float | None] | None = None,
    ) -> None:
        scaled = 5.0 + (pct / 100.0) * 43.0 if pct is not None else None
        _emit_progress(progress_callback, f"Pass 1/2: {stage}", scaled, metrics=metrics)

    render_family_mkv(
        source,
        edited,
        revision,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        profile="lossless",
        confirm_render=True,
        allow_incomplete=allow_incomplete,
        timeout=timeout,
        progress_callback=_pass1_progress if progress_callback else None,
        stem_options=stem_options,
        default_skip_transition=default_skip_transition,
        default_skip_transition_ms=default_skip_transition_ms,
        render_threads=render_threads,
    )
    stereo_only = int(info.audio.get("channels") or 2) <= 2
    hb_profile = replace(
        profile,
        audio_track=1,
        audio_language="default",
        audio_default_language="default",
        additional_audio="selected_only",
        retain_subtitles=False,
        subtitle_selection="none",
        audio_primary_layout="stereo" if stereo_only else profile.audio_primary_layout,
        audio_secondary_layout=(
            "none" if stereo_only else profile.audio_secondary_layout
        ),
    )
    _emit_progress(progress_callback, "Pass 2/2: Encoding with HandBrakeCLI...", 48.0)
    hb_kwargs: dict[str, object] = {}
    if progress_callback is not None:
        try:
            hb_params = inspect.signature(handbrake_runner).parameters
        except (TypeError, ValueError):
            hb_params = {}
        if (
            handbrake_runner is execute_handbrake_job
            or "progress_callback" in hb_params
        ):
            hb_kwargs["progress_callback"] = lambda frac: _emit_progress(
                progress_callback,
                "Pass 2/2: Encoding with HandBrakeCLI...",
                48.0 + max(0.0, min(1.0, float(frac))) * 48.0,
            )
    try:
        handbrake_runner(
            handbrake_executable,
            ffprobe,
            HandBrakeJob(
                media_id=f"family_{revision.evidence.source_sha256[:12]}",
                source=edited,
                destination=destination,
                profile=hb_profile,
            ),
            run_dir,
            confirm_transcode=True,
            timeout_seconds=timeout,
            **hb_kwargs,
        )
    except HandBrakeError as exc:
        raise FamilyFilterError(f"HandBrake pass failed: {exc}") from exc
    _emit_progress(progress_callback, "Finalizing staged Family MKV...", 96.0)
    shutil.rmtree(work)


def render_family_with_profile(
    source: Path,
    destination: Path,
    revision: FamilyRevision,
    *,
    ffmpeg: Path,
    ffprobe: Path,
    handbrake_profile: HandBrakeProfile,
    pipeline_mode: Literal["single_pass_ffmpeg", "two_pass_handbrake"],
    handbrake_executable: Path | None = None,
    confirm_render: bool,
    allow_incomplete: bool = False,
    timeout: int = 21_600,
    progress_callback: Callable[..., None] | None = None,
    handbrake_runner=execute_handbrake_job,
    stem_options: StemAudioOptions | None = None,
    default_skip_transition: SkipTransition = "cut",
    default_skip_transition_ms: int = 500,
    render_threads: int = 0,
) -> None:
    """Render a Family MKV with a saved RipWeaver HandBrake profile."""
    if not confirm_render:
        raise FamilyFilterError("Explicit Family render confirmation is required")
    if not 1 <= timeout <= 86_400 or pipeline_mode not in (
        "single_pass_ffmpeg",
        "two_pass_handbrake",
    ):
        raise FamilyFilterError("Invalid render pipeline or timeout")
    try:
        validate_handbrake_profile(handbrake_profile)
    except HandBrakeError as exc:
        raise FamilyFilterError(f"Invalid HandBrake profile: {exc}") from exc
    edits = build_edits(revision, allow_incomplete=allow_incomplete)
    ffmpeg, ffprobe, source, destination, work = _prepare_profile_render(
        source, destination, ffmpeg, ffprobe
    )
    inspect_end = 8.0 if pipeline_mode == "single_pass_ffmpeg" else 5.0
    info = _inspect_source(
        source,
        ffprobe,
        revision,
        bool(edits),
        progress_callback=progress_callback,
        pct_start=0.0,
        pct_end=inspect_end,
    )
    if shutil.disk_usage(destination.parent).free < info.size + 256 * 1024 * 1024:
        raise FamilyFilterError("Insufficient staging space for the Family render")
    if pipeline_mode == "single_pass_ffmpeg":
        _single_pass_render(
            source,
            destination,
            work,
            revision,
            edits,
            info,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            profile=handbrake_profile,
            timeout=timeout,
            progress_callback=progress_callback,
            stem_options=stem_options,
            default_skip_transition=default_skip_transition,
            default_skip_transition_ms=default_skip_transition_ms,
            render_threads=render_threads,
        )
        return
    _two_pass_render(
        source,
        destination,
        work,
        revision,
        info,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        profile=handbrake_profile,
        handbrake_executable=handbrake_executable,
        allow_incomplete=allow_incomplete,
        timeout=timeout,
        progress_callback=progress_callback,
        handbrake_runner=handbrake_runner,
        stem_options=stem_options,
        default_skip_transition=default_skip_transition,
        default_skip_transition_ms=default_skip_transition_ms,
        render_threads=render_threads,
    )
