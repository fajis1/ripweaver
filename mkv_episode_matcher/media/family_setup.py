"""Optional installation and discovery for the isolated Family timing runtime."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from mkv_episode_matcher.media.family_filter import FamilyFilterError
from mkv_episode_matcher.media.family_local_analysis import timing_command
from mkv_episode_matcher.media.family_timing_worker import CRISPER_REVISION
from mkv_episode_matcher.media.family_vision import LocalVision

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
