"""Surgical vocal-stem muting with channel-aware slicing and float32 safety."""

from __future__ import annotations

import importlib.util
import io
import json
import math
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Protocol

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

from mkv_episode_matcher.core.external_ai import (
    ExternalAIError,
    separate_remote_audio,
    separate_remote_audio_batch,
)
from mkv_episode_matcher.media.family_filter import Edit, FamilyFilterError

AudioMuteMode = Literal["full", "stem"]
SurroundMuteMode = Literal["front_lcr", "full_mix", "center_only"]
MAX_STRETCH_RATIO = 1.15
MIN_STRETCH_RATIO = 1.0 / MAX_STRETCH_RATIO
DEFAULT_FADE_MS = 20
DEFAULT_PAD_MS = 5000
DEFAULT_BOUNDARY_FADE_MS = 25

_SAFE_LAYOUT_RE = re.compile(r"^[A-Za-z0-9_.()+]+$")


@dataclass(frozen=True)
class LayoutSpec:
    channels: int
    fc_index: int | None
    lfe_index: int | None
    non_lfe_groups: tuple[tuple[int, ...], ...]


# Exact FFmpeg channel order for standard mono/stereo/surround layouts.
# Both back-surround ("5.1") and side-surround ("5.1(side)") preserve order
# and never get remapped when written back to the exact source layout.
CHANNEL_LAYOUTS: dict[str, LayoutSpec] = {
    "mono": LayoutSpec(1, 0, None, ((0,),)),
    "stereo": LayoutSpec(2, None, None, ((0, 1),)),
    "2.1": LayoutSpec(3, None, 2, ((0, 1),)),
    "3.0": LayoutSpec(3, 2, None, ((0, 1), (2,))),
    "3.0(back)": LayoutSpec(3, None, None, ((0, 1), (2,))),
    "4.0": LayoutSpec(4, 2, None, ((0, 1), (2,), (3,))),
    "5.0": LayoutSpec(5, 2, None, ((0, 1), (2,), (3, 4))),
    "5.0(side)": LayoutSpec(5, 2, None, ((0, 1), (2,), (3, 4))),
    "5.1": LayoutSpec(6, 2, 3, ((0, 1), (2,), (4, 5))),
    "5.1(side)": LayoutSpec(6, 2, 3, ((0, 1), (2,), (4, 5))),
    "6.1": LayoutSpec(7, 2, 3, ((0, 1), (2,), (4,), (5, 6))),
    "6.1(back)": LayoutSpec(7, 2, 3, ((0, 1), (2,), (4,), (5, 6))),
    "6.1(front)": LayoutSpec(7, 2, 3, ((0, 1), (2,), (4, 5), (6,))),
    "7.1": LayoutSpec(8, 2, 3, ((0, 1), (2,), (4, 5), (6, 7))),
    "7.1(wide)": LayoutSpec(8, 2, 3, ((0, 1), (2,), (4, 5), (6, 7))),
    "7.1(wide-side)": LayoutSpec(8, 2, 3, ((0, 1), (2,), (4, 5), (6, 7))),
}


def resolve_layout_spec(channels: int, channel_layout: str | None) -> LayoutSpec:
    """Resolve an FFmpeg channel layout without hardcoding 5.1 back surrounds."""
    if channels <= 0:
        raise FamilyFilterError("Audio stream has an invalid channel count")
    if isinstance(channel_layout, str):
        key = channel_layout.strip().lower()
        if key in CHANNEL_LAYOUTS and CHANNEL_LAYOUTS[key].channels == channels:
            return CHANNEL_LAYOUTS[key]
    if channels == 1:
        return CHANNEL_LAYOUTS["mono"]
    if channels == 2:
        return CHANNEL_LAYOUTS["stereo"]
    # Fallback for unknown multi-channel layouts: keep channel 3 untouched if >= 6
    # only when explicitly marked as 5.1+; otherwise process all channels safely.
    pairs: list[tuple[int, ...]] = []
    idx = 0
    while idx < channels:
        if idx + 1 < channels:
            pairs.append((idx, idx + 1))
            idx += 2
        else:
            pairs.append((idx,))
            idx += 1
    return LayoutSpec(channels, None, None, tuple(pairs))


def sanitize_channel_layout(channel_layout: str | None) -> str | None:
    if not isinstance(channel_layout, str):
        return None
    cleaned = channel_layout.strip()
    if not cleaned or not _SAFE_LAYOUT_RE.fullmatch(cleaned):
        return None
    return cleaned


@dataclass(frozen=True)
class PaddedMuteWindow:
    start_sample: int
    end_sample: int
    mutes: tuple[tuple[int, int], ...]
    packed_offset: int

    @property
    def length(self) -> int:
        return self.end_sample - self.start_sample

    @property
    def packed_end(self) -> int:
        return self.packed_offset + self.length


@dataclass(frozen=True)
class PreparedStemSlices:
    packed_wav_path: Path
    windows: tuple[PaddedMuteWindow, ...]
    sample_rate: int
    channels: int
    channel_layout: str | None
    used_stem_separation: bool
    fallback_reason: str | None = None


@dataclass(frozen=True)
class ReplacementResult:
    audio: np.ndarray
    sample_rate: int
    stretch_ratio: float = 1.0
    label: str | None = None


@dataclass(frozen=True)
class ReplacementContext:
    vocals: np.ndarray
    instrumental: np.ndarray
    original: np.ndarray
    sample_rate: int
    mute_start: int
    mute_end: int
    window_start_sample: int


