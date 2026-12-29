"""Unit and synthetic FFmpeg MKV integration tests for vocal-stem muting."""

from __future__ import annotations

import hashlib
import io
import math
import shutil
import subprocess
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from scipy.signal import butter, sosfiltfilt

from mkv_episode_matcher.media.family_audio_stem import (
    PreparedStemSlices,
    RemoteStemSeparator,
    ReplacementResult,
    StemAudioOptions,
    apply_ramped_vocal_mute,
    plan_padded_mute_windows,
    prepare_stem_muted_slices,
    resample_and_fit,
    resolve_layout_spec,
    validate_replacement_clip,
)
from mkv_episode_matcher.media.family_filter import (
    Edit,
    FamilyEvidence,
    FamilyRevision,
    Finding,
)
from mkv_episode_matcher.media.family_render import (
    _filter_graph,
    render_family_mkv,
)


def _tone_band_rms(
    samples: np.ndarray, sample_rate: int, freq_hz: float, window_s: float = 0.2
) -> float:
    """Measure narrowband energy at freq_hz via Goertzel/DFT projection."""
    n = min(samples.shape[0], round(sample_rate * window_s))
    seg = samples[:n].astype(np.float64)
    t = np.arange(n, dtype=np.float64) / sample_rate
    sin_ref = np.sin(2.0 * math.pi * freq_hz * t)
    cos_ref = np.cos(2.0 * math.pi * freq_hz * t)
    mag = math.hypot(float(np.dot(seg, sin_ref)), float(np.dot(seg, cos_ref))) * 2.0 / n
    return mag


class _BandSplitSeparator:
    """Deterministic fake separator splitting 1000 Hz 'vocal' vs 250 Hz 'music'."""

    def __init__(self, *, return_sr: int | None = None, len_delta: int = 0) -> None:
        self.return_sr = return_sr
        self.len_delta = len_delta
        self.batch_calls: list[int] = []

    def separate(
        self, audio: np.ndarray, sample_rate: int
    ) -> tuple[np.ndarray, np.ndarray, int]:
        return self.separate_batch([(audio, sample_rate)])[0]

    def separate_batch(
        self, items: list[tuple[np.ndarray, int]]
    ) -> list[tuple[np.ndarray, np.ndarray, int]]:
        self.batch_calls.append(len(items))
        out: list[tuple[np.ndarray, np.ndarray, int]] = []
        for audio, sr in items:
            arr = np.asarray(audio, dtype=np.float32)
            if arr.ndim == 1:
                arr = arr[:, None]
            sos_high = butter(6, 550.0 / (sr / 2.0), btype="highpass", output="sos")
            voc = sosfiltfilt(sos_high, arr, axis=0).astype(np.float32)
            inst = (arr - voc).astype(np.float32)
            target_sr = self.return_sr or sr
            if target_sr != sr:
                target_n = max(1, round(arr.shape[0] * target_sr / sr) + self.len_delta)
                voc = resample_and_fit(voc, sr, target_sr, target_n)
                inst = resample_and_fit(inst, sr, target_sr, target_n)
            elif self.len_delta:
                target_n = max(1, arr.shape[0] + self.len_delta)
                voc = resample_and_fit(voc, sr, sr, target_n)
                inst = resample_and_fit(inst, sr, sr, target_n)
            out.append((voc, inst, target_sr))
        return out


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _make_mkv_with_audio(
    ffmpeg: Path,
    mkv_path: Path,
    audio: np.ndarray,
    sample_rate: int,
    *,
    channel_layout: str | None = None,
) -> None:
    wav_path = mkv_path.with_suffix(".src.wav")
    sf.write(wav_path, audio.astype(np.float32), sample_rate, subtype="FLOAT")
    dur = audio.shape[0] / sample_rate
    cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=160x90:rate=24:duration={dur:.6f}",
        "-i",
        str(wav_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s32",
    ]
    if channel_layout:
        cmd.extend(["-channel_layout", channel_layout])
    cmd.extend(["-shortest", str(mkv_path)])
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)
    wav_path.unlink(missing_ok=True)


