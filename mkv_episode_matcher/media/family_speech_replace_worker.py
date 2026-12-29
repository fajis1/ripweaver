"""Standalone worker executed inside the isolated local F5-TTS runtime.

Strictly enforces float32 (no bfloat16 for Pascal/older GPUs) and never logs
transcripts, replacement words, or local filesystem paths.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _pick_device() -> str:
    import torch

    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = False
        if hasattr(torch.backends.cuda.matmul, "allow_bf16_reduced_precision_reduction"):
            torch.backends.cuda.matmul.allow_bf16_reduced_precision_reduction = False
        return "cuda"
    mps = getattr(torch.backends, "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return "cpu"


def _load_f5_fp32(device: str):
    from f5_tts.api import F5TTS

    tts = F5TTS(device=device)
    if hasattr(tts, "ema_model") and tts.ema_model is not None:
        tts.ema_model.float()
    return tts


def _trim_silence(audio, sample_rate: int, threshold_db: float = -45.0):
    import numpy as np

    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.shape[0] == 0:
        return arr
    thresh = 10.0 ** (threshold_db / 20.0)
    energy = np.max(np.abs(arr), axis=1)
    active = np.flatnonzero(energy >= thresh)
    if active.size == 0:
        return arr
    pad = max(0, round(0.015 * sample_rate))
    lo = max(0, int(active[0]) - pad)
    hi = min(arr.shape[0], int(active[-1]) + pad + 1)
    return np.ascontiguousarray(arr[lo:hi], dtype=np.float32)


def _run_replace_manifest(manifest_path: Path) -> dict[str, object]:
    import numpy as np
    import soundfile as sf

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ref_wav = Path(str(manifest["ref_wav"]))
    out_wav = Path(str(manifest["out_wav"]))
    ref_text = str(manifest.get("ref_text") or "").strip()
    replacement_text = str(manifest.get("replacement_text") or "").strip()
    mode = str(manifest.get("mode") or "inpaint").strip().lower()
    if not ref_wav.is_file() or not replacement_text:
        raise ValueError("Invalid replacement manifest inputs")

    device = _pick_device()
    tts = _load_f5_fp32(device)
    gen_text = (
        f"{ref_text} {replacement_text}".strip()
        if mode == "inpaint" and ref_text
        else replacement_text
    )
    wav, sr, _ = tts.infer(
        ref_file=str(ref_wav),
        ref_text=ref_text,
        gen_text=gen_text,
    )
    arr = _trim_silence(wav, int(sr))
    if not np.all(np.isfinite(arr)):
        raise ValueError("Synthesized audio contained non-finite samples")
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    if peak > 1.0:
        arr = (arr / peak).astype(np.float32)
    sf.write(out_wav, arr, int(sr), format="WAV", subtype="FLOAT")
    return {"ok": True, "sample_rate": int(sr), "samples": int(arr.shape[0])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--prefetch", action="store_true")
    parser.add_argument("--replace-manifest", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.check:
        import f5_tts  # noqa: F401
        import soundfile  # noqa: F401

        device = _pick_device()
        sys.stdout.write(json.dumps({"ok": True, "device": device, "fp32": True}) + "\n")
        return 0
    if args.prefetch:
        _load_f5_fp32(_pick_device())
        sys.stdout.write(json.dumps({"ok": True, "prefetched": True}) + "\n")
        return 0
    if args.replace_manifest is not None:
        result = _run_replace_manifest(args.replace_manifest)
        sys.stdout.write(json.dumps(result) + "\n")
        return 0
    parser.error("Specify --check, --prefetch, or --replace-manifest")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
