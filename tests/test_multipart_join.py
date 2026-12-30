"""Unit and integration tests for multi-part movie inspection, preview, and join."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from mkv_episode_matcher.backend.routers.join import detect_suggested_pairs
from mkv_episode_matcher.media.multipart_join import (
    MultiPartJoinError,
    execute_multipart_join,
    probe_join_compatibility,
    render_seam_preview,
    render_seam_waveform,
)


def _make_mkv(
    ffmpeg: Path,
    dest: Path,
    *,
    width: int = 320,
    height: int = 180,
    dur_s: int = 6,
    freq: int = 440,
) -> None:
    subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate=24:duration={dur_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={dur_s}:sample_rate=48000",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "24",
            "-keyint_min",
            "24",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "2",
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )


def _find_mkvmerge() -> Path | None:
    raw = shutil.which("mkvmerge")
    if raw:
        return Path(raw)
    win_default = Path("C:/Program Files/MKVToolNix/mkvmerge.exe")
    return win_default if win_default.is_file() else None


def test_detect_suggested_pairs():
    files = [
        {"name": "LOTR_Extended_Disc_1.mkv", "path": "/rips/LOTR_Extended_Disc_1.mkv"},
        {"name": "LOTR_Extended_Disc_2.mkv", "path": "/rips/LOTR_Extended_Disc_2.mkv"},
        {"name": "Movie.Part.1.mkv", "path": "/rips/Movie.Part.1.mkv"},
        {"name": "Movie.Part.2.mkv", "path": "/rips/Movie.Part.2.mkv"},
        {"name": "Standalone.mkv", "path": "/rips/Standalone.mkv"},
    ]
    pairs = detect_suggested_pairs(files)
    assert len(pairs) == 2
    assert pairs[0]["part1_path"].endswith("Disc_1.mkv")
    assert pairs[0]["part2_path"].endswith("Disc_2.mkv")
    assert pairs[1]["part1_path"].endswith("Part.1.mkv")
    assert pairs[1]["part2_path"].endswith("Part.2.mkv")


def test_probe_preview_waveform_and_join_ffmpeg_and_mkvmerge(tmp_path):
    ff_raw = shutil.which("ffmpeg")
    fp_raw = shutil.which("ffprobe")
    if not ff_raw or not fp_raw:
        pytest.skip("FFmpeg and FFprobe required")
    ffmpeg, ffprobe = Path(ff_raw), Path(fp_raw)

    p1 = tmp_path / "movie_part1.mkv"
    p2 = tmp_path / "movie_part2.mkv"
    p_mismatch = tmp_path / "movie_mismatch.mkv"
    _make_mkv(ffmpeg, p1, width=320, height=180, dur_s=6, freq=330)
    _make_mkv(ffmpeg, p2, width=320, height=180, dur_s=6, freq=550)
    _make_mkv(ffmpeg, p_mismatch, width=160, height=90, dur_s=4, freq=440)

    ok_info = probe_join_compatibility(p1, p2, ffprobe=ffprobe)
    assert ok_info["compatibility"]["lossless_compatible"] is True
    assert ok_info["compatibility"]["warnings"] == []

    bad_info = probe_join_compatibility(p1, p_mismatch, ffprobe=ffprobe)
    assert bad_info["compatibility"]["lossless_compatible"] is False
    assert any("Resolution" in w for w in bad_info["compatibility"]["warnings"])

    cache_dir = tmp_path / "cache"
    tail_mp4 = render_seam_preview(
        p1,
        p2,
        mode="part1_tail",
        part1_end_ms=5000,
        part2_start_ms=1000,
        window_ms=5000,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        cache_dir=cache_dir,
    )
    head_mp4 = render_seam_preview(
        p1,
        p2,
        mode="part2_head",
        part1_end_ms=5000,
        part2_start_ms=1000,
        window_ms=5000,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        cache_dir=cache_dir,
    )
    seam_mp4 = render_seam_preview(
        p1,
        p2,
        mode="seam",
        part1_end_ms=5000,
        part2_start_ms=1000,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        cache_dir=cache_dir,
    )
    assert all(
        p.is_file() and p.stat().st_size > 0 for p in (tail_mp4, head_mp4, seam_mp4)
    )

    wave = render_seam_waveform(
        p1, start_ms=0, end_ms=5000, bins=60, ffmpeg=ffmpeg, cache_dir=cache_dir
    )
    assert len(wave["peaks"]) == 60
    assert all(0.0 <= peak <= 1.0 for peak in wave["peaks"])

    # Guardrail: confirm_join=False is refused.
    dst_ff = tmp_path / "joined_ff.mkv"
    with pytest.raises(MultiPartJoinError, match="Confirm"):
        execute_multipart_join(
            part1=p1,
            part2=p2,
            destination=dst_ff,
            mode="ffmpeg_reencode",
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            confirm_join=False,
        )

    # Frame-exact FFmpeg join with trims (5s + 5s = 10s).
    res_ff = execute_multipart_join(
        part1=p1,
        part2=p2,
        destination=dst_ff,
        part1_end_ms=5000,
        part2_start_ms=1000,
        mode="ffmpeg_reencode",
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        confirm_join=True,
    )
    assert dst_ff.is_file()
    assert abs(res_ff.duration_ms - 10_000) < 350
    assert p1.is_file() and p2.is_file()

    # Collision refusal on existing destination.
    with pytest.raises(MultiPartJoinError, match="already exists"):
        execute_multipart_join(
            part1=p1,
            part2=p2,
            destination=dst_ff,
            mode="ffmpeg_reencode",
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            confirm_join=True,
        )

    mkvmerge = _find_mkvmerge()
    if mkvmerge is not None:
        dst_mm = tmp_path / "joined_mm.mkv"
        res_mm = execute_multipart_join(
            part1=p1,
            part2=p2,
            destination=dst_mm,
            mode="mkvmerge_lossless",
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            mkvmerge=mkvmerge,
            confirm_join=True,
        )
        assert dst_mm.is_file()
        assert abs(res_mm.duration_ms - 12_000) < 500

        dst_mm_trim = tmp_path / "joined_mm_trim.mkv"
        res_mm_trim = execute_multipart_join(
            part1=p1,
            part2=p2,
            destination=dst_mm_trim,
            part1_end_ms=4000,
            part2_start_ms=2000,
            mode="mkvmerge_lossless",
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            mkvmerge=mkvmerge,
            confirm_join=True,
        )
        assert dst_mm_trim.is_file()
        assert res_mm_trim.duration_ms > 0
