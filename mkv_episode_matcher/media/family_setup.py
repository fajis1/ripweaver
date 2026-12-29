"""Optional installation and discovery for the isolated Family timing runtime."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Literal

from mkv_episode_matcher.media.family_filter import FamilyFilterError
from mkv_episode_matcher.media.family_local_analysis import timing_command
from mkv_episode_matcher.media.family_timing_worker import CRISPER_REVISION
from mkv_episode_matcher.media.family_vision import LocalVision

SeparatorBackend = Literal["auto", "cpu", "directml", "cuda", "coreml"]
DEFAULT_SEP_MODEL = "UVR-MDX-NET-Voc_FT.onnx"
_SAFE_MODEL_FILE = re.compile(r"^[A-Za-z0-9._-]+$")
_PYTHON_NAMES = re.compile(r"^python(\d+(\.\d+)*)?(\.exe)?$", re.IGNORECASE)

SEPARATOR_PACKAGES: dict[SeparatorBackend, tuple[str, ...]] = {
    "auto": ("audio-separator[cpu]", "onnxruntime", "soundfile"),
    "cpu": ("audio-separator[cpu]", "onnxruntime", "soundfile"),
    "directml": ("audio-separator", "onnxruntime-directml", "soundfile"),
    "cuda": ("audio-separator[gpu]", "onnxruntime-gpu", "soundfile"),
    "coreml": ("audio-separator", "onnxruntime", "soundfile"),
}

TIMING_PACKAGES = (
    "crisperwhisper[transformers,align]==2.1.0",
    "transformers==5.24.1",
    "nyra-forced-aligner==0.2.5",
    "espeakng-loader==0.2.4",
    "soundfile==0.14.0",
)


def default_runtime() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "RipWeaver" / "family-timing"


def runtime_python(root: Path) -> Path:
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def detected_timing_tools() -> list[dict[str, str | None]]:
    results = []
    installed = runtime_python(default_runtime())
    if installed.is_file():
        results.append({
            "label": "RipWeaver timing runtime",
            "python": str(installed),
            "snapshot": None,
        })
    root = (
        Path.home() / "Documents" / "Citation Scripts" / "tools" / "rescript-alignment"
    )
    python = runtime_python(root / "crisper-test-env")
    snapshot = (
        root
        / "crisper-model-cache"
        / "hub"
        / "models--nyralabs--CrisperWhisper2.0_small"
        / "snapshots"
        / CRISPER_REVISION
    )
    if python.is_file() and (snapshot / "config.json").is_file():
        results.append({
            "label": "Existing ReScript timing tools",
            "python": str(python),
            "snapshot": str(snapshot),
        })
    return results


def tool_environment() -> dict[str, str]:
    allowed = {
        "systemroot",
        "windir",
        "path",
        "temp",
        "tmp",
        "tmpdir",
        "home",
        "userprofile",
        "localappdata",
        "appdata",
        "systemdrive",
        "programdata",
        "programfiles",
        "programfiles(x86)",
    }
    environment = {
        key: value for key, value in os.environ.items() if key.lower() in allowed
    }
    if os.name == "nt":
        # PyTorch asks getpass for a cache label. Without an account variable,
        # Python tries the Unix-only pwd module on Windows.
        environment["LOGNAME"] = "ripweaver"
    return environment


def _run(command: list[str], *, stage: str, timeout: int) -> None:
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env=tool_environment(),
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        raise FamilyFilterError(f"{stage} could not finish") from None
    if result.returncode:
        raise FamilyFilterError(f"{stage} failed (exit {result.returncode})")


def install_timing_runtime(target: Path) -> Path:
    uv = shutil.which("uv")
    if not uv:
        raise FamilyFilterError("Install uv first, then open a new terminal")
    if target.exists() or target.is_symlink() or not target.is_absolute():
        raise FamilyFilterError(
            "Choose a new absolute directory for the timing runtime"
        )
    # Atomically reserve the destination. Existing directories are never reused.
    target.mkdir(parents=True, exist_ok=False)
    _run(
        [uv, "--no-config", "venv", "--python", "3.12", str(target)],
        stage="Python environment creation",
        timeout=900,
    )
    python = runtime_python(target)
    _run(
        [
            uv,
            "--no-config",
            "pip",
            "install",
            "--python",
            str(python),
            "--default-index",
            "https://pypi.org/simple",
            *TIMING_PACKAGES,
        ],
        stage="CrisperWhisper and Nyra installation",
        timeout=1800,
    )
    _run(
        [*timing_command(python, None), "--prefetch"],
        stage="Timing model download",
        timeout=2700,
    )
    check_timing_runtime(python, None)
    return python


def check_timing_runtime(python: Path, snapshot: Path | None) -> None:
    _run(
        [*timing_command(python, snapshot), "--check"],
        stage="Offline timing setup check",
        timeout=20,
    )


def check_vision_runtime() -> None:
    with LocalVision() as vision:
        vision.check()


def default_separator_runtime() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "RipWeaver" / "family-audio-sep"


def default_separator_models_dir() -> Path:
    return default_separator_runtime() / "models"


def separator_worker_script() -> Path:
    return Path(__file__).with_name("family_sep_worker.py")


def separator_command(
    python: Path,
    *,
    backend: str = "auto",
    model_filename: str = DEFAULT_SEP_MODEL,
    model_dir: Path | None = None,
) -> list[str]:
    if (
        not python.is_absolute()
        or not python.is_file()
        or not _PYTHON_NAMES.fullmatch(python.name)
    ):
        raise FamilyFilterError(
            "Select the Python executable in the audio separator runtime"
        )
    if not _SAFE_MODEL_FILE.fullmatch(model_filename):
        raise FamilyFilterError("Invalid audio separator model filename")
    normalized = (backend or "auto").strip().lower()
    if normalized not in (
        "auto",
        "cpu",
        "directml",
        "cuda",
        "coreml",
        "local_onnx_cpu",
        "local_directml",
        "local_cuda",
        "local_coreml",
    ):
        raise FamilyFilterError(f"Unsupported audio separator backend: {backend}")
    worker = separator_worker_script()
    if not worker.is_file():
        raise FamilyFilterError("Audio separator worker script is missing")
    target_models = (
        model_dir if model_dir is not None else default_separator_models_dir()
    )
    return [
        str(python),
        str(worker),
        "--backend",
        normalized,
        "--model",
        model_filename,
        "--model-dir",
        str(target_models),
    ]


def detected_separator_tools() -> list[dict[str, str | None]]:
    results: list[dict[str, str | None]] = []
    installed = runtime_python(default_separator_runtime())
    if installed.is_file():
        results.append({
            "label": "RipWeaver audio separator runtime",
            "python": str(installed),
            "model_dir": str(default_separator_models_dir()),
        })
    return results


def install_separator_runtime(
    target: Path,
    *,
    backend: SeparatorBackend = "cpu",
    model_filename: str = DEFAULT_SEP_MODEL,
    model_dir: Path | None = None,
    python_version: str = "3.12",
) -> Path:
    uv = shutil.which("uv")
    if not uv:
        raise FamilyFilterError("Install uv first, then open a new terminal")
    if target.exists() or target.is_symlink() or not target.is_absolute():
        raise FamilyFilterError(
            "Choose a new absolute directory for the audio separator runtime"
        )
    if backend not in SEPARATOR_PACKAGES:
        raise FamilyFilterError(f"Unsupported separator backend: {backend}")
    if not _SAFE_MODEL_FILE.fullmatch(model_filename):
        raise FamilyFilterError("Invalid audio separator model filename")
    # Atomically reserve the destination. Existing directories are never reused.
    target.mkdir(parents=True, exist_ok=False)
    _run(
        [uv, "--no-config", "venv", "--python", python_version, str(target)],
        stage="Separator Python environment creation",
        timeout=900,
    )
    python = runtime_python(target)
    _run(
        [
            uv,
            "--no-config",
            "pip",
            "install",
            "--python",
            str(python),
            "--default-index",
            "https://pypi.org/simple",
            *SEPARATOR_PACKAGES[backend],
        ],
        stage=f"Audio separator ({backend}) installation",
        timeout=1800,
    )
    models_root = model_dir if model_dir is not None else target / "models"
    models_root.mkdir(parents=True, exist_ok=True)
    _run(
        [
            *separator_command(
                python,
                backend=backend,
                model_filename=model_filename,
                model_dir=models_root,
            ),
            "--prefetch",
        ],
        stage="Audio separator model download",
        timeout=1800,
    )
    check_separator_runtime(python, backend=backend)
    return python


def check_separator_runtime(python: Path, *, backend: str = "auto") -> None:
    _run(
        [*separator_command(python, backend=backend), "--check"],
        stage="Offline audio separator setup check",
        timeout=30,
    )


VISION_SCOUT_PACKAGES = ("nudenet", "onnxruntime")


def default_vision_scout_runtime() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "RipWeaver" / "family-vision-scout"


def vision_scout_worker_script() -> Path:
    return Path(__file__).with_name("family_scout_worker.py")


def detected_vision_scout_tools() -> list[dict[str, str]]:
    installed = runtime_python(default_vision_scout_runtime())
    if installed.is_file():
        return [
            {
                "label": "RipWeaver Local Vision Scout (NudeNet CPU)",
                "python": str(installed),
            }
        ]
    return []


def check_vision_scout_runtime(python: Path) -> None:
    if (
        not python.is_absolute()
        or not python.is_file()
        or not _PYTHON_NAMES.fullmatch(python.name)
    ):
        raise FamilyFilterError(
            "Select the Python executable in the Vision Scout runtime"
        )
    worker = vision_scout_worker_script()
    if not worker.is_file():
        raise FamilyFilterError("Vision Scout worker script is missing")
    _run(
        [str(python), "-I", "-X", "utf8", "-B", str(worker), "--check"],
        stage="Local Vision Scout runtime check",
        timeout=60,
    )


def install_vision_scout_runtime(target: Path, *, python_version: str = "3.12") -> Path:
    uv = shutil.which("uv")
    if not uv:
        raise FamilyFilterError("Install uv first, then open a new terminal")
    if target.exists() or target.is_symlink() or not target.is_absolute():
        raise FamilyFilterError(
            "Choose a new absolute directory for the Vision Scout runtime"
        )
    worker = vision_scout_worker_script()
    if not worker.is_file():
        raise FamilyFilterError("Vision Scout worker script is missing")
    target.mkdir(parents=True, exist_ok=False)
    _run(
        [uv, "--no-config", "venv", "--python", python_version, str(target)],
        stage="Vision Scout Python environment creation",
        timeout=600,
    )
    python = runtime_python(target)
    _run(
        [
            uv,
            "--no-config",
            "pip",
            "install",
            "--python",
            str(python),
            "--default-index",
            "https://pypi.org/simple",
            *VISION_SCOUT_PACKAGES,
        ],
        stage="Local Vision Scout (NudeNet CPU) installation",
        timeout=900,
    )
    _run(
        [str(python), "-I", "-X", "utf8", "-B", str(worker), "--prefetch"],
        stage="Local Vision Scout model download",
        timeout=600,
    )
    check_vision_scout_runtime(python)
    return python


SpeechReplaceBackend = Literal["cpu", "cuda"]
SPEECH_REPLACE_PACKAGES: dict[SpeechReplaceBackend, tuple[str, ...]] = {
    "cpu": ("torch", "torchaudio", "f5-tts", "soundfile"),
    "cuda": (
        "--extra-index-url",
        "https://download.pytorch.org/whl/cu124",
        "torch==2.5.1+cu124",
        "torchaudio==2.5.1+cu124",
        "f5-tts",
        "soundfile",
    ),
}


def default_speech_replace_runtime() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "RipWeaver" / "family-speech-replace"


def speech_replace_worker_script() -> Path:
    return Path(__file__).with_name("family_speech_replace_worker.py")


def detected_speech_replace_tools() -> list[dict[str, str]]:
    installed = runtime_python(default_speech_replace_runtime())
    if installed.is_file():
        return [
            {
                "label": "RipWeaver Local Word Replace (F5-TTS fp32)",
                "python": str(installed),
            }
        ]
    return []


def check_speech_replace_runtime(python: Path) -> None:
    if (
        not python.is_absolute()
        or not python.is_file()
        or not _PYTHON_NAMES.fullmatch(python.name)
    ):
        raise FamilyFilterError(
            "Select the Python executable in the Speech Replace runtime"
        )
    worker = speech_replace_worker_script()
    if not worker.is_file():
        raise FamilyFilterError("Speech Replace worker script is missing")
    _run(
        [str(python), "-I", "-X", "utf8", "-B", str(worker), "--check"],
        stage="Local Speech Replace runtime check",
        timeout=90,
    )


def install_speech_replace_runtime(
    target: Path,
    *,
    backend: SpeechReplaceBackend = "cpu",
    python_version: str = "3.11",
) -> Path:
    uv = shutil.which("uv")
    if not uv:
        raise FamilyFilterError("Install uv first, then open a new terminal")
    if target.exists() or target.is_symlink() or not target.is_absolute():
        raise FamilyFilterError(
            "Choose a new absolute directory for the Speech Replace runtime"
        )
    if backend not in SPEECH_REPLACE_PACKAGES:
        raise FamilyFilterError(f"Unsupported Speech Replace backend: {backend}")
    worker = speech_replace_worker_script()
    if not worker.is_file():
        raise FamilyFilterError("Speech Replace worker script is missing")
    target.mkdir(parents=True, exist_ok=False)
    _run(
        [uv, "--no-config", "venv", "--python", python_version, str(target)],
        stage="Speech Replace Python environment creation",
        timeout=900,
    )
    python = runtime_python(target)
    _run(
        [
            uv,
            "--no-config",
            "pip",
            "install",
            "--python",
            str(python),
            "--default-index",
            "https://pypi.org/simple",
            *SPEECH_REPLACE_PACKAGES[backend],
        ],
        stage=f"Local Speech Replace ({backend}) installation",
        timeout=1800,
    )
    _run(
        [str(python), "-I", "-X", "utf8", "-B", str(worker), "--prefetch"],
        stage="Local Speech Replace model download",
        timeout=1800,
    )
    check_speech_replace_runtime(python)
    return python
