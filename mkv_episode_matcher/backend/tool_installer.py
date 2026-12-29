"""Allowlisted, explicit-confirmation external tool and Family runtime installer."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mkv_episode_matcher.media.family_filter import FamilyFilterError
from mkv_episode_matcher.media.family_setup import (
    check_separator_runtime,
    check_speech_replace_runtime,
    check_timing_runtime,
    check_vision_scout_runtime,
    default_runtime,
    default_separator_runtime,
    default_speech_replace_runtime,
    default_vision_scout_runtime,
    detected_separator_tools,
    detected_speech_replace_tools,
    detected_timing_tools,
    detected_vision_scout_tools,
    install_separator_runtime,
    install_speech_replace_runtime,
    install_timing_runtime,
    install_vision_scout_runtime,
    runtime_python,
    tool_environment,
)
from mkv_episode_matcher.media.family_vision import VISION_MODEL

WINGET_ALREADY_INSTALLED_CODES = frozenset({0, -1978335189})


class ToolInstallError(ValueError):
    """Raised when an install request is invalid or refused."""


class ToolInstallBusyError(RuntimeError):
    """Raised when another installation job is already active."""


@dataclass(frozen=True)
class ToolInstallSpec:
    tool_id: str
    label: str
    kind: Literal["winget", "family", "bundle"]
    required: bool
    description: str
    winget_id: str | None = None
    apt_command: str | None = None
    brew_command: str | None = None
    official_url: str | None = None
    config_field: str | None = None
    separator_backend: Literal["cpu", "directml", "cuda", "coreml"] | None = None

    @property
    def winget_command(self) -> str | None:
        if not self.winget_id:
            return None
        return f"winget install --exact --id {self.winget_id} --source winget"


TOOL_CATALOG: tuple[ToolInstallSpec, ...] = (
    ToolInstallSpec(
        tool_id="ffmpeg",
        label="FFmpeg & FFprobe",
        kind="winget",
        required=True,
        description="Audio extraction, preview clips, and vocal-stem remixing.",
        winget_id="Gyan.FFmpeg",
        apt_command="sudo apt install -y ffmpeg",
        brew_command="brew install ffmpeg",
        official_url="https://ffmpeg.org/download.html",
        config_field="ffmpeg_path",
    ),
    ToolInstallSpec(
        tool_id="handbrake",
        label="HandBrakeCLI",
        kind="winget",
        required=True,
        description="Hardware/CPU video transcoding for movies and TV episodes.",
        winget_id="HandBrake.HandBrake.CLI",
        apt_command="sudo apt install -y handbrake-cli",
        brew_command="brew install handbrake",
        official_url="https://handbrake.fr/downloads2.php",
        config_field="handbrake_path",
    ),
    ToolInstallSpec(
        tool_id="makemkv",
        label="MakeMKV",
        kind="winget",
        required=True,
        description="Optical disc inventory and lossless MKV ripping.",
        winget_id="GuinpinSoft.MakeMKV",
        brew_command="brew install --cask makemkv",
        official_url="https://www.makemkv.com/",
        config_field="makemkv_path",
    ),
    ToolInstallSpec(
        tool_id="tesseract",
        label="Tesseract OCR",
        kind="winget",
        required=False,
        description="Optional OCR for disc bonus-feature identification.",
        winget_id="UB-Mannheim.TesseractOCR",
        apt_command="sudo apt install -y tesseract-ocr",
        brew_command="brew install tesseract",
        official_url="https://github.com/tesseract-ocr/tesseract",
        config_field="tesseract_path",
    ),
    ToolInstallSpec(
        tool_id="mkvtoolnix",
        label="MKVToolNix (mkvmerge)",
        kind="winget",
        required=False,
        description="Optional lossless joining for 2-disc movies (keeps TrueHD/DTS-HD/PGS/chapters).",
        winget_id="MoritzBunkus.MKVToolNix",
        apt_command="sudo apt install -y mkvtoolnix",
        brew_command="brew install mkvtoolnix",
        official_url="https://mkvtoolnix.download/",
        config_field="mkvmerge_path",
    ),
    ToolInstallSpec(
        tool_id="uv",
        label="uv (Python runtime manager)",
        kind="winget",
        required=False,
        description="Required only to install optional local Family Planning runtimes.",
        winget_id="astral-sh.uv",
        brew_command="brew install uv",
        official_url="https://docs.astral.sh/uv/getting-started/installation/",
    ),
    ToolInstallSpec(
        tool_id="ollama",
        label="Ollama (local vision AI)",
        kind="winget",
        required=False,
        description="Optional local vision server for Family Planning scene detection.",
        winget_id="Ollama.Ollama",
        brew_command="brew install ollama",
        official_url="https://ollama.com/download",
    ),
    ToolInstallSpec(
        tool_id="family_timing",
        label="CrisperWhisper + Nyra Timing Runtime",
        kind="family",
        required=False,
        description="Isolated Python environment for verbatim dialogue & word timing.",
    ),
    ToolInstallSpec(
        tool_id="ollama_vision_4b",
        label="Qwen3-VL 4B Vision Model (Ollama)",
        kind="family",
        required=False,
        description="Downloads qwen3-vl:4b-instruct into local Ollama.",
    ),
    ToolInstallSpec(
        tool_id="family_sep_cpu",
        label="Vocal-Stem Separator (ONNX CPU)",
        kind="family",
        required=False,
        description="Universal CPU vocal/instrumental separation (no GPU needed).",
        separator_backend="cpu",
    ),
    ToolInstallSpec(
        tool_id="family_sep_directml",
        label="Vocal-Stem Separator (Windows AMD/Intel DirectML)",
        kind="family",
        required=False,
        description="GPU-accelerated ONNX separation for Windows AMD and Intel GPUs.",
        separator_backend="directml",
    ),
    ToolInstallSpec(
        tool_id="family_sep_cuda",
        label="Vocal-Stem Separator (NVIDIA CUDA fp32)",
        kind="family",
        required=False,
        description="Strict fp32 CUDA separation for NVIDIA GPUs (no bf16).",
        separator_backend="cuda",
    ),
    ToolInstallSpec(
        tool_id="family_vision_scout_cpu",
        label="Local Vision Scout (NudeNet ONNX CPU)",
        kind="family",
        required=False,
        description="Lightweight CPU pre-filter (~25 MB) that flags explicit/revealing frames before Qwen Vision.",
        official_url="https://github.com/notAI-tech/NudeNet",
    ),
    ToolInstallSpec(
        tool_id="family_speech_replace_cpu",
        label="Local Word Replace (F5-TTS CPU)",
        kind="family",
        required=False,
        description="Isolated CPU F5-TTS word replacement (~15–45s per replaced word).",
    ),
    ToolInstallSpec(
        tool_id="family_speech_replace_cuda",
        label="Local Word Replace (F5-TTS NVIDIA CUDA fp32)",
        kind="family",
        required=False,
        description="Isolated strict-fp32 CUDA F5-TTS word replacement (~1–3s/word, no bf16).",
    ),
    ToolInstallSpec(
        tool_id="core_bundle",
        label="All Missing Core Tools (FFmpeg, HandBrakeCLI, MakeMKV)",
        kind="bundle",
        required=True,
        description="Installs every missing required tool sequentially via winget.",
    ),
)

_SPEC_BY_ID = {spec.tool_id: spec for spec in TOOL_CATALOG}


def winget_links_dir() -> Path | None:
    if os.name != "nt":
        return None
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        return None
    candidate = Path(local_app) / "Microsoft" / "WinGet" / "Links"
    return candidate if candidate.is_dir() else None


def find_winget_link(names: tuple[str, ...]) -> str | None:
    links = winget_links_dir()
    if links is None:
        return None
    for name in names:
        candidate = links / name
        try:
            if candidate.is_file():
                return str(candidate.absolute())
        except OSError:
            continue
    return None


def _find_uv_path() -> str | None:
    found = shutil.which("uv") or find_winget_link(("uv.exe", "uv"))
    if found:
        return found
    candidates: list[Path] = [Path.home() / ".local" / "bin" / "uv.exe"]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        py_root = Path(local_app) / "Programs" / "Python"
        if py_root.is_dir():
            for child in sorted(py_root.iterdir(), reverse=True):
                candidates.append(child / "Scripts" / "uv.exe")
    for path in candidates:
        if path.is_file():
            return str(path.resolve())
    return None


def _find_ollama_path() -> str | None:
    found = shutil.which("ollama") or find_winget_link(("ollama.exe", "ollama"))
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def detect_system_extras() -> dict[str, str | None]:
    return {
        "uv": _find_uv_path(),
        "ollama": _find_ollama_path(),
    }


def _winget_args(winget_exe: str, winget_id: str) -> list[str]:
    return [
        winget_exe,
        "install",
        "--exact",
        "--id",
        winget_id,
        "--source",
        "winget",
        "--accept-package-agreements",
        "--accept-source-agreements",
    ]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_subprocess_runner(command: list[str], *, timeout: int = 900) -> int:
    proc = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        env=tool_environment(),
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return int(proc.returncode)


class ToolInstallManager:
    """Single-flight background installer for allowlisted tools and runtimes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status: dict[str, Any] = {
            "status": "idle",
            "tool_id": None,
            "label": None,
            "message": None,
            "installed_path": None,
            "updated_at": None,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _set_status(
        self,
        *,
        status: str,
        tool_id: str | None,
        label: str | None,
        message: str | None,
        installed_path: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._status = {
                "status": status,
                "tool_id": tool_id,
                "label": label,
                "message": message,
                "installed_path": installed_path,
                "updated_at": _utc_now(),
            }
            return dict(self._status)

    def get_catalog(self, discovered_tools: dict[str, str | None]) -> dict[str, Any]:
        extras = detect_system_extras()
        winget_exe = shutil.which("winget") if sys.platform == "win32" else None
        timing_found = bool(detected_timing_tools())
        sep_found = bool(detected_separator_tools())
        items: list[dict[str, Any]] = []
        for spec in TOOL_CATALOG:
            if spec.kind != "winget":
                continue
            if spec.config_field:
                path = discovered_tools.get(spec.config_field)
            else:
                path = extras.get(spec.tool_id)
            items.append({
                "tool_id": spec.tool_id,
                "label": spec.label,
                "required": spec.required,
                "description": spec.description,
                "installed": bool(path),
                "path": path,
                "winget_id": spec.winget_id,
                "winget_command": spec.winget_command,
                "apt_command": spec.apt_command,
                "brew_command": spec.brew_command,
                "official_url": spec.official_url,
            })
        return {
            "platform": sys.platform,
            "winget_available": bool(winget_exe),
            "missing_core_count": sum(
                1 for item in items if item["required"] and not item["installed"]
            ),
            "tools": items,
            "family_runtimes": {
                "timing_installed": timing_found,
                "separator_installed": sep_found,
                "vision_scout_installed": bool(detected_vision_scout_tools()),
                "speech_replace_installed": bool(detected_speech_replace_tools()),
                "uv_installed": bool(extras.get("uv")),
                "ollama_installed": bool(extras.get("ollama")),
            },
            "install_status": self.get_status(),
        }

    def start_install(
        self,
        tool_id: str,
        *,
        confirm_install: bool,
        runner: Callable[..., int] | None = None,
        background: bool = True,
    ) -> dict[str, Any]:
        if confirm_install is not True:
            raise ToolInstallError(
                "Explicit confirmation is required before installing external software."
            )
        spec = _SPEC_BY_ID.get(tool_id)
        if spec is None:
            raise ToolInstallError(f"Unsupported tool id: {tool_id}")
        with self._lock:
            if self._status.get("status") == "running":
                raise ToolInstallBusyError(
                    "Another installation is already running. Wait for it to finish."
                )
            self._status = {
                "status": "running",
                "tool_id": spec.tool_id,
                "label": spec.label,
                "message": f"Installing {spec.label}…",
                "installed_path": None,
                "updated_at": _utc_now(),
            }
            snapshot = dict(self._status)

        def _worker() -> None:
            self._execute_install(spec, runner or _default_subprocess_runner)

        if background:
            threading.Thread(
                target=_worker, name=f"tool-install-{spec.tool_id}", daemon=True
            ).start()
            return snapshot
        _worker()
        return self.get_status()

    def _execute_install(
        self, spec: ToolInstallSpec, runner: Callable[..., int]
    ) -> None:
        try:
            if spec.kind == "winget":
                self._run_winget_install(spec, runner)
            elif spec.kind == "bundle":
                self._run_core_bundle_install(spec, runner)
            else:
                self._run_family_install(spec, runner)
        except (FamilyFilterError, OSError, subprocess.TimeoutExpired) as exc:
            detail = (
                str(exc)
                if isinstance(exc, FamilyFilterError)
                else f"Installation failed ({type(exc).__name__})."
            )
            self._set_status(
                status="failed",
                tool_id=spec.tool_id,
                label=spec.label,
                message=detail,
            )

    def _run_core_bundle_install(
        self, spec: ToolInstallSpec, runner: Callable[..., int]
    ) -> None:
        if sys.platform != "win32":
            raise FamilyFilterError(
                "Automated winget install is only available on Windows."
            )
        winget_exe = shutil.which("winget")
        if not winget_exe:
            raise FamilyFilterError(
                "Windows Package Manager (winget) was not found. Use the official download links."
            )
        core_ids = ("ffmpeg", "handbrake", "makemkv")
        total = len(core_ids)
        for idx, child_id in enumerate(core_ids, start=1):
            child = _SPEC_BY_ID[child_id]
            assert child.winget_id is not None
            self._set_status(
                status="running",
                tool_id=spec.tool_id,
                label=spec.label,
                message=f"Installing {idx}/{total}: {child.label}…",
            )
            rc = runner(_winget_args(winget_exe, child.winget_id), timeout=900)
            if rc not in WINGET_ALREADY_INSTALLED_CODES:
                raise FamilyFilterError(
                    f"winget exited with code {rc} while installing {child.label}."
                )
        self._set_status(
            status="completed",
            tool_id=spec.tool_id,
            label=spec.label,
            message="All core tools (FFmpeg, HandBrakeCLI, MakeMKV) installed. Refreshing detected tools…",
        )

    def _run_winget_install(
        self, spec: ToolInstallSpec, runner: Callable[..., int]
    ) -> None:
        if sys.platform != "win32":
            raise FamilyFilterError(
                "Automated winget install is only available on Windows."
            )
        winget_exe = shutil.which("winget")
        if not winget_exe:
            raise FamilyFilterError(
                "Windows Package Manager (winget) was not found. Use the official download link."
            )
        assert spec.winget_id is not None
        rc = runner(_winget_args(winget_exe, spec.winget_id), timeout=900)
        if rc not in WINGET_ALREADY_INSTALLED_CODES:
            raise FamilyFilterError(
                f"winget exited with code {rc} while installing {spec.label}."
            )
        note = (
            f"{spec.label} is already installed and up to date."
            if rc == -1978335189
            else f"{spec.label} installed. Refreshing detected tools…"
        )
        self._set_status(
            status="completed",
            tool_id=spec.tool_id,
            label=spec.label,
            message=note,
        )

    def _run_family_install(
        self, spec: ToolInstallSpec, runner: Callable[..., int]
    ) -> None:
        if spec.tool_id == "ollama_vision_4b":
            ollama_exe = _find_ollama_path()
            if not ollama_exe:
                raise FamilyFilterError(
                    "Install Ollama first before pulling the vision model."
                )
            rc = runner([ollama_exe, "pull", VISION_MODEL], timeout=1800)
            if rc != 0:
                raise FamilyFilterError(
                    f"Ollama pull exited with code {rc}. Make sure Ollama is running."
                )
            self._set_status(
                status="completed",
                tool_id=spec.tool_id,
                label=spec.label,
                message=f"Pulled {VISION_MODEL} into local Ollama.",
            )
            return
        if spec.tool_id == "family_timing":
            target = default_runtime()
            existing = runtime_python(target)
            if existing.is_file():
                check_timing_runtime(existing, None)
                self._set_status(
                    status="completed",
                    tool_id=spec.tool_id,
                    label=spec.label,
                    message="Timing runtime is already installed.",
                    installed_path=str(existing),
                )
                return
            python_path = install_timing_runtime(target)
            self._set_status(
                status="completed",
                tool_id=spec.tool_id,
                label=spec.label,
                message="CrisperWhisper + Nyra timing runtime installed.",
                installed_path=str(python_path),
            )
            return
        if spec.separator_backend is not None:
            target = default_separator_runtime()
            existing = runtime_python(target)
            if existing.is_file():
                check_separator_runtime(existing, backend=spec.separator_backend)
                self._set_status(
                    status="completed",
                    tool_id=spec.tool_id,
                    label=spec.label,
                    message="Vocal-stem separator runtime is already installed.",
                    installed_path=str(existing),
                )
                return
            python_path = install_separator_runtime(
                target, backend=spec.separator_backend
            )
            self._set_status(
                status="completed",
                tool_id=spec.tool_id,
                label=spec.label,
                message=f"Vocal-stem separator ({spec.separator_backend}) installed.",
                installed_path=str(python_path),
            )
            return
        if spec.tool_id == "family_vision_scout_cpu":
            self._install_vision_scout(spec)
            return
        if spec.tool_id in {"family_speech_replace_cpu", "family_speech_replace_cuda"}:
            self._install_speech_replace(spec)
            return
        raise FamilyFilterError(f"Unsupported Family runtime tool: {spec.tool_id}")

    def _install_vision_scout(self, spec: ToolInstallSpec) -> None:
        target = default_vision_scout_runtime()
        existing = runtime_python(target)
        if existing.is_file():
            check_vision_scout_runtime(existing)
            self._set_status(
                status="completed",
                tool_id=spec.tool_id,
                label=spec.label,
                message="Local Vision Scout (NudeNet CPU) runtime is already installed.",
                installed_path=str(existing),
            )
            return
        python_path = install_vision_scout_runtime(target)
        self._set_status(
            status="completed",
            tool_id=spec.tool_id,
            label=spec.label,
            message="Local Vision Scout (NudeNet ONNX CPU) installed.",
            installed_path=str(python_path),
        )

    def _install_speech_replace(self, spec: ToolInstallSpec) -> None:
        backend = "cuda" if spec.tool_id.endswith("_cuda") else "cpu"
        target = default_speech_replace_runtime()
        existing = runtime_python(target)
        if existing.is_file():
            check_speech_replace_runtime(existing)
            self._set_status(
                status="completed",
                tool_id=spec.tool_id,
                label=spec.label,
                message="Local Word Replace (F5-TTS) runtime is already installed.",
                installed_path=str(existing),
            )
            return
        python_path = install_speech_replace_runtime(target, backend=backend)
        self._set_status(
            status="completed",
            tool_id=spec.tool_id,
            label=spec.label,
            message=f"Local Word Replace (F5-TTS {backend}) installed.",
            installed_path=str(python_path),
        )


_INSTALL_MANAGER = ToolInstallManager()


def get_tool_install_manager() -> ToolInstallManager:
    return _INSTALL_MANAGER
