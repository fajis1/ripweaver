import hashlib
import shutil
import struct
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mkv_episode_matcher.media.family_cli import app
from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    FamilyFilterError,
    FamilyRevision,
    Finding,
    Override,
    Span,
    build_edits,
    effective_edits,
    write_record,
)
from mkv_episode_matcher.media.family_render import render_family_mkv
from mkv_episode_matcher.media.family_words import (
    WordPolicy,
    WordTimeline,
    add_word_findings,
)


def _evidence(*findings: Finding, duration_ms=10_000, sha256="a" * 64):
    return FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256=sha256,
        duration_ms=duration_ms,
        audio_stream_index=1,
        completed_categories=("sexual_dialogue", "sexual_scene"),
        findings=findings,
    )


def _coordinates(edits):
    return [(edit.start_ms, edit.end_ms, edit.action) for edit in edits]


def test_restore_reveals_an_overlapping_mute_but_range_restore_removes_both():
    base = FamilyRevision(
        evidence=_evidence(
            Finding(
                finding_id="word",
                start_ms=2000,
                end_ms=2700,
                category="sexual_dialogue",
                uncertain=False,
            ),
            Finding(
                finding_id="exchange",
                start_ms=2200,
                end_ms=2900,
                category="sexual_dialogue",
                uncertain=True,
            ),
        )
    )
    assert _coordinates(effective_edits(base)) == [
        (2000, 2200, "mute"),
        (2200, 2900, "skip"),
    ]
    restored = base.revise(Override(finding_id="exchange", decision="restore"))
    assert _coordinates(effective_edits(restored)) == [(2000, 2700, "mute")]
    restored_span = base.revise(
        Override(decision="restore", span=Span(start_ms=2300, end_ms=2500))
    )
    assert _coordinates(effective_edits(restored_span)) == [
        (2000, 2200, "mute"),
        (2200, 2300, "skip"),
        (2500, 2900, "skip"),
    ]
    assert len(base.overrides) == 0


def test_incomplete_coverage_holds_output_but_empty_complete_plan_is_valid():
    evidence = _evidence()
    assert build_edits(FamilyRevision(evidence=evidence)) == ()
    with pytest.raises(FamilyFilterError, match="profanity"):
        build_edits(FamilyRevision(evidence=evidence, include_profanity=True))


def test_word_policy_uses_verified_boundaries_and_preserves_coverage():
    timeline = WordTimeline.model_validate({
        "mode": "family-filter-words",
        "schema_version": 1,
        "source_sha256": "a" * 64,
        "duration_ms": 10_000,
        "audio_stream_index": 1,
        "words": [
            {
                "text": "Invented",
                "start": 1.0,
                "end": 1.25,
                "nyraTiming": {"start": 1.0, "end": 1.25},
            },
            {
                "text": "Phrase!",
                "start": 1.3,
                "end": 1.5,
                "nyraTiming": {"start": 1.3, "end": 1.5},
            },
            {"text": "Invented phrase", "start": 5.0, "end": 5.75},
        ],
    })
    policy = WordPolicy.model_validate({
        "mode": "family-filter-word-policy",
        "schema_version": 1,
        "rules": [{"phrase": "invented phrase", "category": "sexual_dialogue"}],
    })
    evidence = add_word_findings(_evidence(), timeline, policy)
    assert _coordinates(build_edits(FamilyRevision(evidence=evidence))) == [
        (970, 1530, "mute"),
        (4500, 6250, "skip"),
    ]
    with pytest.raises(FamilyFilterError, match="same source and track"):
        add_word_findings(_evidence(sha256="b" * 64), timeline, policy)


def test_cli_requires_confirmation_and_the_exact_revision_before_media_access(tmp_path):
    evidence = tmp_path / "evidence.json"
    revision = tmp_path / "revision.json"
    write_record(evidence, _evidence())
    plan = CliRunner().invoke(app, ["plan", str(evidence), "--out", str(revision)])
    assert plan.exit_code == 0
    assert plan.stdout.strip() == hashlib.sha256(revision.read_bytes()).hexdigest()
    args = [
        "render",
        str(revision),
        "missing.mkv",
        "family.mkv",
        "--ffmpeg",
        "missing",
        "--ffprobe",
        "missing",
        "--revision-sha256",
        "0" * 64,
    ]
    unconfirmed = CliRunner().invoke(app, args)
    assert unconfirmed.exit_code == 1
    assert "authorize" in unconfirmed.stderr
    substituted = CliRunner().invoke(app, [*args, "--confirm-render"])
    assert substituted.exit_code == 1
    assert "digest did not match" in substituted.stderr


