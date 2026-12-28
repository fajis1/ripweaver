"""Standalone multi-backend audio separator worker for isolated venv execution."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

DEFAULT_SEP_MODEL = "UVR-MDX-NET-Voc_FT.onnx"
_PROVIDER_ORDER = (
    ("cuda", "CUDAExecutionProvider"),
    ("directml", "DmlExecutionProvider"),
    ("coreml", "CoreMLExecutionProvider"),
    ("cpu", "CPUExecutionProvider"),
)


def _normalize_backend(raw: str) -> str:
    value = (raw or "auto").strip().lower()
    if value in ("auto", "cpu", "directml", "cuda", "coreml"):
        return value
    if value == "local_onnx_cpu":
        return "cpu"
    if value == "local_directml":
        return "directml"
    if value == "local_cuda":
        return "cuda"
    if value == "local_coreml":
        return "coreml"
    raise ValueError(f"Unsupported separator backend: {raw}")


_BACKEND_PROVIDER = {
    "directml": "DmlExecutionProvider",
    "cuda": "CUDAExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
}


def _resolve_providers(backend: str) -> tuple[str, list[str]]:
    import onnxruntime as ort

    available = set(ort.get_available_providers())
    if backend == "cpu":
        return "cpu", ["CPUExecutionProvider"]
    wanted = _BACKEND_PROVIDER.get(backend)
    if wanted is not None:
        if wanted in available:
            return backend, [wanted, "CPUExecutionProvider"]
        return "cpu", ["CPUExecutionProvider"]
    for key, provider in _PROVIDER_ORDER:
        if provider in available and key != "cpu":
            return key, [provider, "CPUExecutionProvider"]
    return "cpu", ["CPUExecutionProvider"]


def _configure_env(backend: str) -> None:
    if backend == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ.setdefault("ORT_LOGGING_LEVEL", "3")


def _build_separator(
    *,
    backend: str,
    model_filename: str,
    model_dir: Path,
    output_dir: Path,
):
    from audio_separator.separator import Separator

    resolved_backend, providers = _resolve_providers(backend)
    _configure_env(resolved_backend)
    model_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    params = set(inspect.signature(Separator.__init__).parameters)
    kwargs: dict = {
        "output_dir": str(output_dir),
        "output_format": "WAV",
    }
    if "model_file_dir" in params:
        kwargs["model_file_dir"] = str(model_dir)
    if "use_autocast" in params:
        # Strict fp32: never enable bf16/autocast (Pascal sm_60 lacks native bf16).
        kwargs["use_autocast"] = False
    if "use_directml" in params:
        kwargs["use_directml"] = resolved_backend == "directml"
    if "onnx_execution_provider" in params:
        kwargs["onnx_execution_provider"] = providers
    if "output_single_stem" in params:
        kwargs["output_single_stem"] = None
    if "sample_rate" in params:
        kwargs["sample_rate"] = 44100

    sep = Separator(**kwargs)
    sep.load_model(model_filename=model_filename)
    return sep, resolved_backend, providers


def _classify_stem_name(name: str) -> str | None:
    low = name.lower()
    # Check explicit parenthetical stem tags first so model names containing
    # "vocals" (e.g. vocals_mel_band_roformer) never shadow the true stem label.
    if "(instrumental)" in low or "(no_vocals)" in low or "(other)" in low:
        return "instrumental"
    if "(vocals)" in low or "(vocal)" in low:
        return "vocals"
    if "instrumental" in low or "no_vocals" in low:
        return "instrumental"
    if "vocal" in low:
        return "vocals"
    return None


def _pick_stems(out_files: list[str], output_dir: Path) -> tuple[Path, Path]:
    voc_path: Path | None = None
    inst_path: Path | None = None
    for raw in out_files:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = output_dir / candidate
        label = _classify_stem_name(candidate.name)
        if label == "vocals":
            voc_path = candidate
        elif label == "instrumental":
            inst_path = candidate
    if voc_path is None or inst_path is None:
        raise RuntimeError("audio-separator did not emit vocals and instrumental stems")
    return voc_path, inst_path


def _match_channels(data, target_channels: int):
    import numpy as np

    arr = np.asarray(data, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    if not np.all(np.isfinite(arr)):
        raise RuntimeError("Separator produced non-finite samples")
    if arr.shape[1] == target_channels:
        return arr
    if arr.shape[1] == 2 and target_channels == 1:
        return np.mean(arr, axis=1, keepdims=True, dtype=np.float32)
    if arr.shape[1] == 1 and target_channels == 2:
        return np.repeat(arr, 2, axis=1)
    raise RuntimeError(
        f"Unexpected output channels ({arr.shape[1]} vs input {target_channels})"
    )


def _cmd_check(backend: str) -> int:
    import numpy  # noqa: F401
    import onnxruntime as ort
    import soundfile  # noqa: F401
    from audio_separator.separator import Separator  # noqa: F401

    resolved_backend, providers = _resolve_providers(backend)
    payload = {
        "ok": True,
        "backend": resolved_backend,
        "providers": providers,
        "available_providers": list(ort.get_available_providers()),
        "python": sys.executable,
    }
    print(json.dumps(payload))
    return 0


def _cmd_prefetch(backend: str, model_filename: str, model_dir: Path) -> int:
    with TemporaryDirectory(prefix="rw-sep-prefetch-") as tmp:
        _, resolved_backend, providers = _build_separator(
            backend=backend,
            model_filename=model_filename,
            model_dir=model_dir,
            output_dir=Path(tmp),
        )
    print(
        json.dumps({
            "ok": True,
            "backend": resolved_backend,
            "providers": providers,
            "model": model_filename,
            "model_dir": str(model_dir),
        })
    )
    return 0


def _cmd_batch(
    manifest_path: Path, backend: str, model_filename: str, model_dir: Path
) -> int:
    import soundfile as sf

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("Batch manifest must contain a non-empty 'items' list")

    with TemporaryDirectory(prefix="rw-sep-batch-") as tmp:
        tmp_dir = Path(tmp)
        sep, resolved_backend, providers = _build_separator(
            backend=backend,
            model_filename=model_filename,
            model_dir=model_dir,
            output_dir=tmp_dir,
        )
        completed: list[dict] = []
        for idx, entry in enumerate(items):
            in_path = Path(entry["input"])
            voc_out = Path(entry["vocals"])
            inst_out = Path(entry["instrumental"])
            info = sf.info(in_path)
            target_channels = int(info.channels)

            # Copy to a unique basename inside tmp_dir so outputs never collide
            # even when audio-separator ignores output_dir updates after load_model.
            staged_in = tmp_dir / f"c{idx:04d}.wav"
            if staged_in != in_path:
                import shutil

                shutil.copy2(in_path, staged_in)
            out_files = sep.separate(str(staged_in))
            voc_path, inst_path = _pick_stems(out_files, tmp_dir)

            voc, voc_sr = sf.read(voc_path, dtype="float32", always_2d=True)
            inst, inst_sr = sf.read(inst_path, dtype="float32", always_2d=True)
            voc_path.unlink(missing_ok=True)
            inst_path.unlink(missing_ok=True)
            staged_in.unlink(missing_ok=True)
            voc = _match_channels(voc, target_channels)
            inst = _match_channels(inst, target_channels)

            voc_out.parent.mkdir(parents=True, exist_ok=True)
            inst_out.parent.mkdir(parents=True, exist_ok=True)
            sf.write(voc_out, voc, int(voc_sr), format="WAV", subtype="FLOAT")
            sf.write(inst_out, inst, int(inst_sr), format="WAV", subtype="FLOAT")
            completed.append({
                "index": idx,
                "vocals_sr": int(voc_sr),
                "instrumental_sr": int(inst_sr),
                "channels": target_channels,
                "samples": int(voc.shape[0]),
            })
    print(
        json.dumps({
            "ok": True,
            "backend": resolved_backend,
            "providers": providers,
            "model": model_filename,
            "count": len(completed),
            "items": completed,
        })
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Isolated multi-backend vocal/instrumental separator worker."
    )
    parser.add_argument(
        "--backend",
        default="auto",
        help="auto, cpu, directml, cuda, or coreml",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_SEP_MODEL,
        help="audio-separator model filename (e.g. UVR-MDX-NET-Voc_FT.onnx)",
    )
    parser.add_argument(
        "--model-dir",
        type=Path,
        default=Path.cwd() / "models",
        help="Directory to cache downloaded separator weights",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--prefetch", action="store_true")
    mode.add_argument("--batch", type=Path)

    args = parser.parse_args(argv)
    try:
        backend = _normalize_backend(args.backend)
        if args.check:
            return _cmd_check(backend)
        if args.prefetch:
            return _cmd_prefetch(backend, args.model, args.model_dir)
        return _cmd_batch(args.batch, backend, args.model, args.model_dir)
    except Exception as exc:
        print(
            json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
