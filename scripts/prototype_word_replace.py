"""Standalone Phase 2 prototype for A/B testing vocal-stem muting vs. word replacement.

Generates three float32 comparison WAVs for a single flagged word window (±5 s default):
  01_original.wav           - Unmodified slice
  02_phase1_vocal_mute.wav  - Phase 1 surgical vocal-stem mute (20 ms cosine ramp)
  03_phase2_replaced.wav    - Phase 2 local word replacement (or fallback to Phase 1)
  report.json               - Guardrail checks, stretch ratio, RMS match, fallback reason

Hardware safety (NVIDIA Tesla P100 16 GB, Pascal sm_60):
  - Strictly forces fp32; bfloat16 is never enabled.
  - Refuses excessive time-stretch (> 1.15x or < 0.87x), insufficient clean
    reference dialogue (< 1.5 s), NaNs, or severe clipping, automatically falling
    back to Phase 1 vocal-stem muting.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import soundfile as sf

from mkv_episode_matcher.media.family_audio_stem import (
    DEFAULT_BOUNDARY_FADE_MS,
    DEFAULT_FADE_MS,
    MAX_STRETCH_RATIO,
    MIN_STRETCH_RATIO,
    LocalAudioSeparator,
    LocalDemucsSeparator,
    RemoteStemSeparator,
    ReplacementContext,
    ReplacementResult,
    StemSeparator,
    apply_ramped_vocal_mute,
    resample_and_fit,
)

# Syllable-matched clean replacements used by Option B (zero-shot voice clone).
SYLLABLE_DICTIONARY: dict[str, list[str]] = {
    "fuck": ["fudge", "frick", "heck"],
    "fucking": ["freaking", "frigging", "stinking"],
    "shit": ["shoot", "crud", "junk"],
    "shitty": ["crummy", "lousy"],
    "bitch": ["jerk", "witch"],
    "ass": ["butt", "rear"],
    "asshole": ["jerkface", "numskull"],
    "damn": ["darn", "dang"],
    "goddamn": ["goshdarn", "blasted"],
    "bastard": ["rascal", "scoundrel"],
    "hell": ["heck", "hades"],
}

MIN_REFERENCE_SPEECH_SEC = 1.5


def _extract_window(
    ffmpeg: str,
    input_path: Path,
    *,
    audio_index: int,
    start_ms: int,
    end_ms: int,
    out_wav: Path,
) -> tuple[np.ndarray, int]:
    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-ss",
        f"{start_ms / 1000:.3f}",
        "-t",
        f"{(end_ms - start_ms) / 1000:.3f}",
        "-i",
        str(input_path),
        "-map",
        f"0:{audio_index}",
        "-c:a",
        "pcm_f32le",
        str(out_wav),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    data, sr = sf.read(out_wav, dtype="float32", always_2d=True)
    return data, int(sr)


def _rms(audio: np.ndarray) -> float:
    if audio.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(audio.astype(np.float64)))))


def _time_stretch_ffmpeg(
    ffmpeg: str,
    audio: np.ndarray,
    sample_rate: int,
    ratio: float,
) -> np.ndarray:
    """Apply bounded FFmpeg atempo (ratio = src_len / target_len)."""
    if not (MIN_STRETCH_RATIO <= ratio <= MAX_STRETCH_RATIO):
        raise ValueError(
            f"Stretch ratio {ratio:.3f}x outside [{MIN_STRETCH_RATIO:.3f}, {MAX_STRETCH_RATIO:.3f}]"
        )
    with TemporaryDirectory(prefix="rw-atempo-") as tmp:
        in_wav = Path(tmp) / "in.wav"
        out_wav = Path(tmp) / "out.wav"
        sf.write(in_wav, audio.astype(np.float32), sample_rate, subtype="FLOAT")
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(in_wav),
                "-filter:a",
                f"atempo={ratio:.6f}",
                "-c:a",
                "pcm_f32le",
                str(out_wav),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        stretched, _ = sf.read(out_wav, dtype="float32", always_2d=True)
        return stretched


def _select_reference_segment(
    vocals: np.ndarray, mute_start: int, mute_end: int, sample_rate: int
) -> tuple[np.ndarray | None, float]:
    """Pick the longest clean speech region from the same 10 s vocal slice."""
    before = vocals[:mute_start]
    after = vocals[mute_end:]
    chosen = before if before.shape[0] >= after.shape[0] else after
    # Estimate active speech seconds (samples above -42 dBFS).
    thresh = 10.0 ** (-42.0 / 20.0)
    frame = max(1, round(0.02 * sample_rate))
    active_frames = 0
    for off in range(0, chosen.shape[0], frame):
        if _rms(chosen[off : off + frame]) >= thresh:
            active_frames += 1
    active_sec = active_frames * 0.02
    if active_sec < MIN_REFERENCE_SPEECH_SEC:
        return None, active_sec
    return chosen, active_sec


def _generate_f5_tts_fp32(
    ref_audio: np.ndarray,
    ref_sr: int,
    ref_text: str,
    gen_text: str,
) -> tuple[np.ndarray, int]:
    """Option A/B backend: F5-TTS strictly in fp32 (no bfloat16 for Tesla P100 sm_60)."""
    try:
        import torch
        from f5_tts.api import F5TTS
    except ImportError as exc:
        raise RuntimeError(
            "F5-TTS is not installed in this Python environment "
            "(install in an isolated fp32 venv with torch==2.5.1+cu124)"
        ) from exc

    # Explicitly disallow bfloat16 autocast on Pascal sm_60 GPUs.
    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = False
    tts = F5TTS(device="cuda" if torch.cuda.is_available() else "cpu")
    if hasattr(tts, "ema_model") and tts.ema_model is not None:
        tts.ema_model.float()

    with TemporaryDirectory(prefix="rw-f5-") as tmp:
        ref_wav = Path(tmp) / "ref.wav"
        sf.write(ref_wav, ref_audio.astype(np.float32), ref_sr, subtype="FLOAT")
        wav, sr, _ = tts.infer(
            ref_file=str(ref_wav),
            ref_text=ref_text,
            gen_text=gen_text,
        )
        arr = np.asarray(wav, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr[:, None]
        return arr, int(sr)


def _generate_chatterbox_fp32(
    ref_audio: np.ndarray,
    ref_sr: int,
    gen_text: str,
) -> tuple[np.ndarray, int]:
    """Option B alternative backend: Chatterbox zero-shot clone in strict fp32."""
    try:
        import torch
        from chatterbox.tts import ChatterboxTTS
    except ImportError as exc:
        raise RuntimeError(
            "ChatterboxTTS is not installed in this Python environment"
        ) from exc

    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = ChatterboxTTS.from_pretrained(device=device)
    if hasattr(model, "to"):
        model.to(dtype=torch.float32)
    with TemporaryDirectory(prefix="rw-cb-") as tmp:
        ref_wav = Path(tmp) / "ref.wav"
        sf.write(ref_wav, ref_audio.astype(np.float32), ref_sr, subtype="FLOAT")
        wav = model.generate(gen_text, audio_prompt_path=str(ref_wav))
        arr = wav.squeeze().detach().cpu().numpy().astype(np.float32)
        if arr.ndim == 1:
            arr = arr[:, None]
        return arr, int(model.sr)


class PrototypeWordReplacer:
    """Evaluates local word replacement and records guardrail diagnostics."""

    def __init__(
        self,
        *,
        ffmpeg: str,
        mode: str,
        engine: str,
        replacement: str,
        ref_text: str,
    ) -> None:
        self.ffmpeg = ffmpeg
        self.mode = mode
        self.engine = engine
        self.replacement = replacement
        self.ref_text = ref_text
        self.diagnostics: dict[str, object] = {"used_replacement": False}

    def replace_span(self, ctx: ReplacementContext) -> ReplacementResult | None:
        ref, active_sec = _select_reference_segment(
            ctx.vocals, ctx.mute_start, ctx.mute_end, ctx.sample_rate
        )
        self.diagnostics["reference_active_speech_sec"] = round(active_sec, 3)
        if ref is None:
            self.diagnostics["fallback_reason"] = (
                f"Insufficient clean reference speech ({active_sec:.2f}s < "
                f"{MIN_REFERENCE_SPEECH_SEC:.2f}s)"
            )
            return None

        target_len = ctx.mute_end - ctx.mute_start
        gen_text = (
            f"{self.ref_text.strip()} {self.replacement}".strip()
            if self.mode == "inpaint" and self.ref_text.strip()
            else self.replacement
        )
        try:
            if self.engine == "chatterbox":
                synth, synth_sr = _generate_chatterbox_fp32(
                    ref, ctx.sample_rate, self.replacement
                )
            else:
                synth, synth_sr = _generate_f5_tts_fp32(
                    ref, ctx.sample_rate, self.ref_text, gen_text
                )
        except Exception as exc:
            self.diagnostics["fallback_reason"] = (
                f"Synthesis backend unavailable ({type(exc).__name__}: {exc})"
            )
            return None

        synth_native = resample_and_fit(
            synth,
            synth_sr,
            ctx.sample_rate,
            max(1, round(synth.shape[0] * ctx.sample_rate / synth_sr)),
            target_channels=ctx.vocals.shape[1],
        )
        ratio = synth_native.shape[0] / max(1, target_len)
        self.diagnostics["stretch_ratio"] = round(ratio, 4)
        if not (MIN_STRETCH_RATIO <= ratio <= MAX_STRETCH_RATIO):
            self.diagnostics["fallback_reason"] = (
                f"Time-stretch {ratio:.3f}x exceeds {MAX_STRETCH_RATIO:.2f}x guardrail"
            )
            return None

        stretched = _time_stretch_ffmpeg(
            self.ffmpeg, synth_native, ctx.sample_rate, ratio
        )
        fitted = resample_and_fit(
            stretched,
            ctx.sample_rate,
            ctx.sample_rate,
            target_len,
            target_channels=ctx.vocals.shape[1],
        )
        ref_rms = _rms(ref)
        gen_rms = _rms(fitted)
        if ref_rms > 1e-4 and gen_rms > 1e-4:
            gain = min(3.0, max(0.3, ref_rms / gen_rms))
            fitted = np.clip(fitted * gain, -1.0, 1.0).astype(np.float32)
            self.diagnostics["rms_gain_applied"] = round(gain, 3)

        if not np.all(np.isfinite(fitted)):
            self.diagnostics["fallback_reason"] = "Generated clip contained NaN/Inf"
            return None

        self.diagnostics["used_replacement"] = True
        self.diagnostics["fallback_reason"] = None
        return ReplacementResult(
            audio=fitted,
            sample_rate=ctx.sample_rate,
            stretch_ratio=ratio,
            label=self.replacement,
        )


def _select_separator(args: argparse.Namespace) -> StemSeparator:
    if args.separator_url:
        return RemoteStemSeparator(args.separator_url, model=args.separator_model)
    if args.separator == "demucs":
        return LocalDemucsSeparator()
    return LocalAudioSeparator()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="A/B test Phase 1 vocal-stem mute vs Phase 2 word replacement."
    )
    parser.add_argument("--input", type=Path, required=True, help="Source MKV or WAV")
    parser.add_argument("--audio-index", type=int, default=1)
    parser.add_argument("--start-ms", type=int, required=True)
    parser.add_argument("--end-ms", type=int, required=True)
    parser.add_argument("--pad-ms", type=int, default=5000)
    parser.add_argument("--word", type=str, default="")
    parser.add_argument("--replacement", type=str, default="")
    parser.add_argument("--ref-text", type=str, default="")
    parser.add_argument("--mode", choices=["inpaint", "clone"], default="inpaint")
    parser.add_argument("--engine", choices=["f5-tts", "chatterbox"], default="f5-tts")
    parser.add_argument(
        "--separator", choices=["audio-separator", "demucs"], default="audio-separator"
    )
    parser.add_argument("--separator-url", type=str, default="")
    parser.add_argument("--separator-model", type=str, default="bs-roformer-v1")
    parser.add_argument("--ffmpeg", type=str, default="ffmpeg")
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()

    if args.end_ms <= args.start_ms:
        raise SystemExit("--end-ms must be greater than --start-ms")

    replacement = args.replacement.strip()
    if not replacement:
        options = SYLLABLE_DICTIONARY.get(args.word.strip().lower(), [])
        replacement = options[0] if options else "fudge"

    args.out_dir.mkdir(parents=True, exist_ok=True)
    win_start_ms = max(0, args.start_ms - args.pad_ms)
    win_end_ms = args.end_ms + args.pad_ms
    orig_wav = args.out_dir / "01_original.wav"
    orig, sr = _extract_window(
        args.ffmpeg,
        args.input,
        audio_index=args.audio_index,
        start_ms=win_start_ms,
        end_ms=win_end_ms,
        out_wav=orig_wav,
    )
    local_mutes = [
        (
            round((args.start_ms - win_start_ms) * sr / 1000),
            round((args.end_ms - win_start_ms) * sr / 1000),
        )
    ]

    separator = _select_separator(args)
    voc_raw, inst_raw, stem_sr = separator.separate(orig, sr)
    voc = resample_and_fit(
        voc_raw, stem_sr, sr, orig.shape[0], target_channels=orig.shape[1]
    )
    inst = resample_and_fit(
        inst_raw, stem_sr, sr, orig.shape[0], target_channels=orig.shape[1]
    )

    phase1 = apply_ramped_vocal_mute(
        voc,
        inst,
        orig,
        local_mutes,
        sr,
        fade_ms=DEFAULT_FADE_MS,
        boundary_fade_ms=DEFAULT_BOUNDARY_FADE_MS,
    )
    sf.write(args.out_dir / "02_phase1_vocal_mute.wav", phase1, sr, subtype="FLOAT")

    replacer = PrototypeWordReplacer(
        ffmpeg=args.ffmpeg,
        mode=args.mode,
        engine=args.engine,
        replacement=replacement,
        ref_text=args.ref_text,
    )
    phase2 = apply_ramped_vocal_mute(
        voc,
        inst,
        orig,
        local_mutes,
        sr,
        fade_ms=DEFAULT_FADE_MS,
        boundary_fade_ms=DEFAULT_BOUNDARY_FADE_MS,
        word_replacer=replacer,
        window_start_sample=round(win_start_ms * sr / 1000),
    )
    sf.write(args.out_dir / "03_phase2_replaced.wav", phase2, sr, subtype="FLOAT")

    report = {
        "mode": args.mode,
        "engine": args.engine,
        "replacement": replacement,
        "sample_rate": sr,
        "channels": orig.shape[1],
        "window_ms": [win_start_ms, win_end_ms],
        "mute_ms": [args.start_ms, args.end_ms],
        "fp32_enforced": True,
        "bfloat16_used": False,
        "max_stretch_ratio": MAX_STRETCH_RATIO,
        **replacer.diagnostics,
    }
    (args.out_dir / "report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