class WordReplacer(Protocol):
    def replace_span(self, context: ReplacementContext) -> ReplacementResult | None: ...


class StemSeparator(Protocol):
    def separate(
        self, audio: np.ndarray, sample_rate: int
    ) -> tuple[np.ndarray, np.ndarray, int]: ...

    def separate_batch(
        self, items: list[tuple[np.ndarray, int]]
    ) -> list[tuple[np.ndarray, np.ndarray, int]]: ...


@dataclass(frozen=True)
class StemAudioOptions:
    mode: AudioMuteMode = "stem"
    surround_mode: SurroundMuteMode = "center_only"
    fade_ms: int = DEFAULT_FADE_MS
    pad_ms: int = DEFAULT_PAD_MS
    boundary_fade_ms: int = DEFAULT_BOUNDARY_FADE_MS
    separator: StemSeparator | None = None
    word_replacer: WordReplacer | None = None
    fallback_to_full_mute: bool = True


def _encode_wav_f32(audio: np.ndarray, sample_rate: int) -> bytes:
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    buffer = io.BytesIO()
    sf.write(buffer, arr, sample_rate, format="WAV", subtype="FLOAT")
    return buffer.getvalue()


def _decode_wav_f32(wav_bytes: bytes) -> tuple[np.ndarray, int]:
    data, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=True)
    if not np.all(np.isfinite(data)):
        raise FamilyFilterError("Separator returned non-finite audio samples")
    return np.asarray(data, dtype=np.float32), int(sr)


def _match_channels(arr: np.ndarray, target_channels: int | None) -> np.ndarray:
    if target_channels is None or arr.shape[1] == target_channels:
        return arr
    if arr.shape[1] == 1 and target_channels == 2:
        return np.repeat(arr, 2, axis=1)
    if arr.shape[1] == 2 and target_channels == 1:
        return np.mean(arr, axis=1, keepdims=True, dtype=np.float32)
    raise FamilyFilterError(
        f"Separator channel mismatch: got {arr.shape[1]}, expected {target_channels}"
    )


def resample_and_fit(
    audio: np.ndarray,
    src_sr: int,
    dst_sr: int,
    target_len: int,
    *,
    target_channels: int | None = None,
) -> np.ndarray:
    """Resample float32 audio (e.g. 44.1 kHz -> 48 kHz) and enforce exact sample length."""
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    if not np.all(np.isfinite(arr)):
        raise FamilyFilterError("Audio stem contains non-finite samples")
    if src_sr <= 0 or dst_sr <= 0 or target_len < 0:
        raise FamilyFilterError("Invalid resampling parameters")
    arr = _match_channels(arr, target_channels)
    if src_sr != dst_sr and arr.shape[0] > 0:
        divisor = math.gcd(src_sr, dst_sr)
        up = dst_sr // divisor
        down = src_sr // divisor
        arr = resample_poly(arr, up, down, axis=0).astype(np.float32, copy=False)
        if not np.all(np.isfinite(arr)):
            raise FamilyFilterError("Resampled audio stem contains non-finite samples")
    if arr.shape[0] > target_len:
        arr = arr[:target_len, :]
    elif arr.shape[0] < target_len:
        pad = np.zeros((target_len - arr.shape[0], arr.shape[1]), dtype=np.float32)
        arr = np.concatenate([arr, pad], axis=0)
    return np.ascontiguousarray(arr, dtype=np.float32)


def validate_replacement_clip(
    result: ReplacementResult | None,
    *,
    target_len: int,
    target_sr: int,
    target_channels: int,
    max_stretch: float = MAX_STRETCH_RATIO,
    peak_limit: float = 1.5,
) -> np.ndarray | None:
    """Reject replacements needing excessive time-stretch, NaNs, or severe clipping."""
    if result is None:
        return None
    if not math.isfinite(result.stretch_ratio):
        return None
    if result.stretch_ratio > max_stretch or result.stretch_ratio < (1.0 / max_stretch):
        return None
    try:
        fitted = resample_and_fit(
            result.audio,
            result.sample_rate,
            target_sr,
            target_len,
            target_channels=target_channels,
        )
    except FamilyFilterError:
        return None
    if target_len == 0:
        return None
    peak = float(np.max(np.abs(fitted)))
    if not math.isfinite(peak) or peak > peak_limit:
        return None
    return fitted


def _raised_cosine_down(length: int) -> np.ndarray:
    if length <= 0:
        return np.empty(0, dtype=np.float32)
    t = np.linspace(0.0, math.pi, length, dtype=np.float32)
    return 0.5 * (1.0 + np.cos(t))


def _raised_cosine_up(length: int) -> np.ndarray:
    if length <= 0:
        return np.empty(0, dtype=np.float32)
    t = np.linspace(0.0, math.pi, length, dtype=np.float32)
    return 0.5 * (1.0 - np.cos(t))