def _decode_mkv_audio(ffmpeg: Path, mkv_path: Path) -> tuple[np.ndarray, int]:
    wav_out = mkv_path.with_suffix(".dec.wav")
    subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(mkv_path),
            "-map",
            "0:a:0",
            "-c:a",
            "pcm_f32le",
            str(wav_out),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    data, sr = sf.read(wav_out, dtype="float32", always_2d=True)
    wav_out.unlink(missing_ok=True)
    return data, int(sr)


def test_plan_padded_mute_windows_merges_and_clamps():
    mutes = [
        Edit(start_ms=2000, end_ms=2500, action="mute"),
        Edit(start_ms=8000, end_ms=8400, action="mute"),
        Edit(start_ms=28000, end_ms=29000, action="mute"),
    ]
    windows = plan_padded_mute_windows(mutes, duration_ms=30_000, sample_rate=48_000)
    assert len(windows) == 2
    assert windows[0].start_sample == 0
    assert windows[0].end_sample == round(13.4 * 48_000)
    assert len(windows[0].mutes) == 2
    assert windows[1].start_sample == round(23.0 * 48_000)
    assert windows[1].end_sample == round(30.0 * 48_000)
    assert windows[1].packed_offset == windows[0].length


def test_resample_44k_to_48k_exact_length_and_float32_headroom():
    sr_in = 44_100
    sr_out = 48_000
    target_n = 48_000
    t = np.arange(sr_in, dtype=np.float32) / sr_in
    clip = (1.15 * np.sin(2.0 * math.pi * 440.0 * t))[:, None]
    out = resample_and_fit(clip, sr_in, sr_out, target_n, target_channels=1)
    assert out.dtype == np.float32
    assert out.shape == (target_n, 1)
    assert float(np.max(np.abs(out))) > 1.05  # Headroom preserved, no int16 clipping.
    assert np.all(np.isfinite(out))


def test_ramped_vocal_mute_and_boundary_crossfade_smoothness():
    sr = 48_000
    n = sr * 2
    t = np.arange(n, dtype=np.float32) / sr
    voc = 0.5 * np.sin(2.0 * math.pi * 1000.0 * t)[:, None]
    inst = 0.3 * np.sin(2.0 * math.pi * 250.0 * t)[:, None]
    orig = voc + inst
    out = apply_ramped_vocal_mute(
        voc,
        inst,
        orig,
        [(round(0.8 * sr), round(1.2 * sr))],
        sr,
        fade_ms=20,
        boundary_fade_ms=25,
    )
    assert out.shape == orig.shape
    # Center of mute span has vocal completely removed while instrumental stays intact.
    mid = out[round(0.9 * sr) : round(1.1 * sr), 0]
    assert _tone_band_rms(mid, sr, 1000.0) < 0.01
    assert abs(_tone_band_rms(mid, sr, 250.0) - 0.3) < 0.02
    # Edges blend seamlessly to original.
    assert float(np.max(np.abs(out[:10] - orig[:10]))) < 1e-3
    assert float(np.max(np.abs(out[-10:] - orig[-10:]))) < 1e-3


def test_word_replacer_hook_accepts_valid_and_falls_back_on_guardrails():
    sr = 48_000
    n = sr
    voc = np.full((n, 1), 0.25, dtype=np.float32)
    inst = np.full((n, 1), 0.1, dtype=np.float32)
    orig = voc + inst
    mute_span = [(10_000, 30_000)]

    class _GoodReplacer:
        def replace_span(self, ctx):
            tone = np.full((ctx.mute_end - ctx.mute_start, 1), 0.4, dtype=np.float32)
            return ReplacementResult(
                audio=tone, sample_rate=ctx.sample_rate, stretch_ratio=1.10
            )

    class _TooStretchedReplacer:
        def replace_span(self, ctx):
            tone = np.full((ctx.mute_end - ctx.mute_start, 1), 0.4, dtype=np.float32)
            return ReplacementResult(
                audio=tone, sample_rate=ctx.sample_rate, stretch_ratio=1.22
            )

    class _BadNanReplacer:
        def replace_span(self, ctx):
            arr = np.full(
                (ctx.mute_end - ctx.mute_start, 1), float("nan"), dtype=np.float32
            )
            return ReplacementResult(
                audio=arr, sample_rate=ctx.sample_rate, stretch_ratio=1.0
            )

    good = apply_ramped_vocal_mute(
        voc, inst, orig, mute_span, sr, word_replacer=_GoodReplacer()
    )
    assert float(np.mean(good[15_000:25_000, 0])) > 0.45

    stretched = apply_ramped_vocal_mute(
        voc, inst, orig, mute_span, sr, word_replacer=_TooStretchedReplacer()
    )
    assert abs(float(np.mean(stretched[15_000:25_000, 0])) - 0.1) < 0.01

    nan_out = apply_ramped_vocal_mute(
        voc, inst, orig, mute_span, sr, word_replacer=_BadNanReplacer()
    )
    assert np.all(np.isfinite(nan_out))
    assert abs(float(np.mean(nan_out[15_000:25_000, 0])) - 0.1) < 0.01

    assert (
        validate_replacement_clip(
            ReplacementResult(
                audio=np.full((100, 1), 2.5, dtype=np.float32),
                sample_rate=sr,
                stretch_ratio=1.0,
            ),
            target_len=100,
            target_sr=sr,
            target_channels=1,
        )
        is None
    )


