from pathlib import Path

from mkv_episode_matcher.backend.routers import system as system_router
from mkv_episode_matcher.backend.routers.system import (
    _find_executable,
    _find_portable_executable,
)
from mkv_episode_matcher.core.models import Config


def test_portable_tool_discovery_is_exact_and_depth_bounded(tmp_path):
    shallow = tmp_path / "bundle" / "release"
    shallow.mkdir(parents=True)
    executable = shallow / "HandBrakeCLI.exe"
    executable.write_bytes(b"synthetic")
    (shallow / "HandBrakeCLI.exe.txt").write_text("not executable", encoding="utf-8")

    assert _find_portable_executable("HandBrakeCLI.exe", (tmp_path,)) == str(
        executable.resolve()
    )

    too_deep = tmp_path / "one" / "two" / "three" / "four"
    too_deep.mkdir(parents=True)
    (too_deep / "other.exe").write_bytes(b"synthetic")
    assert _find_portable_executable("other.exe", (tmp_path,), max_depth=2) is None


def test_find_executable_preserves_winget_symlink(monkeypatch, tmp_path):
    winget_link = tmp_path / "WinGet" / "Links" / "ffmpeg.exe"
    winget_link.parent.mkdir(parents=True)
    winget_link.write_bytes(b"synthetic")
    versioned_target = tmp_path / "Packages" / "ffmpeg-9.1" / "bin" / "ffmpeg.exe"
    versioned_target.parent.mkdir(parents=True)
    versioned_target.write_bytes(b"synthetic")

    monkeypatch.setattr(system_router.shutil, "which", lambda _name: str(winget_link))
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == winget_link)
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: versioned_target if self == winget_link else self,
    )

    assert _find_executable(("ffmpeg.exe",)) == str(winget_link.absolute())


def test_find_executable_resolves_non_winget_binary(monkeypatch, tmp_path):
    normal_bin = tmp_path / "Tools" / "bin" / "ffmpeg.exe"
    normal_bin.parent.mkdir(parents=True)
    normal_bin.write_bytes(b"synthetic")
    real_target = tmp_path / "Tools" / "real" / "ffmpeg.exe"
    real_target.parent.mkdir(parents=True)
    real_target.write_bytes(b"synthetic")

    monkeypatch.setattr(system_router.shutil, "which", lambda _name: str(normal_bin))
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == normal_bin)
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: real_target if self == normal_bin else self,
    )

    assert _find_executable(("ffmpeg.exe",)) == str(real_target)


def test_catalogue_lookup_enabled_by_default_while_uploads_stay_opt_in():
    cfg = Config()
    assert cfg.ripweaver_catalogue_enabled is True
    assert cfg.ripweaver_catalogue_contributions_enabled is False
    assert cfg.ripweaver_family_plan_sharing_enabled is False