def _apply_mute_gain_envelope(
    length: int,
    mutes: list[tuple[int, int]],
    fade_samples: int,
) -> np.ndarray:
    gain = np.ones(length, dtype=np.float32)
    for raw_start, raw_end in mutes:
        start = max(0, min(length, raw_start))
        end = max(start, min(length, raw_end))
        span = end - start
        if span <= 0:
            continue
        fade = min(fade_samples, span // 2)
        if fade > 0:
            gain[start : start + fade] = np.minimum(
                gain[start : start + fade], _raised_cosine_down(fade)
            )
            gain[end - fade : end] = np.minimum(
                gain[end - fade : end], _raised_cosine_up(fade)
            )
        if start + fade < end - fade:
            gain[start + fade : end - fade] = 0.0
    return gain


def _bake_boundary_crossfade(
    original: np.ndarray,
    processed: np.ndarray,
    boundary_fade_samples: int,
) -> np.ndarray:
    out = processed.copy()
    n = out.shape[0]
    edge = min(boundary_fade_samples, n // 2)
    if edge <= 0:
        return out
    blend_in = _raised_cosine_up(edge)[:, None]
    blend_out = _raised_cosine_down(edge)[:, None]
    out[:edge] = original[:edge] * (1.0 - blend_in) + out[:edge] * blend_in
    out[n - edge :] = (
        original[n - edge :] * (1.0 - blend_out) + out[n - edge :] * blend_out
    )
    return out


def _resolve_span_edits(
    voc: np.ndarray,
    inst: np.ndarray,
    orig: np.ndarray,
    mutes: list[tuple[int, int]],
    sample_rate: int,
    word_replacer: WordReplacer | None,
    window_start_sample: int,
) -> tuple[list[tuple[int, int]], list[tuple[int, int, np.ndarray]]]:
    n_samples, n_channels = orig.shape
    remaining_mutes: list[tuple[int, int]] = []
    replacements: list[tuple[int, int, np.ndarray]] = []
    for raw_start, raw_end in mutes:
        start = max(0, min(n_samples, raw_start))
        end = max(start, min(n_samples, raw_end))
        if end <= start:
            continue
        replaced = None
        if word_replacer is not None:
            ctx = ReplacementContext(
                vocals=voc,
                instrumental=inst,
                original=orig,
                sample_rate=sample_rate,
                mute_start=start,
                mute_end=end,
                window_start_sample=window_start_sample,
            )
            try:
                candidate = word_replacer.replace_span(ctx)
            except Exception:
                candidate = None
            replaced = validate_replacement_clip(
                candidate,
                target_len=end - start,
                target_sr=sample_rate,
                target_channels=n_channels,
            )
        if replaced is not None:
            replacements.append((start, end, replaced))
        else:
            remaining_mutes.append((start, end))
    return remaining_mutes, replacements


def apply_ramped_vocal_mute(
    vocals: np.ndarray,
    instrumental: np.ndarray,
    original: np.ndarray,
    mutes: list[tuple[int, int]],
    sample_rate: int,
    *,
    fade_ms: int = DEFAULT_FADE_MS,
    boundary_fade_ms: int = DEFAULT_BOUNDARY_FADE_MS,
    word_replacer: WordReplacer | None = None,
    window_start_sample: int = 0,
) -> np.ndarray:
    """Mute (or safely replace) flagged spans in vocals only and bake slice edge fades."""
    orig = np.asarray(original, dtype=np.float32)
    if orig.ndim == 1:
        orig = orig[:, None]
    n_samples = orig.shape[0]
    voc = np.asarray(vocals, dtype=np.float32).copy()
    inst = np.asarray(instrumental, dtype=np.float32)
    if voc.shape != orig.shape or inst.shape != orig.shape:
        raise FamilyFilterError("Vocal and instrumental stems must match slice shape")
    fade_samples = max(1, round(fade_ms * sample_rate / 1000))
    boundary_samples = max(0, round(boundary_fade_ms * sample_rate / 1000))
    remaining_mutes, replacements = _resolve_span_edits(
        voc, inst, orig, mutes, sample_rate, word_replacer, window_start_sample
    )

    if remaining_mutes:
        gain = _apply_mute_gain_envelope(n_samples, remaining_mutes, fade_samples)
        voc *= gain[:, None]

    for start, end, clip in replacements:
        span = end - start
        fade = min(fade_samples, span // 2)
        alpha = np.ones(span, dtype=np.float32)
        if fade > 0:
            alpha[:fade] = _raised_cosine_up(fade)
            alpha[span - fade :] = _raised_cosine_down(fade)
        alpha_2d = alpha[:, None]
        voc[start:end] = voc[start:end] * (1.0 - alpha_2d) + clip * alpha_2d

    combined = voc + inst
    if not np.all(np.isfinite(combined)):
        raise FamilyFilterError("Stem remix produced non-finite samples")
    return np.ascontiguousarray(
        _bake_boundary_crossfade(orig, combined, boundary_samples),
        dtype=np.float32,
    )


def _expanded_window_bounds(
    edit: Edit,
    s_start: int,
    s_end: int,
    *,
    sample_rate: int,
    pad_samples: int,
    ref_pad_samples: int,
    max_ref_reach_samples: int,
    total_samples: int,
) -> tuple[int, int]:
    w_start = max(0, s_start - pad_samples)
    w_end = min(total_samples, s_end + pad_samples)
    for ref in getattr(edit, "voice_ref_spans", ()):
        r_start = max(0, ref.start_ms * sample_rate // 1000 - ref_pad_samples)
        r_end = min(
            total_samples, (ref.end_ms * sample_rate + 999) // 1000 + ref_pad_samples
        )
        r_start = max(0, max(s_start - max_ref_reach_samples, r_start))
        r_end = min(total_samples, min(s_end + max_ref_reach_samples, r_end))
        w_start = min(w_start, r_start)
        w_end = max(w_end, r_end)
    return w_start, w_end


def plan_padded_mute_windows(
    mutes: list[Edit],
    duration_ms: int,
    sample_rate: int,
    *,
    pad_ms: int = DEFAULT_PAD_MS,
) -> list[PaddedMuteWindow]:
    """Merge overlapping padded mute windows into exact sample-indexed slices."""
    if not mutes or duration_ms <= 0 or sample_rate <= 0:
        return []
    total_samples = round(duration_ms * sample_rate / 1000)
    pad_samples = max(0, round(pad_ms * sample_rate / 1000))
    ref_pad_samples = max(0, round(500 * sample_rate / 1000))
    max_ref_reach_samples = round(35_000 * sample_rate / 1000)
    raw_spans: list[tuple[int, int, int, int]] = []
    for edit in mutes:
        if edit.end_ms <= edit.start_ms:
            continue
        s_start = max(0, edit.start_ms * sample_rate // 1000)
        s_end = min(total_samples, (edit.end_ms * sample_rate + 999) // 1000)
        if s_end <= s_start:
            continue
        w_start, w_end = _expanded_window_bounds(
            edit,
            s_start,
            s_end,
            sample_rate=sample_rate,
            pad_samples=pad_samples,
            ref_pad_samples=ref_pad_samples,
            max_ref_reach_samples=max_ref_reach_samples,
            total_samples=total_samples,
        )
        raw_spans.append((w_start, w_end, s_start, s_end))
    raw_spans.sort(key=lambda item: (item[0], item[2], item[3]))
    groups: list[tuple[int, int, list[tuple[int, int]]]] = []
    for w_start, w_end, s_start, s_end in raw_spans:
        if groups and w_start <= groups[-1][1]:
            prev_s, prev_e, prev_mutes = groups[-1]
            prev_mutes.append((s_start, s_end))
            groups[-1] = (prev_s, max(prev_e, w_end), prev_mutes)
        else:
            groups.append((w_start, w_end, [(s_start, s_end)]))

    windows: list[PaddedMuteWindow] = []
    packed_cursor = 0
    for w_start, w_end, abs_mutes in groups:
        abs_mutes.sort()
        local_mutes = tuple((s - w_start, e - w_start) for s, e in abs_mutes)
        win = PaddedMuteWindow(
            start_sample=w_start,
            end_sample=w_end,
            mutes=local_mutes,
            packed_offset=packed_cursor,
        )
        windows.append(win)
        packed_cursor += win.length
    return windows


def _extract_packed_slices(
    ffmpeg: Path,
    source: Path,
    audio_index: int,
    windows: list[PaddedMuteWindow],
    sample_rate: int,
    channels: int,
    work: Path,
    *,
    timeout: int = 1800,
) -> tuple[np.ndarray, list[PaddedMuteWindow]]:
    script_path = work / "extract-slices.txt"
    raw_wav = work / "raw-slices.wav"
    count = len(windows)
    parts: list[str] = []
    if count == 1:
        w = windows[0]
        parts.append(
            f"[0:{audio_index}]atrim=start_sample={w.start_sample}:end_sample={w.end_sample},"
            f"asettb=1/{sample_rate},asetpts=PTS-STARTPTS[out]"
        )
    else:
        split_labels = "".join(f"[s{i}]" for i in range(count))
        parts.append(f"[0:{audio_index}]asplit={count}{split_labels}")
        for i, w in enumerate(windows):
            parts.append(
                f"[s{i}]atrim=start_sample={w.start_sample}:end_sample={w.end_sample},"
                f"asettb=1/{sample_rate},asetpts=PTS-STARTPTS[w{i}]"
            )
        joins = "".join(f"[w{i}]" for i in range(count))
        parts.append(f"{joins}concat=n={count}:v=0:a=1[out]")

    script_path.write_text(";".join(parts), encoding="ascii")
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-xerror",
        "-nostdin",
        "-y",
        "-threads",
        "4",
        "-i",
        str(source),
        "-/filter_complex",
        str(script_path),
        "-map",
        "[out]",
        "-c:a",
        "pcm_f32le",
        "-ar",
        str(sample_rate),
        str(raw_wav),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FamilyFilterError(
            f"Slice extraction failed ({type(exc).__name__})"
        ) from exc
    if proc.returncode:
        raise FamilyFilterError(f"Slice extraction failed (exit {proc.returncode})")

    data, got_sr = sf.read(raw_wav, dtype="float32", always_2d=True)
    if got_sr != sample_rate or data.shape[1] != channels:
        raise FamilyFilterError("Extracted slice WAV metadata did not match source")

    expected_total = sum(w.length for w in windows)
    actual_total = data.shape[0]
    adjusted = list(windows)
    if actual_total < expected_total:
        # Clamp trailing sample shortfall at EOF cleanly without crashing or drifting.
        shortfall = expected_total - actual_total
        last = adjusted[-1]
        if shortfall <= sample_rate and shortfall < last.length:
            adjusted[-1] = PaddedMuteWindow(
                start_sample=last.start_sample,
                end_sample=last.end_sample - shortfall,
                mutes=tuple(
                    (s, min(e, last.length - shortfall))
                    for s, e in last.mutes
                    if s < last.length - shortfall
                ),
                packed_offset=last.packed_offset,
            )
        else:
            raise FamilyFilterError("Extracted audio slices were shorter than expected")
    elif actual_total > expected_total:
        data = data[:expected_total, :]
    return np.ascontiguousarray(data, dtype=np.float32), adjusted


def _channel_groups_for_slice(
    layout: LayoutSpec, surround_mode: SurroundMuteMode
) -> tuple[tuple[int, ...], ...]:
    if layout.channels <= 2:
        return (tuple(range(layout.channels)),)
    if surround_mode == "center_only" and layout.fc_index is not None:
        return ((layout.fc_index,),)
    if surround_mode == "front_lcr" and layout.fc_index is not None and layout.channels >= 3:
        return ((0, 1), (layout.fc_index,))
    return layout.non_lfe_groups


def _separate_and_remix_slices(
    raw_data: np.ndarray,
    windows: list[PaddedMuteWindow],
    *,
    sample_rate: int,
    channels: int,
    channel_layout: str | None,
    options: StemAudioOptions,
    progress_callback: Callable[[str, float | None], None] | None,
) -> np.ndarray:
    assert options.separator is not None
    layout = resolve_layout_spec(channels, channel_layout)
    groups = _channel_groups_for_slice(layout, options.surround_mode)
    batch_inputs: list[tuple[np.ndarray, int]] = []
    batch_meta: list[tuple[int, tuple[int, ...]]] = []
    for win_idx, win in enumerate(windows):
        win_audio = raw_data[win.packed_offset : win.packed_end, :]
        for group in groups:
            batch_inputs.append((win_audio[:, list(group)], sample_rate))
            batch_meta.append((win_idx, group))
    if progress_callback is not None:
        progress_callback(
            f"Separating vocals ({len(batch_inputs)} slice(s), "
            f"{options.surround_mode.replace('_', ' ')})...",
            12.0,
        )
    separated = options.separator.separate_batch(batch_inputs)
    if len(separated) != len(batch_meta):
        raise FamilyFilterError("Stem separator returned an unexpected batch count")

    # Assemble full-channel stems per window first so word_replacer runs ONCE per window.
    window_stems: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    for win in windows:
        win_orig = raw_data[win.packed_offset : win.packed_end, :]
        window_stems.append((
            win_orig,
            np.zeros_like(win_orig, dtype=np.float32),
            win_orig.copy().astype(np.float32, copy=True),
        ))
    for (voc_raw, inst_raw, stem_sr), (win_idx, group) in zip(
        separated, batch_meta, strict=True
    ):
        win = windows[win_idx]
        _, voc_buf, inst_buf = window_stems[win_idx]
        voc_buf[:, list(group)] = resample_and_fit(
            voc_raw, stem_sr, sample_rate, win.length, target_channels=len(group)
        )
        inst_buf[:, list(group)] = resample_and_fit(
            inst_raw, stem_sr, sample_rate, win.length, target_channels=len(group)
        )

    output_data = raw_data.copy()
    for win, (win_orig, voc_buf, inst_buf) in zip(windows, window_stems, strict=True):
        mixed = apply_ramped_vocal_mute(
            voc_buf,
            inst_buf,
            win_orig,
            list(win.mutes),
            sample_rate,
            fade_ms=options.fade_ms,
            boundary_fade_ms=options.boundary_fade_ms,
            word_replacer=options.word_replacer,
            window_start_sample=win.start_sample,
        )
        output_data[win.packed_offset : win.packed_end, :] = mixed
    return output_data


def prepare_stem_muted_slices(
    *,
    ffmpeg: Path,
    source: Path,
    audio_stream: dict,
    mutes: list[Edit],
    duration_ms: int,
    work: Path,
    options: StemAudioOptions,
    timeout: int = 1800,
    progress_callback: Callable[[str, float | None], None] | None = None,
) -> PreparedStemSlices:
    """Extract padded mute slices, run batched stem separation, and pack float32 output."""
    sample_rate = int(audio_stream["sample_rate"])
    channels = int(audio_stream["channels"])
    audio_index = int(audio_stream["index"])
    channel_layout = sanitize_channel_layout(audio_stream.get("channel_layout"))
    packed_out = work / "stem-slices.wav"
    script_path = work / "extract-slices.txt"
    raw_wav = work / "raw-slices.wav"

    def _fallback(reason: str) -> PreparedStemSlices:
        raw_wav.unlink(missing_ok=True)
        script_path.unlink(missing_ok=True)
        packed_out.unlink(missing_ok=True)
        return PreparedStemSlices(
            packed_wav_path=packed_out,
            windows=(),
            sample_rate=sample_rate,
            channels=channels,
            channel_layout=channel_layout,
            used_stem_separation=False,
            fallback_reason=reason,
        )

    if options.separator is None:
        if options.fallback_to_full_mute:
            return _fallback("No stem separator configured")
        raise FamilyFilterError("No vocal stem separator is configured")

    windows = plan_padded_mute_windows(
        mutes, duration_ms, sample_rate, pad_ms=options.pad_ms
    )
    if not windows:
        return _fallback("No mute windows to process")

    try:
        if progress_callback is not None:
            progress_callback(
                f"Extracting {len(windows)} padded audio slice(s) for stem separation...",
                9.0,
            )
        raw_data, windows = _extract_packed_slices(
            ffmpeg,
            source,
            audio_index,
            windows,
            sample_rate,
            channels,
            work,
            timeout=timeout,
        )
        output_data = _separate_and_remix_slices(
            raw_data,
            windows,
            sample_rate=sample_rate,
            channels=channels,
            channel_layout=channel_layout,
            options=options,
            progress_callback=progress_callback,
        )
        sf.write(packed_out, output_data, sample_rate, format="WAV", subtype="FLOAT")
    except (FamilyFilterError, ExternalAIError, OSError, ValueError) as exc:
        if options.fallback_to_full_mute:
            reason = (
                str(exc)
                if isinstance(exc, FamilyFilterError | ExternalAIError)
                else type(exc).__name__
            )
            return _fallback(reason)
        raise
    finally:
        raw_wav.unlink(missing_ok=True)
        script_path.unlink(missing_ok=True)

    return PreparedStemSlices(
        packed_wav_path=packed_out,
        windows=tuple(windows),
        sample_rate=sample_rate,
        channels=channels,
        channel_layout=channel_layout,
        used_stem_separation=True,
    )


class RemoteStemSeparator:
    """Client for CT 101 guarded fp32 RoFormer service (batched + sequential fallback)."""

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "bs-roformer-v1",
        project_id: str = "ripweaver",
        timeout: float = 600.0,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.project_id = project_id
        self.timeout = timeout

    def separate(
        self, audio: np.ndarray, sample_rate: int
    ) -> tuple[np.ndarray, np.ndarray, int]:
        wav_bytes = _encode_wav_f32(audio, sample_rate)
        voc_bytes, inst_bytes = separate_remote_audio(
            self.base_url,
            wav_bytes,
            model=self.model,
            project_id=self.project_id,
            timeout=self.timeout,
        )
        voc, voc_sr = _decode_wav_f32(voc_bytes)
        inst, inst_sr = _decode_wav_f32(inst_bytes)
        if voc_sr != inst_sr:
            inst = resample_and_fit(
                inst, inst_sr, voc_sr, voc.shape[0], target_channels=voc.shape[1]
            )
        return voc, inst, voc_sr

    def separate_batch(
        self, items: list[tuple[np.ndarray, int]]
    ) -> list[tuple[np.ndarray, np.ndarray, int]]:
        if not items:
            return []
        if len(items) == 1:
            return [self.separate(items[0][0], items[0][1])]
        encoded = [_encode_wav_f32(audio, sr) for audio, sr in items]
        try:
            pairs = separate_remote_audio_batch(
                self.base_url,
                encoded,
                model=self.model,
                project_id=self.project_id,
                timeout=self.timeout,
            )
        except ExternalAIError as exc:
            # Older/single-slice servers still keep weights warm across sequential calls.
            if "HTTP 404" in str(exc) or "HTTP 405" in str(exc):
                return [self.separate(audio, sr) for audio, sr in items]
            raise
        results: list[tuple[np.ndarray, np.ndarray, int]] = []
        for voc_bytes, inst_bytes in pairs:
            voc, voc_sr = _decode_wav_f32(voc_bytes)
            inst, inst_sr = _decode_wav_f32(inst_bytes)
            if voc_sr != inst_sr:
                inst = resample_and_fit(
                    inst, inst_sr, voc_sr, voc.shape[0], target_channels=voc.shape[1]
                )
            results.append((voc, inst, voc_sr))
        return results


class LocalAudioSeparator:
    """Lazy python-audio-separator wrapper keeping weights warm in fp32 (no bf16)."""

    def __init__(
        self,
        model_filename: str = "UVR-MDX-NET-Voc_FT.onnx",
        *,
        use_autocast: bool = False,
    ) -> None:
        self.model_filename = model_filename
        self.use_autocast = use_autocast  # Must remain False on Pascal sm_60 (no bf16).
        self._separator = None

    def _ensure_loaded(self, output_dir: Path):
        if self._separator is not None:
            self._separator.output_dir = str(output_dir)
            return self._separator
        try:
            from audio_separator.separator import Separator
        except ImportError as exc:
            raise FamilyFilterError("python-audio-separator is not installed") from exc
        sep = Separator(
            output_dir=str(output_dir),
            output_format="WAV",
            use_autocast=self.use_autocast,
        )
        sep.load_model(model_filename=self.model_filename)
        self._separator = sep
        return sep

    def separate(
        self, audio: np.ndarray, sample_rate: int
    ) -> tuple[np.ndarray, np.ndarray, int]:
        return self.separate_batch([(audio, sample_rate)])[0]

    def separate_batch(
        self, items: list[tuple[np.ndarray, int]]
    ) -> list[tuple[np.ndarray, np.ndarray, int]]:
        if not items:
            return []
        results: list[tuple[np.ndarray, np.ndarray, int]] = []
        with TemporaryDirectory(prefix="rw-audio-sep-") as tmp:
            tmp_dir = Path(tmp)
            sep = self._ensure_loaded(tmp_dir)
            for idx, (audio, sr) in enumerate(items):
                in_wav = tmp_dir / f"in_{idx:03d}.wav"
                sf.write(
                    in_wav,
                    np.asarray(audio, dtype=np.float32),
                    sr,
                    format="WAV",
                    subtype="FLOAT",
                )
                out_files = sep.separate(str(in_wav))
                voc_path = None
                inst_path = None
                from mkv_episode_matcher.media.family_sep_worker import (
                    _classify_stem_name,
                )

                for raw in out_files:
                    candidate = Path(raw)
                    if not candidate.is_absolute():
                        candidate = tmp_dir / candidate
                    label = _classify_stem_name(candidate.name)
                    if label == "vocals":
                        voc_path = candidate
                    elif label == "instrumental":
                        inst_path = candidate
                if voc_path is None or inst_path is None:
                    raise FamilyFilterError(
                        "audio-separator did not emit vocals and instrumental stems"
                    )
                voc, voc_sr = sf.read(voc_path, dtype="float32", always_2d=True)
                inst, inst_sr = sf.read(inst_path, dtype="float32", always_2d=True)
                if voc_sr != inst_sr:
                    inst = resample_and_fit(
                        inst,
                        inst_sr,
                        voc_sr,
                        voc.shape[0],
                        target_channels=voc.shape[1],
                    )
                results.append((voc, inst, int(voc_sr)))
        return results


class LocalDemucsSeparator:
    """Lazy Demucs (htdemucs) wrapper forcing strict fp32 (no bf16 on Pascal sm_60)."""

    def __init__(self, model_name: str = "htdemucs", device: str = "auto") -> None:
        self.model_name = model_name
        self.device = device
        self._model = None
        self._torch = None
        self._resolved_device = "cpu"

    def _ensure_loaded(self):
        if self._model is not None:
            return self._model, self._torch, self._resolved_device
        try:
            import torch
            from demucs.pretrained import get_model
        except ImportError as exc:
            raise FamilyFilterError("demucs is not installed") from exc
        dev = (
            ("cuda" if torch.cuda.is_available() else "cpu")
            if self.device == "auto"
            else self.device
        )
        model = get_model(self.model_name).float().to(dev)
        model.eval()
        self._model = model
        self._torch = torch
        self._resolved_device = dev
        return model, torch, dev

    def separate(
        self, audio: np.ndarray, sample_rate: int
    ) -> tuple[np.ndarray, np.ndarray, int]:
        return self.separate_batch([(audio, sample_rate)])[0]

    def separate_batch(
        self, items: list[tuple[np.ndarray, int]]
    ) -> list[tuple[np.ndarray, np.ndarray, int]]:
        if not items:
            return []
        from demucs.apply import apply_model

        model, torch, dev = self._ensure_loaded()
        model_sr = int(model.samplerate)
        voc_idx = list(model.sources).index("vocals")
        results: list[tuple[np.ndarray, np.ndarray, int]] = []
        with torch.no_grad():
            for audio, sr in items:
                arr = np.asarray(audio, dtype=np.float32)
                if arr.ndim == 1:
                    arr = arr[:, None]
                orig_ch = arr.shape[1]
                stereo = np.repeat(arr, 2, axis=1) if orig_ch == 1 else arr[:, :2]
                if sr != model_sr:
                    target_n = round(stereo.shape[0] * model_sr / sr)
                    stereo = resample_and_fit(
                        stereo, sr, model_sr, target_n, target_channels=2
                    )
                tensor = torch.from_numpy(stereo.T.copy()).unsqueeze(0).float().to(dev)
                stems = apply_model(model, tensor, device=dev, progress=False)[0]
                voc = stems[voc_idx].cpu().numpy().T.astype(np.float32)
                inst = (
                    (stems.sum(dim=0) - stems[voc_idx])
                    .cpu()
                    .numpy()
                    .T.astype(np.float32)
                )
                if orig_ch == 1:
                    voc = np.mean(voc, axis=1, keepdims=True, dtype=np.float32)
                    inst = np.mean(inst, axis=1, keepdims=True, dtype=np.float32)
                results.append((voc, inst, model_sr))
        return results


class IsolatedAudioSeparator:
    """Subprocess wrapper around an isolated multi-backend audio-separator venv."""

    def __init__(
        self,
        python_path: Path,
        *,
        backend: str = "auto",
        model_filename: str = "UVR-MDX-NET-Voc_FT.onnx",
        model_dir: Path | None = None,
        timeout: int = 1800,
    ) -> None:
        self.python_path = Path(python_path)
        self.backend = backend
        self.model_filename = model_filename
        self.model_dir = Path(model_dir) if model_dir is not None else None
        self.timeout = timeout

    def separate(
        self, audio: np.ndarray, sample_rate: int
    ) -> tuple[np.ndarray, np.ndarray, int]:
        return self.separate_batch([(audio, sample_rate)])[0]

    def separate_batch(
        self, items: list[tuple[np.ndarray, int]]
    ) -> list[tuple[np.ndarray, np.ndarray, int]]:
        if not items:
            return []
        from mkv_episode_matcher.media.family_setup import (
            separator_command,
            tool_environment,
        )

        cmd_base = separator_command(
            self.python_path,
            backend=self.backend,
            model_filename=self.model_filename,
            model_dir=self.model_dir,
        )
        with TemporaryDirectory(prefix="rw-sep-iso-") as tmp:
            tmp_dir = Path(tmp)
            manifest_items: list[dict[str, str]] = []
            for idx, (audio, sr) in enumerate(items):
                arr = np.asarray(audio, dtype=np.float32)
                if arr.ndim == 1:
                    arr = arr[:, None]
                in_wav = tmp_dir / f"in_{idx:03d}.wav"
                voc_wav = tmp_dir / f"voc_{idx:03d}.wav"
                inst_wav = tmp_dir / f"inst_{idx:03d}.wav"
                sf.write(in_wav, arr, sr, format="WAV", subtype="FLOAT")
                manifest_items.append({
                    "input": str(in_wav),
                    "vocals": str(voc_wav),
                    "instrumental": str(inst_wav),
                })
            manifest_path = tmp_dir / "manifest.json"
            manifest_path.write_text(
                json.dumps({"items": manifest_items}), encoding="utf-8"
            )
            cmd = [*cmd_base, "--batch", str(manifest_path)]
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    env=tool_environment(),
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise FamilyFilterError(
                    f"Isolated audio separator failed ({type(exc).__name__})"
                ) from exc
            if proc.returncode:
                detail = (proc.stderr or "").strip()[:240]
                raise FamilyFilterError(
                    f"Isolated audio separator failed (exit {proc.returncode})"
                    + (f": {detail}" if detail else "")
                )
            results: list[tuple[np.ndarray, np.ndarray, int]] = []
            for entry in manifest_items:
                voc_path = Path(entry["vocals"])
                inst_path = Path(entry["instrumental"])
                if not voc_path.is_file() or not inst_path.is_file():
                    raise FamilyFilterError(
                        "Isolated audio separator did not emit both stem WAVs"
                    )
                voc, voc_sr = sf.read(voc_path, dtype="float32", always_2d=True)
                inst, inst_sr = sf.read(inst_path, dtype="float32", always_2d=True)
                if not np.all(np.isfinite(voc)) or not np.all(np.isfinite(inst)):
                    raise FamilyFilterError(
                        "Isolated audio separator emitted non-finite samples"
                    )
                if voc_sr != inst_sr:
                    inst = resample_and_fit(
                        inst,
                        inst_sr,
                        voc_sr,
                        voc.shape[0],
                        target_channels=voc.shape[1],
                    )
                results.append((voc, inst, int(voc_sr)))
            return results


class FallbackStemSeparator:
    """Try a primary separator and transparently fall back to a local backend."""

    def __init__(self, primary: StemSeparator, fallback: StemSeparator) -> None:
        self.primary = primary
        self.fallback = fallback

    def separate(
        self, audio: np.ndarray, sample_rate: int
    ) -> tuple[np.ndarray, np.ndarray, int]:
        try:
            return self.primary.separate(audio, sample_rate)
        except (FamilyFilterError, ExternalAIError, OSError, ValueError):
            return self.fallback.separate(audio, sample_rate)

    def separate_batch(
        self, items: list[tuple[np.ndarray, int]]
    ) -> list[tuple[np.ndarray, np.ndarray, int]]:
        if not items:
            return []
        try:
            return self.primary.separate_batch(items)
        except (FamilyFilterError, ExternalAIError, OSError, ValueError):
            return self.fallback.separate_batch(items)


def _resolve_isolated_python(config) -> Path | None:
    raw = getattr(config, "family_audio_sep_python", None)
    if raw:
        candidate = Path(raw)
        if candidate.is_file():
            return candidate
        return None
    from mkv_episode_matcher.media.family_setup import detected_separator_tools

    tools = detected_separator_tools()
    if tools and tools[0].get("python"):
        candidate = Path(str(tools[0]["python"]))
        if candidate.is_file():
            return candidate
    return None


def _build_local_separator(config, *, backend_choice: str) -> StemSeparator | None:
    model_name = (
        getattr(config, "family_audio_sep_model", None) or "UVR-MDX-NET-Voc_FT.onnx"
    )
    if backend_choice == "local_demucs":
        if importlib.util.find_spec("demucs") is not None:
            return LocalDemucsSeparator()
        return None
    worker_backend_map = {
        "local_onnx_cpu": "cpu",
        "local_directml": "directml",
        "local_cuda": "cuda",
        "local_coreml": "coreml",
        "auto": "auto",
    }
    worker_backend = worker_backend_map.get(backend_choice, "auto")
    iso_python = _resolve_isolated_python(config)
    if iso_python is not None:
        return IsolatedAudioSeparator(
            iso_python,
            backend=worker_backend,
            model_filename=model_name,
        )
    if importlib.util.find_spec("audio_separator") is not None:
        return LocalAudioSeparator(model_filename=model_name, use_autocast=False)
    if importlib.util.find_spec("demucs") is not None:
        return LocalDemucsSeparator()
    return None


def build_default_separator(config) -> StemSeparator | None:
    """Select separator honoring family_audio_sep_backend and remote fallback."""
    backend_choice = (
        str(getattr(config, "family_audio_sep_backend", None) or "auto").strip().lower()
    )
    remote_url = getattr(config, "external_audio_sep_url", None)
    remote_enabled = bool(getattr(config, "external_ai_enabled", False)) and bool(
        remote_url
    )
    fallback_local = bool(getattr(config, "external_ai_fallback_local", True))

    remote_sep: StemSeparator | None = None
    if remote_url and (remote_enabled or backend_choice == "remote"):
        remote_model = (
            getattr(config, "external_audio_sep_model", None) or "bs-roformer-v1"
        )
        remote_sep = RemoteStemSeparator(
            str(remote_url), model=remote_model, project_id="ripweaver"
        )

    if backend_choice == "remote":
        if remote_sep is None:
            return None
        if fallback_local:
            local_fb = _build_local_separator(config, backend_choice="auto")
            if local_fb is not None:
                return FallbackStemSeparator(remote_sep, local_fb)
        return remote_sep

    if backend_choice in (
        "local_onnx_cpu",
        "local_directml",
        "local_cuda",
        "local_coreml",
        "local_demucs",
    ):
        return _build_local_separator(config, backend_choice=backend_choice)

    # "auto": prefer enabled remote RoFormer with local fallback, else local backend.
    local_sep = _build_local_separator(config, backend_choice="auto")
    if remote_sep is not None:
        if fallback_local and local_sep is not None:
            return FallbackStemSeparator(remote_sep, local_sep)
        return remote_sep
    return local_sep