def test_dynamic_surround_layout_resolution():
    spec_side = resolve_layout_spec(6, "5.1(side)")
    assert spec_side.fc_index == 2
    assert spec_side.lfe_index == 3
    assert spec_side.non_lfe_groups == ((0, 1), (2,), (4, 5))
    spec_71 = resolve_layout_spec(8, "7.1")
    assert spec_71.fc_index == 2
    assert spec_71.non_lfe_groups == ((0, 1), (2,), (4, 5), (6, 7))


def test_remote_stem_separator_batch_and_404_sequential_fallback():
    seen_paths: list[str] = []
    seen_projects: list[str | None] = []
    allow_batch = {"enabled": True}

    class _FakeSepHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_POST(self):  # noqa: N802
            seen_paths.append(self.path)
            seen_projects.append(self.headers.get("X-Project-Id"))
            length = int(self.headers.get("Content-Length") or "0")
            self.rfile.read(length)
            buf = io.BytesIO()
            t = np.zeros((240, 1), dtype=np.float32)
            sf.write(buf, t, 48_000, format="WAV", subtype="FLOAT")
            wav = buf.getvalue()
            if self.path == "/v1/audio/separate-batch":
                if not allow_batch["enabled"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                zbuf = io.BytesIO()
                with zipfile.ZipFile(zbuf, "w") as zf:
                    for idx in range(2):
                        zf.writestr(f"{idx:03d}_vocals.wav", wav)
                        zf.writestr(f"{idx:03d}_instrumental.wav", wav)
                payload = zbuf.getvalue()
            elif self.path == "/v1/audio/separate":
                zbuf = io.BytesIO()
                with zipfile.ZipFile(zbuf, "w") as zf:
                    zf.writestr("vocals.wav", wav)
                    zf.writestr("instrumental.wav", wav)
                payload = zbuf.getvalue()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = HTTPServer(("127.0.0.1", 0), _FakeSepHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        sep = RemoteStemSeparator(f"http://127.0.0.1:{server.server_address[1]}")
        clip = np.zeros((240, 1), dtype=np.float32)
        batch = sep.separate_batch([(clip, 48_000), (clip, 48_000)])
        assert len(batch) == 2
        assert seen_paths == ["/v1/audio/separate-batch"]
        assert seen_projects == ["ripweaver"]

        seen_paths.clear()
        allow_batch["enabled"] = False
        batch2 = sep.separate_batch([(clip, 48_000), (clip, 48_000)])
        assert len(batch2) == 2
        assert seen_paths == [
            "/v1/audio/separate-batch",
            "/v1/audio/separate",
            "/v1/audio/separate",
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_filter_graph_packed_stem_uses_two_inputs_for_many_mutes(tmp_path):
    mutes = [
        Edit(start_ms=i * 15_000 + 2_000, end_ms=i * 15_000 + 2_500, action="mute")
        for i in range(30)
    ]
    windows = plan_padded_mute_windows(mutes, duration_ms=500_000, sample_rate=48_000)
    assert len(windows) == 30
    slices = PreparedStemSlices(
        packed_wav_path=tmp_path / "stem-slices.wav",
        windows=tuple(windows),
        sample_rate=48_000,
        channels=6,
        channel_layout="5.1(side)",
        used_stem_separation=True,
    )
    graph = _filter_graph(mutes, 500_000, 0, 1, 48_000, stem_slices=slices)
    assert "channel_layouts=5.1(side)" in graph
    assert "[1:a]" in graph
    assert "[2:a]" not in graph
    assert "[muted]" in graph


def test_stereo_48k_mkv_stem_mute_preserves_music_and_handles_44k_resampling(tmp_path):
    ffmpeg_raw = shutil.which("ffmpeg")
    ffprobe_raw = shutil.which("ffprobe")
    if not ffmpeg_raw or not ffprobe_raw:
        pytest.skip("FFmpeg and FFprobe required")
    ffmpeg, ffprobe = Path(ffmpeg_raw), Path(ffprobe_raw)
    sr = 48_000
    dur_s = 6
    t = np.arange(sr * dur_s, dtype=np.float32) / sr
    vocal = 0.4 * np.sin(2.0 * math.pi * 1000.0 * t)
    music = 0.3 * np.sin(2.0 * math.pi * 250.0 * t)
    stereo = np.stack([vocal + music, vocal + music], axis=1)
    src = tmp_path / "stereo_src.mkv"
    _make_mkv_with_audio(ffmpeg, src, stereo, sr, channel_layout="stereo")

    rev = FamilyRevision(
        evidence=FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256=_file_sha256(src),
            duration_ms=dur_s * 1000,
            audio_stream_index=1,
            completed_categories=("profanity", "sexual_dialogue", "sexual_scene"),
            findings=(
                Finding(
                    finding_id="f1",
                    category="sexual_dialogue",
                    start_ms=2500,
                    end_ms=3500,
                    uncertain=False,
                ),
            ),
        )
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    dst = out_dir / "stereo_family.mkv"
    sep = _BandSplitSeparator(return_sr=44_100, len_delta=3)
    render_family_mkv(
        src,
        dst,
        rev,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        profile="lossless",
        confirm_render=True,
        stem_options=StemAudioOptions(mode="stem", pad_ms=1000, separator=sep),
    )
    dec, got_sr = _decode_mkv_audio(ffmpeg, dst)
    assert got_sr == sr
    assert dec.shape[1] == 2
    muted_win = dec[round(2.7 * sr) : round(3.3 * sr), 0]
    assert _tone_band_rms(muted_win, sr, 1000.0) < 0.02
    assert _tone_band_rms(muted_win, sr, 250.0) > 0.25


def test_surround_51_side_center_only_preserves_other_channels(tmp_path):
    ffmpeg_raw = shutil.which("ffmpeg")
    ffprobe_raw = shutil.which("ffprobe")
    if not ffmpeg_raw or not ffprobe_raw:
        pytest.skip("FFmpeg and FFprobe required")
    ffmpeg, ffprobe = Path(ffmpeg_raw), Path(ffprobe_raw)
    sr = 48_000
    dur_s = 6
    n = sr * dur_s
    t = np.arange(n, dtype=np.float32) / sr
    audio = np.zeros((n, 6), dtype=np.float32)
    audio[:, 0] = 0.25 * np.sin(2.0 * math.pi * 400.0 * t)  # FL
    audio[:, 1] = 0.25 * np.sin(2.0 * math.pi * 500.0 * t)  # FR
    audio[:, 2] = 0.4 * np.sin(2.0 * math.pi * 1000.0 * t) + 0.3 * np.sin(
        2.0 * math.pi * 250.0 * t
    )  # FC
    audio[:, 3] = 0.2 * np.sin(2.0 * math.pi * 60.0 * t)  # LFE
    audio[:, 4] = 0.2 * np.sin(2.0 * math.pi * 700.0 * t)  # SL
    audio[:, 5] = 0.2 * np.sin(2.0 * math.pi * 800.0 * t)  # SR
    src = tmp_path / "surround_src.mkv"
    _make_mkv_with_audio(ffmpeg, src, audio, sr, channel_layout="5.1(side)")

    rev = FamilyRevision(
        evidence=FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256=_file_sha256(src),
            duration_ms=dur_s * 1000,
            audio_stream_index=1,
            completed_categories=("profanity", "sexual_dialogue", "sexual_scene"),
            findings=(
                Finding(
                    finding_id="f1",
                    category="sexual_dialogue",
                    start_ms=2500,
                    end_ms=3500,
                    uncertain=False,
                ),
            ),
        )
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    dst = out_dir / "surround_family.mkv"
    sep = _BandSplitSeparator()
    render_family_mkv(
        src,
        dst,
        rev,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        profile="lossless",
        confirm_render=True,
        stem_options=StemAudioOptions(
            mode="stem", surround_mode="center_only", pad_ms=1000, separator=sep
        ),
    )
    dec, got_sr = _decode_mkv_audio(ffmpeg, dst)
    assert got_sr == sr
    assert dec.shape[1] == 6
    s0, s1 = round(2.7 * sr), round(3.3 * sr)
    # Center channel: vocal muted, music preserved.
    assert _tone_band_rms(dec[s0:s1, 2], sr, 1000.0) < 0.02
    assert _tone_band_rms(dec[s0:s1, 2], sr, 250.0) > 0.25
    # Other channels untouched.
    assert _tone_band_rms(dec[s0:s1, 0], sr, 400.0) > 0.22
    assert _tone_band_rms(dec[s0:s1, 3], sr, 60.0) > 0.17
    assert _tone_band_rms(dec[s0:s1, 4], sr, 700.0) > 0.17
    assert _tone_band_rms(dec[s0:s1, 5], sr, 800.0) > 0.17


def test_combined_mute_and_skip_with_overlapping_padding(tmp_path):
    ffmpeg_raw = shutil.which("ffmpeg")
    ffprobe_raw = shutil.which("ffprobe")
    if not ffmpeg_raw or not ffprobe_raw:
        pytest.skip("FFmpeg and FFprobe required")
    ffmpeg, ffprobe = Path(ffmpeg_raw), Path(ffprobe_raw)
    sr = 48_000
    dur_s = 12
    t = np.arange(sr * dur_s, dtype=np.float32) / sr
    vocal = 0.4 * np.sin(2.0 * math.pi * 1000.0 * t)
    music = 0.3 * np.sin(2.0 * math.pi * 250.0 * t)
    stereo = np.stack([vocal + music, vocal + music], axis=1)
    src = tmp_path / "combo_src.mkv"
    _make_mkv_with_audio(ffmpeg, src, stereo, sr, channel_layout="stereo")

    rev = FamilyRevision(
        evidence=FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256=_file_sha256(src),
            duration_ms=dur_s * 1000,
            audio_stream_index=1,
            completed_categories=("profanity", "sexual_dialogue", "sexual_scene"),
            findings=(
                Finding(
                    finding_id="f_mute",
                    category="sexual_dialogue",
                    start_ms=3000,
                    end_ms=3800,
                    uncertain=False,
                ),
                Finding(
                    finding_id="f_skip",
                    category="sexual_scene",
                    start_ms=4500,
                    end_ms=6500,
                    uncertain=True,
                ),
            ),
        )
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    dst = out_dir / "combo_family.mkv"
    render_family_mkv(
        src,
        dst,
        rev,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        profile="compatible",
        confirm_render=True,
        stem_options=StemAudioOptions(
            mode="stem", pad_ms=5000, separator=_BandSplitSeparator()
        ),
    )
    dec, got_sr = _decode_mkv_audio(ffmpeg, dst)
    assert got_sr == sr
    # 12s minus 2s skip = 10s output.
    assert abs(dec.shape[0] / sr - 10.0) < 0.15
    # Mute region (3.0–3.8 s) stays before the skip and has vocal muted + music intact.
    muted = dec[round(3.15 * sr) : round(3.65 * sr), 0]
    assert _tone_band_rms(muted, sr, 1000.0) < 0.02
    assert _tone_band_rms(muted, sr, 250.0) > 0.25
    # Post-skip audio (around 7.0 s in output, originally 9.0 s) still has full vocal + music.
    after = dec[round(7.0 * sr) : round(7.4 * sr), 0]
    assert _tone_band_rms(after, sr, 1000.0) > 0.35
    assert _tone_band_rms(after, sr, 250.0) > 0.25


def test_prepare_stem_falls_back_gracefully_when_separator_fails(tmp_path):
    ffmpeg_raw = shutil.which("ffmpeg")
    if not ffmpeg_raw:
        pytest.skip("FFmpeg required")
    ffmpeg = Path(ffmpeg_raw)
    sr = 48_000
    stereo = np.zeros((sr * 3, 2), dtype=np.float32)
    src = tmp_path / "fallback.mkv"
    _make_mkv_with_audio(ffmpeg, src, stereo, sr, channel_layout="stereo")

    class _BrokenSep:
        def separate(self, audio, sample_rate):
            raise RuntimeError("boom")

        def separate_batch(self, items):
            raise OSError("server down")

    work = tmp_path / "work"
    work.mkdir()
    result = prepare_stem_muted_slices(
        ffmpeg=ffmpeg,
        source=src,
        audio_stream={
            "index": 1,
            "sample_rate": sr,
            "channels": 2,
            "channel_layout": "stereo",
        },
        mutes=[Edit(start_ms=1000, end_ms=1500, action="mute")],
        duration_ms=3000,
        work=work,
        options=StemAudioOptions(
            mode="stem", separator=_BrokenSep(), fallback_to_full_mute=True
        ),
    )
    assert result.used_stem_separation is False
    assert result.fallback_reason is not None


def test_fallback_stem_separator_uses_local_when_primary_fails():
    from mkv_episode_matcher.media.family_audio_stem import FallbackStemSeparator

    calls = []

    class _FailingPrimary:
        def separate(self, audio, sample_rate):
            calls.append("primary")
            raise OSError("remote down")

        def separate_batch(self, items):
            calls.append("primary_batch")
            raise OSError("remote down")

    class _GoodFallback:
        def separate(self, audio, sample_rate):
            calls.append("fallback")
            return audio * 0.5, audio * 0.5, sample_rate

        def separate_batch(self, items):
            calls.append("fallback_batch")
            return [(a * 0.5, a * 0.5, sr) for a, sr in items]

    sep = FallbackStemSeparator(_FailingPrimary(), _GoodFallback())
    clip = np.ones((200, 1), dtype=np.float32)
    voc, inst, sr = sep.separate(clip, 48_000)
    assert sr == 48_000
    assert np.allclose(voc, 0.5)
    assert np.allclose(inst, 0.5)
    batch = sep.separate_batch([(clip, 48_000), (clip, 48_000)])
    assert len(batch) == 2
    assert calls == ["primary", "fallback", "primary_batch", "fallback_batch"]


def test_build_default_separator_honors_backend_modes(tmp_path):
    from types import SimpleNamespace

    from mkv_episode_matcher.media.family_audio_stem import (
        FallbackStemSeparator,
        IsolatedAudioSeparator,
        RemoteStemSeparator,
        build_default_separator,
    )

    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")

    cfg_cpu = SimpleNamespace(
        family_audio_sep_backend="local_onnx_cpu",
        family_audio_sep_python=fake_py,
        family_audio_sep_model="UVR-MDX-NET-Voc_FT.onnx",
        external_ai_enabled=True,
        external_audio_sep_url="http://127.0.0.1:11440",
        external_audio_sep_model="bs-roformer-v1",
        external_ai_fallback_local=True,
    )
    sep_cpu = build_default_separator(cfg_cpu)
    assert isinstance(sep_cpu, IsolatedAudioSeparator)
    assert sep_cpu.backend == "cpu"

    cfg_dml = SimpleNamespace(**{
        **cfg_cpu.__dict__,
        "family_audio_sep_backend": "local_directml",
    })
    sep_dml = build_default_separator(cfg_dml)
    assert isinstance(sep_dml, IsolatedAudioSeparator)
    assert sep_dml.backend == "directml"

    cfg_auto_fb = SimpleNamespace(**{
        **cfg_cpu.__dict__,
        "family_audio_sep_backend": "auto",
    })
    sep_auto = build_default_separator(cfg_auto_fb)
    assert isinstance(sep_auto, FallbackStemSeparator)
    assert isinstance(sep_auto.primary, RemoteStemSeparator)
    assert isinstance(sep_auto.fallback, IsolatedAudioSeparator)

    cfg_remote_only = SimpleNamespace(**{
        **cfg_cpu.__dict__,
        "family_audio_sep_backend": "remote",
        "external_ai_fallback_local": False,
    })
    sep_remote = build_default_separator(cfg_remote_only)
    assert isinstance(sep_remote, RemoteStemSeparator)


def test_pick_stems_prefers_parenthetical_tags_over_model_name(tmp_path):
    from mkv_episode_matcher.media.family_sep_worker import _pick_stems

    inst = tmp_path / "c0000_(Instrumental)_vocals_mel_band_roformer.wav"
    voc = tmp_path / "c0000_(Vocals)_vocals_mel_band_roformer.wav"
    got_voc, got_inst = _pick_stems([inst.name, voc.name], tmp_path)
    assert got_voc == voc
    assert got_inst == inst


def test_front_lcr_groups_and_runs_word_replacer_once_per_window():
    from mkv_episode_matcher.media.family_audio_stem import (
        PaddedMuteWindow,
        _channel_groups_for_slice,
        _separate_and_remix_slices,
        resolve_layout_spec,
    )

    layout_51 = resolve_layout_spec(6, "5.1(side)")
    assert _channel_groups_for_slice(layout_51, "front_lcr") == ((0, 1), (2,))
    assert _channel_groups_for_slice(layout_51, "center_only") == ((2,),)
    assert _channel_groups_for_slice(layout_51, "full_mix") == ((0, 1), (2,), (4, 5))

    layout_71 = resolve_layout_spec(8, "7.1")
    assert _channel_groups_for_slice(layout_71, "front_lcr") == ((0, 1), (2,))

    sr = 48_000
    n = sr * 2
    t = np.arange(n, dtype=np.float32) / sr
    raw = np.zeros((n, 6), dtype=np.float32)
    raw[:, 0] = 0.2 * np.sin(2.0 * math.pi * 1000.0 * t)
    raw[:, 1] = 0.3 * np.sin(2.0 * math.pi * 1000.0 * t) + 0.2 * np.sin(
        2.0 * math.pi * 250.0 * t
    )
    raw[:, 2] = 0.35 * np.sin(2.0 * math.pi * 1000.0 * t) + 0.2 * np.sin(
        2.0 * math.pi * 250.0 * t
    )
    raw[:, 3] = 0.2 * np.sin(2.0 * math.pi * 60.0 * t)  # LFE untouched
    raw[:, 4] = 0.2 * np.sin(2.0 * math.pi * 700.0 * t)  # SL untouched
    raw[:, 5] = 0.2 * np.sin(2.0 * math.pi * 800.0 * t)  # SR untouched

    calls: list[tuple[int, int]] = []

    class _CountingReplacer:
        def replace_span(self, ctx):
            calls.append((ctx.vocals.shape[1], ctx.mute_end - ctx.mute_start))
            return None

    win = PaddedMuteWindow(
        start_sample=0,
        end_sample=n,
        mutes=((round(0.8 * sr), round(1.2 * sr)),),
        packed_offset=0,
    )
    out = _separate_and_remix_slices(
        raw,
        [win],
        sample_rate=sr,
        channels=6,
        channel_layout="5.1(side)",
        options=StemAudioOptions(
            mode="stem",
            surround_mode="front_lcr",
            separator=_BandSplitSeparator(),
            word_replacer=_CountingReplacer(),
        ),
        progress_callback=None,
    )
    # Called exactly ONCE per window with full 6-channel vocals array.
    assert len(calls) == 1
    assert calls[0][0] == 6
    s0, s1 = round(0.9 * sr), round(1.1 * sr)
    # FL, FR, FC all muted in vocal band while music stays intact.
    assert _tone_band_rms(out[s0:s1, 0], sr, 1000.0) < 0.02
    assert _tone_band_rms(out[s0:s1, 1], sr, 1000.0) < 0.02
    assert _tone_band_rms(out[s0:s1, 2], sr, 1000.0) < 0.02
    assert _tone_band_rms(out[s0:s1, 1], sr, 250.0) > 0.16
    assert _tone_band_rms(out[s0:s1, 2], sr, 250.0) > 0.16
    # LFE & surrounds untouched.
    assert _tone_band_rms(out[s0:s1, 3], sr, 60.0) > 0.17
    assert _tone_band_rms(out[s0:s1, 4], sr, 700.0) > 0.17
    assert _tone_band_rms(out[s0:s1, 5], sr, 800.0) > 0.17
