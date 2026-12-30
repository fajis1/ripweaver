"""Tests for configurable video+audio skip transitions (cut, dip_to_black, dissolve)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from mkv_episode_matcher.backend.family_review_store import (
    FamilyReviewStore,
    _preview_ffmpeg_args,
)
from mkv_episode_matcher.media.family_filter import (
    Edit,
    FamilyEvidence,
    FamilyRevision,
    Finding,
    Override,
    Span,
    effective_edits,
)
from mkv_episode_matcher.media.family_render import (
    _filter_graph,
    compute_expected_render_duration_ms,
    render_family_mkv,
    resolve_skip_junctions,
)
from mkv_episode_matcher.media.ffprobe_runner import FFprobeError, resolve_ffprobe_path
from mkv_episode_matcher.media.transcript_batch import (
    TranscriptBatchError,
    resolve_ffmpeg_path,
)


def _evidence(*findings: Finding, duration_ms: int = 20_000) -> FamilyEvidence:
    return FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256="b" * 64,
        duration_ms=duration_ms,
        audio_stream_index=1,
        completed_categories=("profanity", "sexual_dialogue", "sexual_scene"),
        findings=tuple(findings),
    )


def test_override_transition_validation_and_backward_compat():
    # Existing saved JSON without transition fields still validates cleanly.
    old = Override.model_validate_json('{"decision":"skip","finding_id":"s1"}')
    assert old.transition is None
    assert old.transition_ms is None

    # Setting transition="cut" normalizes transition_ms to None.
    cut = Override(
        decision="skip", finding_id="s1", transition="cut", transition_ms=800
    )
    assert cut.transition == "cut"
    assert cut.transition_ms is None

    # Non-skip overrides cannot carry transition settings.
    with pytest.raises(ValueError):
        Override(decision="mute", finding_id="s1", transition="dissolve")
    with pytest.raises(ValueError):
        Override(decision="restore", finding_id="s1", transition_ms=500)


def test_effective_edits_preserves_and_merges_skip_transitions():
    ev = _evidence(
        Finding(
            finding_id="s1",
            category="sexual_scene",
            start_ms=2000,
            end_ms=4000,
            uncertain=False,
        ),
        Finding(
            finding_id="s2",
            category="sexual_scene",
            start_ms=3500,
            end_ms=6000,
            uncertain=False,
        ),
    )
    rev = FamilyRevision(
        evidence=ev,
        overrides=(
            Override(
                decision="skip",
                finding_id="s1",
                transition="dissolve",
                transition_ms=700,
            ),
        ),
    )
    edits = effective_edits(rev)
    assert len(edits) == 1
    assert edits[0].start_ms == 2000
    assert edits[0].end_ms == 6000
    assert edits[0].transition == "dissolve"
    assert edits[0].transition_ms == 700


def test_resolve_skip_junctions_and_short_segment_clamping():
    # Normal segments: 4s | skip 2s | 4s -> keeps full 600ms dissolve / 600ms dip.
    kept_normal = [Span(start_ms=0, end_ms=4000), Span(start_ms=6000, end_ms=10_000)]
    skip_dissolve = [
        Edit(
            start_ms=4000,
            end_ms=6000,
            action="skip",
            transition="dissolve",
            transition_ms=600,
        )
    ]
    j_norm = resolve_skip_junctions(kept_normal, skip_dissolve)
    assert len(j_norm) == 1
    assert j_norm[0].mode == "dissolve" and j_norm[0].duration_ms == 600
    assert (
        compute_expected_render_duration_ms(
            skip_dissolve, 10_000, default_transition="cut"
        )
        == 7400
    )

    # Short segment (500ms * 0.4 = 200ms budget) clamps a 1000ms dissolve down to 200ms.
    kept_short = [Span(start_ms=0, end_ms=500), Span(start_ms=2500, end_ms=6000)]
    skip_long_tr = [
        Edit(
            start_ms=500,
            end_ms=2500,
            action="skip",
            transition="dissolve",
            transition_ms=1000,
        )
    ]
    j_clamp = resolve_skip_junctions(kept_short, skip_long_tr)
    assert j_clamp[0].mode == "dissolve" and j_clamp[0].duration_ms == 200

    # Tiny segment (100ms * 0.4 = 40ms < 80ms) falls back cleanly to a hard cut.
    kept_tiny = [Span(start_ms=0, end_ms=100), Span(start_ms=2100, end_ms=6000)]
    skip_tiny = [
        Edit(
            start_ms=100,
            end_ms=2100,
            action="skip",
            transition="dissolve",
            transition_ms=500,
        )
    ]
    j_cut = resolve_skip_junctions(kept_tiny, skip_tiny)
    assert j_cut[0].mode == "cut" and j_cut[0].duration_ms == 0

    # Dip to black clamps half-duration cleanly (budget 200ms -> 400ms total dip).
    skip_dip = [
        Edit(
            start_ms=500,
            end_ms=2500,
            action="skip",
            transition="dip_to_black",
            transition_ms=1000,
        )
    ]
    j_dip = resolve_skip_junctions(kept_short, skip_dip)
    assert j_dip[0].mode == "dip_to_black" and j_dip[0].duration_ms == 400


def test_filter_graph_and_preview_args_modes():
    edits_cut = (Edit(start_ms=2000, end_ms=4000, action="skip"),)
    g_cut = _filter_graph(edits_cut, 10_000, 0, 1, 48_000)
    assert "select='not(" in g_cut
    assert "xfade" not in g_cut and "fade=t=" not in g_cut

    edits_dip = (
        Edit(
            start_ms=2000,
            end_ms=4000,
            action="skip",
            transition="dip_to_black",
            transition_ms=600,
        ),
    )
    g_dip = _filter_graph(edits_dip, 10_000, 0, 1, 48_000)
    assert "fade=t=out:" in g_dip and "fade=t=in:" in g_dip
    assert "afade=t=out:" in g_dip and "afade=t=in:" in g_dip

    edits_mixed = (
        Edit(
            start_ms=2000,
            end_ms=3000,
            action="skip",
            transition="dissolve",
            transition_ms=400,
        ),
        Edit(
            start_ms=6000,
            end_ms=7000,
            action="skip",
            transition="dip_to_black",
            transition_ms=400,
        ),
    )
    g_mix = _filter_graph(edits_mixed, 10_000, 0, 1, 48_000)
    assert "xfade=transition=fade:duration=0.400" in g_mix
    assert "acrossfade=d=0.400" in g_mix
    assert "fade=t=out:" in g_mix and "fade=t=in:" in g_mix

    preview_args = _preview_ffmpeg_args(
        Path("in.mkv"),
        Path("out.mp4"),
        start_ms=0,
        end_ms=10_000,
        audio_index=1,
        edits=edits_cut,
        mode="edited",
        default_transition="dissolve",
        default_transition_ms=500,
    )
    fc = preview_args[preview_args.index("-filter_complex") + 1]
    assert "xfade=transition=fade:duration=0.500" in fc
    assert "acrossfade=d=0.500" in fc


def test_review_store_skip_transition_roundtrip_and_cache_key(tmp_path: Path):
    words_path = tmp_path / "words.json"
    words_path.write_text(
        json.dumps({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "b" * 64,
            "duration_ms": 15_000,
            "audio_stream_index": 1,
            "words": [
                {"text": "Hello", "start": 1.0, "end": 1.4, "nyraTiming": {"start": 1.0, "end": 1.4}},
            ],
        }),
        encoding="utf-8",
    )
    ev_path = tmp_path / "evidence.json"
    ev_path.write_text(
        _evidence(
            Finding(
                finding_id="s1",
                category="sexual_scene",
                start_ms=4000,
                end_ms=7000,
                uncertain=False,
            ),
            duration_ms=15_000,
        ).model_dump_json(),
        encoding="utf-8",
    )
    store = FamilyReviewStore(tmp_path / "reviews")
    opened = store.open_local_session(
        label="Transition Test",
        words_path=words_path,
        evidence_path=ev_path,
    )
    sid = opened["session_id"]
    updated = store.revise_session(
        sid,
        {
            "op": "override",
            "finding_id": "s1",
            "decision": "skip",
            "start_ms": 4000,
            "end_ms": 7000,
            "transition": "dissolve",
            "transition_ms": 800,
        },
    )
    assert updated["findings"][0]["transition"] == "dissolve"
    assert updated["findings"][0]["transition_ms"] == 800
    assert updated["effective_edits"][0]["transition"] == "dissolve"
    assert updated["effective_edits"][0]["transition_ms"] == 800

    # Changing default transition changes preview cache key cleanly.
    rev, digest = store._load_revision(store._entry(sid))
    edits = effective_edits(rev)
    k_cut, _, _, _ = store._preview_cache_keys(
        sid,
        digest=digest,
        start_ms=0,
        end_ms=12_000,
        mode="edited",
        edits=edits,
        stem_options=None,
        default_transition="cut",
        default_transition_ms=500,
    )
    k_dip, _, _, _ = store._preview_cache_keys(
        sid,
        digest=digest,
        start_ms=0,
        end_ms=12_000,
        mode="edited",
        edits=edits,
        stem_options=None,
        default_transition="dip_to_black",
        default_transition_ms=500,
    )
    assert k_cut != k_dip

    # Reset back to default (None).
    reset = store.revise_session(
        sid,
        {
            "op": "override",
            "finding_id": "s1",
            "decision": "skip",
            "start_ms": 4000,
            "end_ms": 7000,
            "transition": None,
            "transition_ms": None,
        },
    )
    assert reset["findings"][0]["transition"] is None
    assert reset["findings"][0]["transition_ms"] is None


def test_real_ffmpeg_render_and_preview_dip_and_dissolve(tmp_path: Path):
    try:
        ffmpeg = resolve_ffmpeg_path(None)
        ffprobe = resolve_ffprobe_path(None)
    except (TranscriptBatchError, FFprobeError):
        pytest.skip("ffmpeg/ffprobe unavailable")

    src_dir = tmp_path / "src"
    out_dir = tmp_path / "out"
    src_dir.mkdir()
    out_dir.mkdir()
    source = src_dir / "sample.mkv"
    subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x240:r=24:d=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(source),
        ],
        check=True,
        timeout=30,
    )
    probe = json.loads(
        subprocess.check_output(
            [
                str(ffprobe),
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(source),
            ],
            text=True,
            timeout=15,
        )
    )
    duration_ms = round(float(probe["format"]["duration"]) * 1000)
    audio_idx = next(s["index"] for s in probe["streams"] if s["codec_type"] == "audio")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    ev = FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256=digest,
        duration_ms=duration_ms,
        audio_stream_index=audio_idx,
        completed_categories=("profanity", "sexual_dialogue", "sexual_scene"),
        findings=(
            Finding(
                finding_id="s1",
                category="sexual_scene",
                start_ms=4000,
                end_ms=6000,
                uncertain=False,
            ),
        ),
    )

    for mode, expected_delta in (("dip_to_black", 2000), ("dissolve", 2400)):
        rev = FamilyRevision(
            evidence=ev,
            overrides=(
                Override(
                    decision="skip",
                    finding_id="s1",
                    transition=mode,
                    transition_ms=400,
                ),
            ),
        )
        dest = out_dir / f"family-{mode}.mkv"
        render_family_mkv(
            source,
            dest,
            rev,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            profile="compatible",
            confirm_render=True,
        )
        assert dest.is_file() and dest.stat().st_size > 0
        out_probe = json.loads(
            subprocess.check_output(
                [str(ffprobe), "-v", "error", "-show_format", "-of", "json", str(dest)],
                text=True,
                timeout=15,
            )
        )
        out_ms = round(float(out_probe["format"]["duration"]) * 1000)
        assert abs(out_ms - (duration_ms - expected_delta)) <= 200

    # Also verify live Edited preview clip renders cleanly with dissolve.
    words_path = tmp_path / "words.json"
    words_path.write_text(
        json.dumps({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": digest,
            "duration_ms": duration_ms,
            "audio_stream_index": audio_idx,
            "words": [],
        }),
        encoding="utf-8",
    )
    ev_path = tmp_path / "ev.json"
    ev_path.write_text(ev.model_dump_json(), encoding="utf-8")
    store = FamilyReviewStore(tmp_path / "reviews")
    opened = store.open_local_session(
        label="Preview Transition",
        words_path=words_path,
        evidence_path=ev_path,
        source_path=source,
    )
    sid = opened["session_id"]
    with patch.object(
        FamilyReviewStore,
        "_read_preview_meta",
        wraps=FamilyReviewStore._read_preview_meta,
    ):
        clip = store.render_preview_clip(
            sid,
            start_ms=0,
            end_ms=duration_ms,
            mode="edited",
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            default_transition="dissolve",
            default_transition_ms=400,
        )
    assert clip.is_file() and clip.stat().st_size > 0


def test_collapsed_concat_runs_thread_flags_and_telemetry():
    import io
    from types import SimpleNamespace

    from mkv_episode_matcher.media.family_filter import FamilyFilterError
    from mkv_episode_matcher.media.family_render import (
        ResolvedJunction,
        _ffmpeg_thread_flags,
        _join_transition_segments,
        _parse_ffmpeg_telemetry,
        _read_ffmpeg_progress_lines,
    )

    # 4 contiguous non-dissolve segments + 1 dissolve -> ONE concat=n=4 + ONE xfade!
    kept = [
        Span(start_ms=0, end_ms=1000),
        Span(start_ms=2000, end_ms=3000),
        Span(start_ms=4000, end_ms=5000),
        Span(start_ms=6000, end_ms=7000),
        Span(start_ms=8000, end_ms=10_000),
    ]
    junctions = (
        ResolvedJunction("dip_to_black", 400),
        ResolvedJunction("cut", 0),
        ResolvedJunction("dip_to_black", 400),
        ResolvedJunction("dissolve", 500),
    )
    joined = ";".join(
        _join_transition_segments(
            video_out="[video]",
            audio_out="[edited]",
            kept=kept,
            junctions=junctions,
        )
    )
    assert "[vo0][vo1][vo2][vo3]concat=n=4:v=1:a=0,settb=1/90000[vr0]" in joined
    assert "concat=n=2" not in joined
    assert "xfade=transition=fade:duration=0.500:offset=3.500" in joined
    assert "acrossfade=d=0.500" in joined

    # Thread flags
    assert _ffmpeg_thread_flags(0) == (
        ["-threads", "0", "-filter_complex_threads", "0"],
        ["-threads", "0"],
    )
    assert _ffmpeg_thread_flags(8) == (
        ["-threads", "8", "-filter_complex_threads", "4"],
        ["-threads", "8"],
    )
    with pytest.raises(FamilyFilterError):
        _ffmpeg_thread_flags(-1)
    with pytest.raises(FamilyFilterError):
        _ffmpeg_thread_flags(65)

    # Telemetry parsing & callback emission (both 3-arg metrics & 2-arg legacy)
    state: dict[str, float | None] = {"fps": None, "speed": None, "eta_seconds": None}
    assert _parse_ffmpeg_telemetry("fps=58.42\n", state) is None
    assert _parse_ffmpeg_telemetry("speed=2.40x\n", state) is None
    assert _parse_ffmpeg_telemetry("out_time_us=5000000\n", state) == 5_000_000
    assert state["fps"] == 58.4
    assert state["speed"] == 2.4

    seen: list[tuple[str, float | None, dict[str, float | None]]] = []

    def _cb3(stage: str, pct: float | None = None, metrics=None) -> None:
        seen.append((stage, pct, metrics))

    fake_stdout = io.StringIO("fps=60.0\nspeed=2.0x\nout_time_us=5000000\n")
    _read_ffmpeg_progress_lines(
        SimpleNamespace(stdout=fake_stdout, kill=lambda: None, wait=lambda **_kw: 0),  # type: ignore[arg-type]
        deadline=999_999_999.0,
        operation="test",
        denom=10_000,
        progress_callback=_cb3,
        stage="Encoding...",
        pct_start=8.0,
        pct_end=80.0,
    )
    assert len(seen) == 1
    assert seen[0][2]["fps"] == 60.0
    assert seen[0][2]["speed"] == 2.0
    assert seen[0][2]["eta_seconds"] == 2.0  # (10s - 5s) / 2.0x -> 2.5s rounded to 2.0

    # Legacy 2-arg callback still works without error.
    seen2: list[tuple[str, float | None]] = []
    _read_ffmpeg_progress_lines(
        SimpleNamespace(
            stdout=io.StringIO("fps=45.0\nspeed=1.5x\nout_time_us=5000000\n"),
            kill=lambda: None,
            wait=lambda **_kw: 0,
        ),  # type: ignore[arg-type]
        deadline=999_999_999.0,
        operation="test",
        denom=10_000,
        progress_callback=lambda s, p: seen2.append((s, p)),
        stage="Encoding...",
        pct_start=8.0,
        pct_end=80.0,
    )
    assert len(seen2) == 1
