"""Unit tests for the guarded external tool and Family runtime installer."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from typer.testing import CliRunner

from mkv_episode_matcher.backend.routers import system as system_router
from mkv_episode_matcher.backend.tool_installer import (
    ToolInstallBusyError,
    ToolInstallError,
    ToolInstallManager,
)
from mkv_episode_matcher.cli import app as cli_app


def test_allowlist_and_confirmation_guardrails():
    mgr = ToolInstallManager()
    with pytest.raises(ToolInstallError, match="Explicit confirmation"):
        mgr.start_install("ffmpeg", confirm_install=False, background=False)
    with pytest.raises(ToolInstallError, match="Unsupported tool id"):
        mgr.start_install("arbitrary-pkg", confirm_install=True, background=False)


def test_winget_exact_args_and_already_installed_code(monkeypatch):
    mgr = ToolInstallManager()
    seen: list[tuple[list[str], int]] = []

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.tool_installer.shutil.which",
        lambda name: "C:/Windows/System32/winget.exe" if name == "winget" else None,
    )

    def fake_runner(cmd, timeout=900):
        seen.append((cmd, timeout))
        return 0

    result = mgr.start_install(
        "ffmpeg", confirm_install=True, runner=fake_runner, background=False
    )
    assert result["status"] == "completed"
    assert seen == [
        (
            [
                "C:/Windows/System32/winget.exe",
                "install",
                "--exact",
                "--id",
                "Gyan.FFmpeg",
                "--source",
                "winget",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            900,
        )
    ]

    already = mgr.start_install(
        "handbrake",
        confirm_install=True,
        runner=lambda *_a, **_kw: -1978335189,
        background=False,
    )
    assert already["status"] == "completed"
    assert "already installed" in already["message"].lower()


def test_concurrent_install_rejected_as_busy():
    mgr = ToolInstallManager()
    mgr._status = {
        "status": "running",
        "tool_id": "ffmpeg",
        "label": "FFmpeg & FFprobe",
        "message": "Installing…",
        "installed_path": None,
        "updated_at": None,
    }
    with pytest.raises(ToolInstallBusyError):
        mgr.start_install("makemkv", confirm_install=True, background=False)


def test_system_routes_catalog_install_and_status(monkeypatch):
    mgr = ToolInstallManager()
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.tool_installer.get_tool_install_manager",
        lambda: mgr,
    )
    monkeypatch.setattr(
        system_router,
        "discover_tools",
        lambda config=None: {
            "tools": {
                "ffmpeg_path": "C:/tools/ffmpeg.exe",
                "handbrake_path": None,
                "makemkv_path": None,
                "tesseract_path": None,
            }
        },
    )
    monkeypatch.setattr(
        "mkv_episode_matcher.core.config_manager.get_config_manager",
        lambda: SimpleNamespace(load=lambda: SimpleNamespace()),
    )

    catalog = system_router.get_tools_catalog()
    by_id = {row["tool_id"]: row for row in catalog["tools"]}
    assert by_id["ffmpeg"]["installed"] is True
    assert by_id["handbrake"]["installed"] is False

    with pytest.raises(HTTPException) as exc_info:
        system_router.start_tool_install(
            system_router.ToolInstallRequest(tool_id="ffmpeg", confirm_install=False)
        )
    assert exc_info.value.status_code == 400
    assert system_router.get_tool_install_status()["status"] == "idle"


def test_find_executable_checks_winget_links(tmp_path, monkeypatch):
    links_dir = tmp_path / "Microsoft" / "WinGet" / "Links"
    links_dir.mkdir(parents=True)
    fake_ffmpeg = links_dir / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr("mkv_episode_matcher.backend.tool_installer.os.name", "nt")
    monkeypatch.setattr(system_router.shutil, "which", lambda _name: None)

    found = system_router._find_executable(("ffmpeg.exe",))
    assert found is not None
    assert Path(found) == fake_ffmpeg


def test_cli_doctor_reports_status_without_installing(monkeypatch):
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.routers.system.discover_tools",
        lambda config=None: {
            "tools": {
                "ffmpeg_path": "C:/tools/ffmpeg.exe",
                "handbrake_path": None,
                "makemkv_path": None,
                "tesseract_path": None,
            }
        },
    )
    runner = CliRunner()
    res = runner.invoke(cli_app, ["doctor"])
    assert res.exit_code == 0, res.output
    assert "FFmpeg & FFprobe" in res.output
    assert "HandBrakeCLI" in res.output


def test_core_bundle_installs_all_three_sequentially(monkeypatch):
    mgr = ToolInstallManager()
    seen_ids: list[str] = []

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.tool_installer.shutil.which",
        lambda name: "C:/Windows/System32/winget.exe" if name == "winget" else None,
    )

    def fake_runner(cmd, timeout=900):
        idx = cmd.index("--id") + 1
        seen_ids.append(cmd[idx])
        return -1978335189 if cmd[idx] == "HandBrake.HandBrake.CLI" else 0

    result = mgr.start_install(
        "core_bundle", confirm_install=True, runner=fake_runner, background=False
    )
    assert result["status"] == "completed"
    assert seen_ids == [
        "Gyan.FFmpeg",
        "HandBrake.HandBrake.CLI",
        "GuinpinSoft.MakeMKV",
    ]
    catalog = mgr.get_catalog({
        "ffmpeg_path": "C:/tools/ffmpeg.exe",
        "handbrake_path": None,
        "makemkv_path": None,
        "tesseract_path": None,
    })
    assert catalog["missing_core_count"] == 2
    assert all(row["tool_id"] != "core_bundle" for row in catalog["tools"])