def _ffmpeg(executable: Path, *args: str) -> bytes:
    result = subprocess.run(
        [str(executable), "-nostdin", "-v", "error", "-xerror", *args],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return result.stdout


@pytest.mark.parametrize("cut", [False, True])
def test_synthetic_family_render_preserves_retained_frames_and_mutes_samples(
    tmp_path, cut
):
    executables = [shutil.which(name) for name in ("ffmpeg", "ffprobe")]
    if not all(executables):
        pytest.skip("FFmpeg and FFprobe are required for the generated-media check")
    ffmpeg, ffprobe = (Path(path) for path in executables)
    source = tmp_path / "synthetic.mkv"
    _ffmpeg(
        ffmpeg,
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=128x72:rate=24:duration=4",
        "-f",
        "lavfi",
        "-i",
        "aevalsrc=0.2|-0.2:s=48000:d=4:c=stereo",
        "-c:v",
        "ffv1",
        "-c:a",
        "pcm_s16le",
        "-n",
        str(source),
    )
    original = source.read_bytes()
    findings = [
        Finding(
            finding_id="word",
            start_ms=500,
            end_ms=750,
            category="sexual_dialogue",
            uncertain=False,
        )
    ]
    if cut:
        findings.append(
            Finding(
                finding_id="scene",
                start_ms=1000,
                end_ms=1750,
                category="sexual_scene",
                uncertain=True,
            )
        )
    evidence = _evidence(
        *findings, duration_ms=4000, sha256=hashlib.sha256(original).hexdigest()
    )
    target = tmp_path / "staging"
    target.mkdir()
    output = target / "family.mkv"
    revision = FamilyRevision(evidence=evidence)
    options = {
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "profile": "lossless",
        "confirm_render": True,
        "timeout": 30,
    }
    render_family_mkv(source, output, revision, **options)

    def frames(path):
        return [
            line.rsplit(b",", 1)[-1].strip()
            for line in _ffmpeg(
                ffmpeg, "-i", str(path), "-map", "0:v", "-f", "framemd5", "-"
            ).splitlines()
            if not line.startswith(b"#")
        ]

    source_frames = frames(source)
    assert frames(output) == (
        source_frames[:24] + source_frames[42:] if cut else source_frames
    )
    if not cut:
        hash_options = ("-map", "0:v", "-c:v", "copy", "-f", "hash", "-")
        assert _ffmpeg(ffmpeg, "-i", str(source), *hash_options) == _ffmpeg(
            ffmpeg, "-i", str(output), *hash_options
        )
    samples = _ffmpeg(ffmpeg, "-i", str(output), "-map", "0:a", "-f", "s16le", "-")
    assert len(samples) == (156_000 if cut else 192_000) * 4
    assert struct.unpack_from("<hh", samples, 23_999 * 4) == (6554, -6554)
    assert not any(samples[24_000 * 4 : 36_000 * 4])
    assert struct.unpack_from("<hh", samples, 36_000 * 4) == (6554, -6554)
    assert source.read_bytes() == original
    with pytest.raises(FamilyFilterError, match="already exists"):
        render_family_mkv(source, output, revision, **options)


def test_progress_parsers_and_render_callbacks(tmp_path):
    from mkv_episode_matcher.media.family_render import _parse_ffmpeg_progress_us
    from mkv_episode_matcher.media.handbrake import parse_handbrake_json_progress

    assert _parse_ffmpeg_progress_us("out_time_us=1500000\n") == 1_500_000
    assert _parse_ffmpeg_progress_us("out_time_ms=2500000\n") == 2_500_000
    assert _parse_ffmpeg_progress_us("out_time_us=N/A\n") is None
    assert _parse_ffmpeg_progress_us("out_time_us=-500\n") is None
    assert _parse_ffmpeg_progress_us("frame=12\n") is None

    assert parse_handbrake_json_progress('  "Progress": 0.425,') == pytest.approx(0.425)
    assert parse_handbrake_json_progress('  "Progress": 1.25,') is None
    assert parse_handbrake_json_progress('  "State": "WORKING"') is None

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and FFprobe required for synthetic progress test")
    ffmpeg, ffprobe = Path(ffmpeg), Path(ffprobe)
    source = tmp_path / "prog-src.mkv"
    _ffmpeg(
        ffmpeg,
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=64x64:rate=24:duration=2",
        "-f",
        "lavfi",
        "-i",
        "aevalsrc=0.1|-0.1:s=48000:d=2:c=stereo",
        "-c:v",
        "ffv1",
        "-c:a",
        "pcm_s16le",
        "-n",
        str(source),
    )
    evidence = _evidence(
        Finding(
            finding_id="m1",
            start_ms=500,
            end_ms=750,
            category="sexual_dialogue",
            uncertain=False,
        ),
        duration_ms=2000,
        sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    staging = tmp_path / "prog-staging"
    staging.mkdir()
    events: list[tuple[str, float | None]] = []

    def on_progress(stage: str, pct: float | None = None) -> None:
        events.append((stage, pct))

    render_family_mkv(
        source,
        staging / "family.mkv",
        FamilyRevision(evidence=evidence),
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        profile="lossless",
        confirm_render=True,
        timeout=30,
        progress_callback=on_progress,
    )
    pcts = [pct for _, pct in events if pct is not None]
    assert pcts
    assert all(0.0 <= p <= 96.0 for p in pcts)
    assert pcts == sorted(pcts)
    assert pcts[-1] == 96.0
    stages = {stage for stage, _ in events}
    assert "Verifying source integrity (SHA-256)..." in stages
    assert "Rendering Family MKV..." in stages
    assert "Verifying output decode..." in stages
    assert "Finalizing staged Family MKV..." in stages
