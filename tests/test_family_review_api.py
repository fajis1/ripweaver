from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from mkv_episode_matcher.backend.control_access import require_local_control
from mkv_episode_matcher.backend.family_review_store import FamilyReviewStore
from mkv_episode_matcher.backend.routers import family as family_router
from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    Finding,
    write_record,
)
from mkv_episode_matcher.media.family_render import _probe
from mkv_episode_matcher.media.family_words import WordTimeline


def _make_store(tmp_path: Path) -> FamilyReviewStore:
    return FamilyReviewStore(root=tmp_path / "orchestration")


def _write_fixtures(tmp_path: Path, *, with_source: bool = False):
    words_path = tmp_path / "words.private.json"
    evidence_path = tmp_path / "evidence.json"
    meta_path = tmp_path / "meta.safe.json"
    source_path: Path | None = None
    if with_source:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            pytest.skip("FFmpeg required for synthetic preview test")
        source_path = tmp_path / "sample.mkv"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-nostdin",
                "-n",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x90:rate=24:duration=6",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=6:sample_rate=48000",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                str(source_path),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
    digest = "a" * 64
    timeline = WordTimeline.model_validate({
        "mode": "family-filter-words",
        "schema_version": 1,
        "source_sha256": digest,
        "duration_ms": 6000,
        "audio_stream_index": 1,
        "words": [
            {"text": "alpha", "start": 0.5, "end": 0.9},
            {"text": "beta", "start": 1.2, "end": 1.6},
            {"text": "gamma", "start": 2.5, "end": 3.5},
            {"text": "delta", "start": 4.5, "end": 5.0},
        ],
    })
    evidence = FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256=digest,
        duration_ms=6000,
        audio_stream_index=1,
        completed_categories=("sexual_dialogue", "profanity"),
        findings=(
            Finding(
                finding_id="f-prof",
                category="profanity",
                start_ms=1200,
                end_ms=1600,
                uncertain=False,
            ),
            Finding(
                finding_id="f-sex",
                category="sexual_dialogue",
                start_ms=2500,
                end_ms=3500,
                uncertain=True,
            ),
        ),
    )
    write_record(words_path, timeline, compact=True)
    write_record(evidence_path, evidence)
    meta_path.write_text(
        json.dumps({
            "surviving_edits": [
                {"finding_id": "f-prof", "tier": "profanity_strong", "action": "mute"},
                {"finding_id": "f-sex", "tier": "ambiguous_innuendo", "action": "skip"},
            ]
        }),
        encoding="utf-8",
    )
    return words_path, evidence_path, meta_path, source_path


def test_family_router_requires_local_control():
    assert any(
        dep.dependency is require_local_control
        for dep in family_router.router.dependencies
    )
    request = Request({
        "type": "http",
        "method": "GET",
        "path": "/family/sessions",
        "headers": [
            (b"host", b"127.0.0.1:8000"),
            (b"origin", b"https://evil.example"),
        ],
        "client": ("127.0.0.1", 50000),
    })
    with pytest.raises(HTTPException) as caught:
        require_local_control(request)
    assert caught.value.status_code == 403


def test_family_review_lifecycle_and_immutable_revisions(tmp_path):
    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)

    summary = family_router.open_session(
        family_router.OpenSessionRequest(
            label="Fixture Movie",
            words_path=str(words_path),
            evidence_path=str(evidence_path),
            metadata_path=str(meta_path),
        ),
        store,
    )
    session_id = summary["session_id"]
    assert "words_path" not in summary
    assert "alpha" not in json.dumps(summary)
    assert summary["include_profanity"] is False
    assert summary["skip_count"] == 1

    listed = family_router.list_sessions(store)["sessions"]
    assert len(listed) == 1
    assert listed[0]["session_id"] == session_id

    detail = family_router.get_session(session_id, store)
    assert len(detail["words"]) == 4
    assert detail["session"]["available_tiers"] == [
        "ambiguous_innuendo",
        "profanity_strong",
    ]

    # Enable profanity
    detail = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(op="set_profanity", include_profanity=True),
        store,
    )
    assert detail["session"]["include_profanity"] is True
    assert detail["session"]["mute_count"] == 1

    # Override sexual dialogue from skip to mute with tightened bounds
    detail = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="override",
            finding_id="f-sex",
            decision="mute",
            start_ms=2600,
            end_ms=3400,
        ),
        store,
    )
    assert detail["session"]["skip_count"] == 0
    assert detail["session"]["mute_count"] == 2

    # Add a manual skip
    detail = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="add_manual",
            category="sexual_scene",
            action="skip",
            start_ms=4000,
            end_ms=4500,
        ),
        store,
    )
    assert detail["session"]["skip_count"] == 1

    # Toggle tier off
    detail = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="toggle_tier", tier="profanity_strong", enabled=False
        ),
        store,
    )
    assert detail["session"]["restored_count"] == 1

    # Restore range lifts manual skip
    detail = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="restore_range", start_ms=4000, end_ms=4500
        ),
        store,
    )
    assert detail["session"]["skip_count"] == 0

    # Earlier immutable revision files still exist and undo works
    revs = sorted((store.revisions_root / session_id).glob("revision-v*.json"))
    assert len(revs) == 6
    undone = family_router.revise_session(
        session_id, family_router.ReviseSessionRequest(op="undo"), store
    )
    assert undone["session"]["revision_version"] == 5
    assert undone["session"]["skip_count"] == 1


def test_family_preview_renders_original_and_edited_clips(tmp_path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        pytest.skip("FFprobe required for preview duration verification")
    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, source_path = _write_fixtures(
        tmp_path, with_source=True
    )
    opened = family_router.open_session(
        family_router.OpenSessionRequest(
            label="Preview Movie",
            words_path=str(words_path),
            evidence_path=str(evidence_path),
            metadata_path=str(meta_path),
            source_path=str(source_path),
        ),
        store,
    )
    session_id = opened["session_id"]
    family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(op="set_profanity", include_profanity=True),
        store,
    )

    orig = family_router.preview_clip(
        session_id, store, start_ms=0, end_ms=5500, mode="original"
    )
    edited = family_router.preview_clip(
        session_id, store, start_ms=0, end_ms=5500, mode="edited"
    )
    assert orig.media_type == "video/mp4"
    assert edited.media_type == "video/mp4"
    cached = sorted(store.preview_cache.glob("*.mp4"))
    assert len(cached) == 2
    durations = sorted(
        float(_probe(Path(ffprobe), path)["format"]["duration"]) for path in cached
    )
    # Edited clip removes 1.0s (2.5s..3.5s) from the 5.5s preview window.
    assert durations[0] == pytest.approx(4.5, abs=0.25)
    assert durations[1] == pytest.approx(5.5, abs=0.25)

    wave = family_router.waveform_peaks(
        session_id, store, start_ms=0, end_ms=5500, bins=120
    )
    assert len(wave["peaks"]) == 120
    assert max(wave["peaks"]) > 0
    assert all(0.0 <= p <= 1.0 for p in wave["peaks"])
    assert len(list(store.preview_cache.glob("wave-*.json"))) == 1


def test_align_window_writes_new_words_revision(tmp_path, monkeypatch):
    from mkv_episode_matcher.backend import family_review_store
    from mkv_episode_matcher.media.family_local_analysis import TimedWord

    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)
    fake_source = tmp_path / "fixture.mkv"
    fake_source.write_bytes(b"mkv")
    opened = store.open_local_session(
        label="Align Movie",
        words_path=words_path,
        evidence_path=evidence_path,
        metadata_path=meta_path,
        source_path=fake_source,
        ffprobe=None,
    )
    session_id = opened["session_id"]

    class FakeAnalysis:
        def __init__(self, **_kwargs):
            pass

        def align_spans(self, _source, _attempt, *, words, spans, padding_ms, **_kw):
            assert spans == [(1200, 1600)]
            assert padding_ms == 60_000
            return [
                TimedWord(w.text, w.start_ms + 10, w.end_ms + 10, True) for w in words
            ]

    monkeypatch.setattr(family_review_store, "LocalMovieAnalysis", FakeAnalysis)
    detail = store.align_window(
        session_id,
        start_ms=1200,
        end_ms=1600,
        padding_ms=60_000,
        ffmpeg=Path("ffmpeg"),
        timing_python=Path("python.exe"),
        snapshot=None,
    )
    assert detail["aligned_added"] == 4
    assert detail["aligned_total"] == 4
    assert all(word["aligned"] for word in detail["words"])
    # Original words file was never overwritten.
    assert len(list((store.revisions_root / session_id).glob("words-v*.json"))) == 1


def test_merge_evidence_and_render_approval_guards(tmp_path):
    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)
    fake_source = tmp_path / "src" / "movie.mkv"
    fake_source.parent.mkdir()
    fake_source.write_bytes(b"mkv")
    out_dir = tmp_path / "staging"
    out_dir.mkdir()
    out_mkv = out_dir / "movie-family.mkv"

    opened = store.open_local_session(
        label="Render Movie",
        words_path=words_path,
        evidence_path=evidence_path,
        metadata_path=meta_path,
        source_path=fake_source,
        ffprobe=None,
    )
    session_id = opened["session_id"]

    # Merge visual evidence while keeping existing findings
    visual_path = tmp_path / "visual.json"
    write_record(
        visual_path,
        FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256="a" * 64,
            duration_ms=6000,
            audio_stream_index=1,
            completed_categories=("sexual_scene",),
            findings=(
                Finding(
                    finding_id="vis-1",
                    category="sexual_scene",
                    start_ms=4200,
                    end_ms=4800,
                    uncertain=True,
                ),
            ),
        ),
    )
    merged = store.merge_evidence(session_id, evidence_path=visual_path)
    assert merged["added_findings"] == 1
    assert merged["session"]["incomplete_categories"] == []
    digest = merged["session"]["revision_sha256"]

    # Requires explicit confirmation and exact digest
    with pytest.raises(Exception, match="approval"):
        store.start_render(
            session_id,
            revision_sha256=digest,
            destination_path=out_mkv,
            profile="compatible",
            confirm_render=False,
            allow_incomplete=False,
            ffmpeg=Path("ffmpeg"),
            ffprobe=Path("ffprobe"),
        )
    with pytest.raises(Exception, match="digest"):
        store.start_render(
            session_id,
            revision_sha256="0" * 64,
            destination_path=out_mkv,
            profile="compatible",
            confirm_render=True,
            allow_incomplete=False,
            ffmpeg=Path("ffmpeg"),
            ffprobe=Path("ffprobe"),
        )

    called = []

    def fake_runner(source, dest, rev, **_kwargs):
        called.append((source, dest, len(rev.evidence.findings)))

    initial = store.start_render(
        session_id,
        revision_sha256=digest,
        destination_path=out_mkv,
        profile="compatible",
        confirm_render=True,
        allow_incomplete=False,
        ffmpeg=Path("ffmpeg"),
        ffprobe=Path("ffprobe"),
        runner=fake_runner,
    )
    assert initial["status"] == "running"
    import time

    for _ in range(40):
        status = store.get_render_status(session_id)
        if status["status"] != "running":
            break
        time.sleep(0.05)
    assert status["status"] == "completed"
    assert status["error"] is None
    assert len(called) == 1 and called[0][2] == 3


def test_family_modality_and_swallowing_encompassed_flags(tmp_path):
    store = _make_store(tmp_path)
    words_path, _, _, _ = _write_fixtures(tmp_path)
    digest = "a" * 64
    evidence_path = tmp_path / "swallow-evidence.json"
    write_record(
        evidence_path,
        FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256=digest,
            duration_ms=6000,
            audio_stream_index=1,
            completed_categories=("sexual_dialogue", "sexual_scene", "profanity"),
            findings=(
                Finding(
                    finding_id="main-skip",
                    category="sexual_scene",
                    start_ms=1000,
                    end_ms=1400,
                    uncertain=True,
                ),
                Finding(
                    finding_id="inside-mute",
                    category="sexual_dialogue",
                    start_ms=1500,
                    end_ms=1800,
                    uncertain=False,
                ),
                Finding(
                    finding_id="inside-kept",
                    category="sexual_dialogue",
                    start_ms=1900,
                    end_ms=2200,
                    uncertain=False,
                ),
                Finding(
                    finding_id="inside-skip",
                    category="sexual_scene",
                    start_ms=2300,
                    end_ms=2600,
                    uncertain=True,
                ),
                Finding(
                    finding_id="inside-prof-disabled",
                    category="profanity",
                    start_ms=1600,
                    end_ms=1700,
                    uncertain=False,
                ),
                Finding(
                    finding_id="partial-overlap",
                    category="sexual_dialogue",
                    start_ms=2800,
                    end_ms=3400,
                    uncertain=False,
                ),
            ),
        ),
    )
    opened = family_router.open_session(
        family_router.OpenSessionRequest(
            label="Swallow Movie",
            words_path=str(words_path),
            evidence_path=str(evidence_path),
        ),
        store,
    )
    session_id = opened["session_id"]

    detail = family_router.get_session(session_id, store)
    modalities = {row["finding_id"]: row["modality"] for row in detail["findings"]}
    assert modalities["main-skip"] == "video"
    assert modalities["inside-skip"] == "video"
    assert modalities["inside-mute"] == "audio"
    assert modalities["inside-prof-disabled"] == "audio"

    # Keep one inside finding and give the inside mute an override to verify override cleanup.
    family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="override", finding_id="inside-kept", decision="restore"
        ),
        store,
    )
    family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="override", finding_id="inside-mute", decision="mute"
        ),
        store,
    )

    # Expanding a mute over [1200, 2700] swallows inside-mute and inside-kept,
    # leaves inside-skip (video skip) and disabled profanity untouched.
    mute_target = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="add_manual",
            category="sexual_dialogue",
            action="mute",
            start_ms=1450,
            end_ms=2700,
        ),
        store,
    )
    assert mute_target["swallowed_count"] == 2
    assert mute_target["swallowed_ids"] == ["inside-kept", "inside-mute"]
    remaining_ids = {row["finding_id"] for row in mute_target["findings"]}
    assert "inside-skip" in remaining_ids
    assert "inside-prof-disabled" in remaining_ids
    assert "partial-overlap" in remaining_ids

    # Undo restores the swallowed findings immediately.
    undone_mute = family_router.revise_session(
        session_id, family_router.ReviseSessionRequest(op="undo"), store
    )
    assert undone_mute["swallowed_count"] == 0
    assert {row["finding_id"] for row in undone_mute["findings"]} == {
        "main-skip",
        "inside-mute",
        "inside-kept",
        "inside-skip",
        "inside-prof-disabled",
        "partial-overlap",
    }

    # Expanding main-skip over [1000, 3000] swallows mute, kept, and skip inside it,
    # while leaving partial-overlap (ends at 3400) and disabled profanity untouched.
    swallowed = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="override",
            finding_id="main-skip",
            decision="skip",
            start_ms=1000,
            end_ms=3000,
        ),
        store,
    )
    assert swallowed["swallowed_count"] == 3
    assert swallowed["swallowed_ids"] == [
        "inside-kept",
        "inside-mute",
        "inside-skip",
    ]
    assert {row["finding_id"] for row in swallowed["findings"]} == {
        "main-skip",
        "inside-prof-disabled",
        "partial-overlap",
    }

    # Undo restores everything back to pre-swallow state.
    undone_skip = family_router.revise_session(
        session_id, family_router.ReviseSessionRequest(op="undo"), store
    )
    assert {row["finding_id"] for row in undone_skip["findings"]} == {
        "main-skip",
        "inside-mute",
        "inside-kept",
        "inside-skip",
        "inside-prof-disabled",
        "partial-overlap",
    }

    # add_manual with action="skip" also swallows encompassed findings.
    manual = family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="add_manual",
            category="sexual_scene",
            action="skip",
            start_ms=900,
            end_ms=2700,
        ),
        store,
    )
    assert manual["swallowed_count"] == 4
    assert manual["swallowed_ids"] == [
        "inside-kept",
        "inside-mute",
        "inside-skip",
        "main-skip",
    ]
    undone_manual = family_router.revise_session(
        session_id, family_router.ReviseSessionRequest(op="undo"), store
    )
    assert len(undone_manual["findings"]) == 6


def _scan_words(path: Path, aligned: set[int]) -> None:
    rows = []
    for index, (text, start, end) in enumerate([
        ("alpha", 0.5, 0.9),
        ("beta", 1.2, 1.6),
        ("gamma", 2.5, 3.5),
        ("delta", 4.5, 5.0),
    ]):
        row: dict = {"text": text, "start": start, "end": end}
        if index in aligned:
            row["nyraTiming"] = {"start": start, "end": end}
        rows.append(row)
    write_record(
        path,
        WordTimeline.model_validate({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "a" * 64,
            "duration_ms": 6000,
            "audio_stream_index": 1,
            "words": rows,
        }),
        compact=True,
    )


def _scan_evidence(path: Path, categories: tuple, findings: tuple) -> None:
    write_record(
        path,
        FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256="a" * 64,
            duration_ms=6000,
            audio_stream_index=1,
            completed_categories=categories,
            findings=findings,
        ),
    )


def test_discover_and_open_or_sync_local_scans(tmp_path):
    scans = tmp_path / "scans"
    folder = scans / "movie-a" / "dialogue-v1"
    folder.mkdir(parents=True)
    ignored = scans / "pytest-ignore-me"
    ignored.mkdir()
    dialogue = ("sexual_dialogue", "profanity")
    sex = Finding(
        finding_id="f-sex",
        category="sexual_dialogue",
        start_ms=2500,
        end_ms=3500,
        uncertain=True,
    )
    prof = Finding(
        finding_id="f-prof",
        category="profanity",
        start_ms=1200,
        end_ms=1600,
        uncertain=False,
    )
    _scan_words(folder / "words.private.json", {0})
    _scan_words(folder / "words.refined-60s.json", {0, 1, 2})
    _scan_words(ignored / "words.refined.json", {0, 1, 2, 3})
    _scan_evidence(
        folder / "qwen8b-dialogue-candidates.json",
        dialogue,
        (
            Finding(
                finding_id="f-cand",
                category="sexual_dialogue",
                start_ms=100,
                end_ms=200,
                uncertain=True,
            ),
        ),
    )
    _scan_evidence(folder / "bonsai-dialogue-refined-60s.json", dialogue, (sex, prof))
    _scan_evidence(
        folder / "qwen8b-visual-evidence.json",
        ("sexual_scene",),
        (
            Finding(
                finding_id="vis-1",
                category="sexual_scene",
                start_ms=4200,
                end_ms=4800,
                uncertain=True,
            ),
        ),
    )
    meta_path = folder / "bonsai-adjudication.safe.json"
    meta_path.write_text(
        json.dumps({
            "surviving_edits": [
                {"finding_id": "f-prof", "tier": "profanity_strong", "action": "mute"},
                {"finding_id": "f-sex", "tier": "ambiguous_innuendo", "action": "skip"},
            ]
        }),
        encoding="utf-8",
    )
    (folder / "words.metrics.json").write_text(
        json.dumps({
            "mode": "family-full-transcript-metrics",
            "media_id": "sample-movie-2007",
            "duration_ms": 6000,
            "audio_stream_index": 1,
        }),
        encoding="utf-8",
    )
    fake_source = tmp_path / "src" / "movie.mkv"
    fake_source.parent.mkdir()
    fake_source.write_bytes(b"mkv")

    store = FamilyReviewStore(root=tmp_path / "orch", scan_roots=[scans])
    found = family_router.discover_scans(store)["scans"]
    assert len(found) == 1
    scan = found[0]
    assert scan["label"] == "Sample Movie 2007"
    assert scan["aligned_word_count"] == 3
    assert scan["audio_finding_count"] == 2
    assert scan["video_finding_count"] == 1
    assert set(scan["completed_categories"]) == {
        "sexual_dialogue",
        "profanity",
        "sexual_scene",
    }
    assert scan["has_metadata"] is True
    assert scan["existing_session_id"] is None
    assert str(tmp_path) not in json.dumps(found)
    assert "words.refined" not in json.dumps(found)

    # Simulate the user's older dialogue-only session with a Keep decision.
    opened = store.open_local_session(
        label="Older Session",
        words_path=folder / "words.private.json",
        evidence_path=folder / "bonsai-dialogue-refined-60s.json",
        metadata_path=meta_path,
        source_path=fake_source,
        ffprobe=None,
    )
    session_id = opened["session_id"]
    family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="override", finding_id="f-sex", decision="restore"
        ),
        store,
    )
    scan = family_router.discover_scans(store)["scans"][0]
    assert scan["existing_session_id"] == session_id
    assert scan["has_updates_for_existing"] is True
    assert "+1 video flag" in scan["update_summary"]
    assert "+2 Nyra-aligned words" in scan["update_summary"]
    assert scan["has_source_mkv"] is True

    synced = family_router.open_discovered(
        family_router.OpenDiscoveredRequest(bundle_id=scan["bundle_id"], mode="sync"),
        store,
    )
    assert synced["session"]["session_id"] == session_id
    assert "+1 video flag" in synced["synced_updates"]
    assert synced["session"]["incomplete_categories"] == []
    by_id = {row["finding_id"]: row for row in synced["findings"]}
    assert set(by_id) == {"f-sex", "f-prof", "vis-1"}
    assert by_id["f-sex"]["decision"] == "restore"
    assert sum(word["aligned"] for word in synced["words"]) == 3
    assert (
        family_router.discover_scans(store)["scans"][0]["has_updates_for_existing"]
        is False
    )
    undone = family_router.revise_session(
        session_id, family_router.ReviseSessionRequest(op="undo"), store
    )
    assert {row["finding_id"] for row in undone["findings"]} == {"f-sex", "f-prof"}
    assert undone["session"]["incomplete_categories"] == ["sexual_scene"]

    fresh = store.open_discovered_scan(scan["bundle_id"], mode="fresh")
    assert fresh["session"]["session_id"] != session_id
    assert fresh["session"]["revision_version"] == 1
    assert fresh["session"]["label"] == "Sample Movie 2007 (copy)"
    assert fresh["session"]["has_source_preview"] is True
    assert {row["finding_id"] for row in fresh["findings"]} == {
        "f-sex",
        "f-prof",
        "vis-1",
    }
    with pytest.raises(Exception, match="not found"):
        store.open_discovered_scan("0" * 16)


def _make_render_fixture(tmp_path: Path, *, width: int = 160, height: int = 90):
    import hashlib

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and FFprobe required for profile render test")
    src_dir = tmp_path / f"src-{width}x{height}"
    src_dir.mkdir(exist_ok=True)
    source_path = src_dir / "sample.mkv"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate=24:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=4:sample_rate=48000",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-metadata:s:a:0",
            "language=eng",
            str(source_path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
    probe = _probe(Path(ffprobe), source_path)
    duration_ms = round(float(probe["format"]["duration"]) * 1000)
    evidence = FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256=digest,
        duration_ms=duration_ms,
        audio_stream_index=1,
        completed_categories=("sexual_dialogue", "sexual_scene", "profanity"),
        findings=(
            Finding(
                finding_id="m-1",
                category="sexual_dialogue",
                start_ms=500,
                end_ms=900,
                uncertain=False,
            ),
            Finding(
                finding_id="s-1",
                category="sexual_scene",
                start_ms=2000,
                end_ms=3000,
                uncertain=True,
            ),
        ),
    )
    return Path(ffmpeg), Path(ffprobe), source_path, evidence


def test_render_family_with_profile_single_and_two_pass(tmp_path):
    from mkv_episode_matcher.media.family_filter import FamilyRevision
    from mkv_episode_matcher.media.family_render import render_family_with_profile
    from mkv_episode_matcher.media.handbrake import HandBrakeError, HandBrakeProfile

    ffmpeg, ffprobe, source_path, evidence = _make_render_fixture(tmp_path)
    revision = FamilyRevision(evidence=evidence, include_profanity=True)

    # 1-pass direct FFmpeg render matching a RipWeaver profile (x264 for CPU tests)
    out_dir = tmp_path / "out-1pass"
    out_dir.mkdir()
    out_single = out_dir / "movie-family.mkv"
    single_profile = HandBrakeProfile(
        encoder="x264",
        encoder_preset="ultrafast",
        quality=24.0,
        selective_decomb=False,
        audio_primary_layout="stereo",
        audio_secondary_layout="none",
    )
    render_family_with_profile(
        source_path,
        out_single,
        revision,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        handbrake_profile=single_profile,
        pipeline_mode="single_pass_ffmpeg",
        confirm_render=True,
    )
    assert out_single.is_file()
    assert not out_single.with_suffix(".family-work").exists()
    probed = _probe(ffprobe, out_single)
    video_stream = next(s for s in probed["streams"] if s["codec_type"] == "video")
    audio_streams = [s for s in probed["streams"] if s["codec_type"] == "audio"]
    assert video_stream["codec_name"] == "h264"
    assert len(audio_streams) == 1
    assert audio_streams[0]["codec_name"] == "aac"
    assert int(audio_streams[0]["channels"]) == 2
    out_ms = round(float(probed["format"]["duration"]) * 1000)
    assert out_ms == pytest.approx(evidence.duration_ms - 1000, abs=200)

    # 2-pass lossless FFV1 -> HandBrakeCLI (fake runner) verifies intermediate + cleanup
    fake_hb = tmp_path / "HandBrakeCLI.exe"
    fake_hb.write_bytes(b"hb")
    out_two_dir = tmp_path / "out-2pass"
    out_two_dir.mkdir()
    out_two = out_two_dir / "movie-family.mkv"
    two_profile = HandBrakeProfile(
        encoder="x264",
        encoder_preset="ultrafast",
        quality=24.0,
        selective_decomb=True,
        content_kind="live_action",
        nlmeans_preset="ultralight",
        nlmeans_tune="film",
        audio_primary_layout="stereo",
        audio_secondary_layout="5.1",
    )
    seen: list[tuple] = []
    stages: list[str] = []

    def fake_hb_runner(_exec, _probe_bin, job, _run_dir, **_kw):
        inter = _probe(ffprobe, job.source)
        inter_video = next(s for s in inter["streams"] if s["codec_type"] == "video")
        assert inter_video["codec_name"] == "ffv1"
        seen.append((
            job.profile.nlmeans_preset,
            job.profile.content_kind,
            job.profile.selective_decomb,
            job.profile.audio_track,
            job.profile.audio_language,
            job.profile.retain_subtitles,
            job.profile.audio_secondary_layout,
        ))
        job.destination.write_bytes(b"ok")

    render_family_with_profile(
        source_path,
        out_two,
        revision,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        handbrake_profile=two_profile,
        pipeline_mode="two_pass_handbrake",
        handbrake_executable=fake_hb,
        confirm_render=True,
        progress_callback=stages.append,
        handbrake_runner=fake_hb_runner,
    )
    assert out_two.is_file()
    assert not out_two.with_suffix(".family-work").exists()
    assert seen == [("ultralight", "live_action", True, 1, "default", False, "none")]
    pass1_idx = next(i for i, s in enumerate(stages) if s.startswith("Pass 1/2:"))
    pass2_idx = next(i for i, s in enumerate(stages) if s.startswith("Pass 2/2:"))
    assert pass1_idx < pass2_idx
    assert stages[-1] == "Finalizing staged Family MKV..."

    # Failure in Pass 2 preserves .family-work for inspection
    out_fail_dir = tmp_path / "out-fail"
    out_fail_dir.mkdir()
    out_fail = out_fail_dir / "movie-family.mkv"

    def failing_hb_runner(*_args, **_kwargs):
        raise HandBrakeError("Simulated encoder error")

    with pytest.raises(Exception, match="HandBrake pass failed"):
        render_family_with_profile(
            source_path,
            out_fail,
            revision,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            handbrake_profile=two_profile,
            pipeline_mode="two_pass_handbrake",
            handbrake_executable=fake_hb,
            confirm_render=True,
            handbrake_runner=failing_hb_runner,
        )
    assert out_fail.with_suffix(".family-work").is_dir()


def test_render_options_resolution_defaults_and_nlmeans_guard(tmp_path):
    from types import SimpleNamespace

    from mkv_episode_matcher.backend import family_review_store as frs
    from mkv_episode_matcher.media.handbrake import HandBrakeProfile
    from mkv_episode_matcher.media.handbrake_profiles import (
        HandBrakeProfileStore,
        StoredHandBrakeProfile,
    )

    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)
    fake_source = tmp_path / "src-opt" / "movie.mkv"
    fake_source.parent.mkdir()
    fake_source.write_bytes(b"mkv")
    opened = store.open_local_session(
        label="Options Movie",
        words_path=words_path,
        evidence_path=evidence_path,
        metadata_path=meta_path,
        source_path=fake_source,
        ffprobe=None,
    )
    session_id = opened["session_id"]

    class FakeProfileStore(HandBrakeProfileStore):
        def __init__(self):
            pass

        def list(self):
            return (
                StoredHandBrakeProfile(
                    "balanced-custom",
                    "AMD VCN Balanced Custom",
                    False,
                    HandBrakeProfile(
                        encoder="vce_h265",
                        encoder_preset="quality",
                        quality=26.0,
                        quality_1080p=24.0,
                        nlmeans_preset=None,
                    ),
                ),
                StoredHandBrakeProfile(
                    "balanced-custom-480",
                    "AMD VCN Balanced 480",
                    False,
                    HandBrakeProfile(
                        encoder="vce_h265",
                        encoder_preset="quality",
                        quality=26.0,
                        quality_480p=26.0,
                        content_kind="live_action",
                        nlmeans_preset="ultralight",
                        nlmeans_tune="film",
                    ),
                ),
            )

    cfg = SimpleNamespace(
        default_handbrake_profile="balanced-custom",
        default_handbrake_profile_480p="balanced-custom-480",
        default_handbrake_profile_720p=None,
        default_handbrake_profile_1080p=None,
        default_handbrake_profile_2160p=None,
    )
    orig_probe = frs._probe
    try:
        # 1080p progressive -> balanced-custom + single_pass_ffmpeg
        frs._probe = lambda _exe, _p: {
            "streams": [
                {"codec_type": "video", "height": 1080, "field_order": "progressive"}
            ]
        }
        opts_hd = store.get_render_options(
            session_id,
            ffprobe=Path("ffprobe"),
            config=cfg,
            profile_store=FakeProfileStore(),
            handbrake_available=True,
        )
        assert opts_hd["source_resolution_tier"] == "1080p"
        assert opts_hd["is_dvd_or_interlaced"] is False
        assert opts_hd["default_handbrake_profile_id"] == "balanced-custom"
        assert opts_hd["recommended_pipeline"] == "single_pass_ffmpeg"

        # 480p DVD -> balanced-custom-480 + two_pass_handbrake
        frs._probe = lambda _exe, _p: {
            "streams": [{"codec_type": "video", "height": 480, "field_order": "tt"}]
        }
        opts_dvd = store.get_render_options(
            session_id,
            ffprobe=Path("ffprobe"),
            config=cfg,
            profile_store=FakeProfileStore(),
            handbrake_available=True,
        )
        assert opts_dvd["source_resolution_tier"] == "480p"
        assert opts_dvd["is_dvd_or_interlaced"] is True
        assert opts_dvd["default_handbrake_profile_id"] == "balanced-custom-480"
        assert opts_dvd["recommended_pipeline"] == "two_pass_handbrake"
    finally:
        frs._probe = orig_probe

    # NLMeans + single_pass_ffmpeg is rejected cleanly before launching work
    out_dir = tmp_path / "out-guard"
    out_dir.mkdir()
    digest = store.get_session_detail(session_id)["session"]["revision_sha256"]
    with pytest.raises(Exception, match="NLMeans"):
        store.start_render(
            session_id,
            revision_sha256=digest,
            destination_path=out_dir / "movie-family.mkv",
            profile="compatible",
            confirm_render=True,
            allow_incomplete=True,
            ffmpeg=Path("ffmpeg"),
            ffprobe=Path("ffprobe"),
            render_mode="single_pass_ffmpeg",
            handbrake_profile=HandBrakeProfile(
                content_kind="live_action",
                nlmeans_preset="ultralight",
                nlmeans_tune="film",
            ),
        )


def test_family_render_moves_verified_output_to_jellyfin(tmp_path):
    import time
    from types import SimpleNamespace

    from mkv_episode_matcher.backend import family_review_store as frs
    from mkv_episode_matcher.backend.family_review_store import (
        _resolve_jellyfin_destination,
    )
    from mkv_episode_matcher.media.handbrake import HandBrakeProfile
    from mkv_episode_matcher.media.handbrake_profiles import (
        HandBrakeProfileStore,
        StoredHandBrakeProfile,
    )

    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)
    src_dir = tmp_path / "staging" / "title-004"
    src_dir.mkdir(parents=True)
    fake_source = src_dir / "movie.mkv"
    fake_source.write_bytes(b"original-movie-bytes")
    movie_root = tmp_path / "Movies"
    movie_root.mkdir()
    tv_root = tmp_path / "TV Shows"
    tv_root.mkdir()

    opened = store.open_local_session(
        label="Transformers 2007 Pilot",
        words_path=words_path,
        evidence_path=evidence_path,
        metadata_path=meta_path,
        source_path=fake_source,
        ffprobe=None,
    )
    session_id = opened["session_id"]
    cfg = SimpleNamespace(
        default_handbrake_profile="balanced-custom",
        default_handbrake_profile_480p=None,
        default_handbrake_profile_720p=None,
        default_handbrake_profile_1080p=None,
        default_handbrake_profile_2160p=None,
        jellyfin_movie_root=movie_root,
        jellyfin_tv_root=tv_root,
    )

    class FakeProfiles(HandBrakeProfileStore):
        def __init__(self):
            pass

        def list(self):
            return (
                StoredHandBrakeProfile(
                    "balanced-custom",
                    "AMD VCN Balanced Custom",
                    False,
                    HandBrakeProfile(encoder="vce_h265", encoder_preset="quality"),
                ),
            )

    orig_probe = frs._probe
    try:
        frs._probe = lambda _exe, _p: {
            "streams": [
                {"codec_type": "video", "height": 1080, "field_order": "progressive"}
            ]
        }
        opts = store.get_render_options(
            session_id,
            ffprobe=Path("ffprobe"),
            config=cfg,
            profile_store=FakeProfiles(),
            handbrake_available=True,
        )
    finally:
        frs._probe = orig_probe

    assert opts["default_destination_mode"] == "jellyfin"
    assert opts["jellyfin_movie_available"] is True
    assert opts["jellyfin_movie_folder_name"] == "Movies"
    assert opts["suggested_title"] == "Transformers"
    assert opts["suggested_year"] == "2007"
    assert opts["suggested_edition"] == "Family 1080p"
    assert str(tmp_path) not in json.dumps(opts)

    jf_target, jf_root, dest_rel = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title=opts["suggested_title"],
        year=opts["suggested_year"],
        edition=opts["suggested_edition"],
    )
    assert (
        dest_rel == "Movies/Transformers (2007)/Transformers (2007) - Family 1080p.mkv"
    )

    digest = store.get_session_detail(session_id)["session"]["revision_sha256"]
    staged_paths: list[Path] = []

    def fake_runner(_source, dest, _rev, **_kwargs):
        assert dest.parent != fake_source.parent
        assert jf_root not in dest.parents
        staged_paths.append(dest)
        dest.write_bytes(b"verified-family-mkv")

    store.start_render(
        session_id,
        revision_sha256=digest,
        profile="compatible",
        confirm_render=True,
        allow_incomplete=True,
        ffmpeg=Path("ffmpeg"),
        ffprobe=Path("ffprobe"),
        runner=fake_runner,
        jellyfin_destination=jf_target,
        jellyfin_root=jf_root,
        destination_relative=dest_rel,
    )
    for _ in range(40):
        status = store.get_render_status(session_id)
        if status["status"] != "running":
            break
        time.sleep(0.05)

    assert status["status"] == "completed"
    assert status["destination_relative"] == dest_rel
    assert jf_target.read_bytes() == b"verified-family-mkv"
    assert fake_source.read_bytes() == b"original-movie-bytes"
    assert len(staged_paths) == 1 and not staged_paths[0].parent.exists()

    # Refuses to overwrite an existing edition in Jellyfin
    with pytest.raises(Exception, match="already exists"):
        _resolve_jellyfin_destination(
            config=cfg,
            media_kind="movie",
            title="Transformers",
            year="2007",
            edition="Family 1080p",
        )

    # TV show destination resolves under Season XX
    tv_target, _tv_root, tv_rel = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="tv",
        title="Sample Series",
        year=None,
        edition="Family 480p",
        season=2,
        episode_id="s02e03",
    )
    assert (
        tv_rel
        == "TV Shows/Sample Series/Season 02/Sample Series - S02E03 - Family 480p.mkv"
    )
    assert tv_target.parent == tv_root / "Sample Series" / "Season 02"


def test_render_status_tracks_percentage_and_completion(tmp_path):
    import threading
    import time

    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)
    fake_source = tmp_path / "src" / "movie.mkv"
    fake_source.parent.mkdir()
    fake_source.write_bytes(b"mkv")
    out_dir = tmp_path / "staging"
    out_dir.mkdir()
    out_mkv = out_dir / "movie-family.mkv"

    opened = store.open_local_session(
        label="Progress Movie",
        words_path=words_path,
        evidence_path=evidence_path,
        metadata_path=meta_path,
        source_path=fake_source,
        ffprobe=None,
    )
    session_id = opened["session_id"]
    idle = store.get_render_status(session_id)
    assert idle["status"] == "idle"
    assert idle["progress_pct"] == 0.0
    assert idle["updated_at"] is None

    digest = store.get_session_detail(session_id)["session"]["revision_sha256"]
    entered = threading.Event()
    release = threading.Event()

    def fake_runner(_source, _dest, _rev, *, progress_callback=None, **_kwargs):
        assert progress_callback is not None
        progress_callback("Encoding Family MKV...", 42.34)
        entered.set()
        release.wait(timeout=5)
        progress_callback("Finalizing staged Family MKV...", 96.0)

    initial = store.start_render(
        session_id,
        revision_sha256=digest,
        destination_path=out_mkv,
        profile="compatible",
        confirm_render=True,
        allow_incomplete=True,
        ffmpeg=Path("ffmpeg"),
        ffprobe=Path("ffprobe"),
        runner=fake_runner,
    )
    assert initial["progress_pct"] == 0.0
    assert initial["stage"] == "Starting Family render..."
    assert initial["updated_at"] is not None

    assert entered.wait(timeout=5)
    mid = store.get_render_status(session_id)
    assert mid["status"] == "running"
    assert mid["stage"] == "Encoding Family MKV..."
    assert mid["progress_pct"] == 42.3
    assert mid["updated_at"] is not None

    release.set()
    for _ in range(40):
        status = store.get_render_status(session_id)
        if status["status"] != "running":
            break
        time.sleep(0.05)

    assert status["status"] == "completed"
    assert status["stage"] == "Completed"
    assert status["progress_pct"] == 100.0
    assert status["updated_at"] is not None

    refreshed = store.list_sessions()[0]
    assert refreshed["archived"] is True
    assert refreshed["completed_at"] is not None
    assert refreshed["completed_revision_sha256"] == digest

    unarchived = family_router.archive_session(
        session_id,
        family_router.ArchiveSessionRequest(archived=False),
        store,
    )
    assert unarchived["archived"] is False
    assert store.list_sessions()[0]["archived"] is False

    rearchived = family_router.archive_session(
        session_id,
        family_router.ArchiveSessionRequest(archived=True),
        store,
    )
    assert rearchived["archived"] is True
    assert store.find_session_for_binding(source_path=fake_source) == session_id


def test_render_preview_clip_uses_and_reuses_cached_stems(tmp_path):
    from mkv_episode_matcher.media.family_audio_stem import StemAudioOptions
    from mkv_episode_matcher.media.family_words import WordTiming

    ffmpeg, ffprobe, source_path, evidence = _make_render_fixture(tmp_path)
    words = WordTimeline(
        mode="family-filter-words",
        schema_version=1,
        source_sha256=evidence.source_sha256,
        duration_ms=evidence.duration_ms,
        audio_stream_index=evidence.audio_stream_index,
        words=(WordTiming(text="word", start=0.5, end=0.9),),
    )
    words_path = tmp_path / "words.json"
    ev_path = tmp_path / "ev.json"
    write_record(words_path, words)
    write_record(ev_path, evidence)

    store = FamilyReviewStore(root=tmp_path / "orch")
    opened = store.open_local_session(
        label="Stem Preview Movie",
        words_path=words_path,
        evidence_path=ev_path,
        metadata_path=None,
        source_path=source_path,
        ffprobe=ffprobe,
    )
    session_id = opened["session_id"]

    sep_calls = 0

    class _CountingSep:
        model_filename = "unit-test-stem.onnx"

        def separate(self, audio, sample_rate):
            return self.separate_batch([(audio, sample_rate)])[0]

        def separate_batch(self, items):
            nonlocal sep_calls
            sep_calls += 1
            return [(a * 0.5, a * 0.5, sr) for a, sr in items]

    opts = StemAudioOptions(
        mode="stem",
        surround_mode="center_only",
        fade_ms=20,
        separator=_CountingSep(),
    )
    clip1 = store.render_preview_clip(
        session_id,
        start_ms=0,
        end_ms=1800,
        mode="edited",
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        stem_options=opts,
    )
    assert clip1.is_file() and clip1.stat().st_size > 0
    assert sep_calls == 1

    # Tweak the mute trim handle within the same preview window: stems must be reused!
    family_router.revise_session(
        session_id,
        family_router.ReviseSessionRequest(
            op="override",
            finding_id="m-1",
            decision="mute",
            start_ms=550,
            end_ms=950,
        ),
        store,
    )
    clip2 = store.render_preview_clip(
        session_id,
        start_ms=0,
        end_ms=1800,
        mode="edited",
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        stem_options=opts,
    )
    assert clip2.is_file() and clip2.stat().st_size > 0
    assert sep_calls == 1
    assert clip2 != clip1


def test_external_ai_check_endpoint_probes_audio_sep():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from mkv_episode_matcher.backend.routers.system import (
        ExternalAICheckRequest,
        check_external_ai_servers,
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                body = json.dumps({"ok": True, "sleeping": True}).encode()
            elif self.path == "/v1/models":
                body = json.dumps({"data": [{"id": "bs-roformer-v1"}]}).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        result = check_external_ai_servers(
            ExternalAICheckRequest(external_audio_sep_url=url)
        )
        assert result["audio_sep"] is not None
        assert result["audio_sep"]["reachable"] is True
        assert result["audio_sep"]["sleeping"] is True
        assert "bs-roformer-v1" in result["audio_sep"]["models"]
    finally:
        server.shutdown()
        server.server_close()


def test_validate_executable_paths_allows_sep_python_when_backend_remote(tmp_path):
    from mkv_episode_matcher.backend.routers.system import _validate_executable_paths
    from mkv_episode_matcher.core.models import Config

    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    cfg = Config(
        family_audio_sep_python=fake_py,
        family_audio_sep_backend="remote",
        family_audio_sep_model="UVR-MDX-NET-Voc_FT.onnx",
    )
    errors = _validate_executable_paths(cfg)
    assert "family_audio_sep_python" not in errors


@pytest.mark.parametrize(
    ("label", "tier", "expected_title", "expected_year", "expected_edition"),
    [
        (
            "Transformers Revenge of the Fallen - widescreen 1920x800",
            "1080p",
            "Transformers Revenge of the Fallen",
            "",
            "Family 1080p",
        ),
        (
            "Transformers - Dark of the Moon - 800p",
            "1080p",
            "Transformers - Dark of the Moon",
            "",
            "Family 1080p",
        ),
        (
            "Transformers (2007) - 1080p",
            "1080p",
            "Transformers",
            "2007",
            "Family 1080p",
        ),
        (
            "2001 A Space Odyssey (1968)",
            "1080p",
            "2001 A Space Odyssey",
            "1968",
            "Family 1080p",
        ),
        ("1917", "1080p", "1917", "", "Family 1080p"),
        ("1917 (2019)", "1080p", "1917", "2019", "Family 1080p"),
        ("Blade Runner 2049", "2160p", "Blade Runner 2049", "", "Family 2160p"),
        (
            "Blade Runner 2049 (2017)",
            "2160p",
            "Blade Runner 2049",
            "2017",
            "Family 2160p",
        ),
        (
            "The Three Musketeers (1993) - pt1 - 1080p",
            "1080p",
            "The Three Musketeers",
            "1993",
            "Family 1080p",
        ),
    ],
)
def test_suggest_jellyfin_fields_handles_resolutions_and_years(
    label, tier, expected_title, expected_year, expected_edition
):
    from mkv_episode_matcher.backend.family_review_store import _suggest_jellyfin_fields

    assert _suggest_jellyfin_fields(label, tier) == (
        expected_title,
        expected_year,
        expected_edition,
    )


def test_resolve_jellyfin_destination_matches_existing_folders_and_sanitizes(tmp_path):
    from types import SimpleNamespace

    from mkv_episode_matcher.backend.family_review_store import (
        _resolve_jellyfin_destination,
    )

    movie_root = tmp_path / "Movies"
    tv_root = tmp_path / "TV Shows"
    movie_root.mkdir()
    tv_root.mkdir()
    (movie_root / "Transformers - Dark of the Moon").mkdir()
    (movie_root / "Transformers (2007)").mkdir()
    (movie_root / "The Lion King (1994)").mkdir()
    (movie_root / "The Lion King (2019)").mkdir()
    (tv_root / "Sample Series (2008)").mkdir()

    cfg = SimpleNamespace(jellyfin_movie_root=movie_root, jellyfin_tv_root=tv_root)

    # Dirty resolution suffix still lands inside the existing yearless movie folder.
    _, _, rel = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Transformers - Dark of the Moon - 800p",
        year="",
        edition="Family 1080p",
    )
    assert rel == (
        "Movies/Transformers - Dark of the Moon/"
        "Transformers - Dark of the Moon - Family 1080p.mkv"
    )

    # Widescreen dimensions are stripped cleanly and never misread as a year.
    _, _, rel_ws = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Transformers Revenge of the Fallen - widescreen 1920x800",
        year="",
        edition="Family 1080p",
    )
    assert rel_ws == (
        "Movies/Transformers Revenge of the Fallen/"
        "Transformers Revenge of the Fallen - Family 1080p.mkv"
    )

    # Duplicate year in title is stripped and matches existing (2007) folder.
    _, _, rel_dup = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Transformers (2007)",
        year="2007",
        edition="Family 1080p",
    )
    assert (
        rel_dup == "Movies/Transformers (2007)/Transformers (2007) - Family 1080p.mkv"
    )

    # Yearless lookup resolves unambiguously to the sole existing Transformers (2007) folder.
    _, _, rel_yearless = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Transformers",
        year="",
        edition="Family 1080p",
    )
    assert (
        rel_yearless
        == "Movies/Transformers (2007)/Transformers (2007) - Family 1080p.mkv"
    )

    # Explicit conflicting year does not reuse Transformers (2007).
    _, _, rel_other_year = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Transformers",
        year="1986",
        edition="Family 1080p",
    )
    assert (
        rel_other_year
        == "Movies/Transformers (1986)/Transformers (1986) - Family 1080p.mkv"
    )

    # Ambiguous remakes are never guessed when year is omitted.
    _, _, rel_ambig = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="The Lion King",
        year="",
        edition="Family 1080p",
    )
    assert rel_ambig == "Movies/The Lion King/The Lion King - Family 1080p.mkv"

    # Provider tags on existing folders are preserved in folder and filename prefix.
    (movie_root / "Inception (2010) [tmdbid-27205]").mkdir()
    _, _, rel_tag = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Inception",
        year="2010",
        edition="Family 1080p",
    )
    assert rel_tag == (
        "Movies/Inception (2010) [tmdbid-27205]/"
        "Inception (2010) [tmdbid-27205] - Family 1080p.mkv"
    )

    # Real movie title words like "Pilot" and bare years like "1984" are preserved.
    _, _, rel_pilot = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Test Pilot",
        year="",
        edition="Family 1080p",
    )
    assert rel_pilot == "Movies/Test Pilot/Test Pilot - Family 1080p.mkv"

    _, _, rel_ww = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="movie",
        title="Wonder Woman 1984",
        year="",
        edition="Family 1080p",
    )
    assert rel_ww == "Movies/Wonder Woman 1984/Wonder Woman 1984 - Family 1080p.mkv"

    # TV series matches existing year-tagged series folder.
    _, _, rel_tv = _resolve_jellyfin_destination(
        config=cfg,
        media_kind="tv",
        title="Sample Series",
        year=None,
        edition="Family 720p",
        season=1,
        episode_id="S01E02",
    )
    assert rel_tv == (
        "TV Shows/Sample Series (2008)/Season 01/"
        "Sample Series (2008) - S01E02 - Family 720p.mkv"
    )


def test_render_options_uses_pipeline_history_and_existing_folder_without_leaking_paths(
    tmp_path,
):
    from types import SimpleNamespace

    from mkv_episode_matcher.backend import family_review_store as frs
    from mkv_episode_matcher.media.handbrake import HandBrakeProfile
    from mkv_episode_matcher.media.handbrake_profiles import (
        HandBrakeProfileStore,
        StoredHandBrakeProfile,
    )

    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)
    movie_root = tmp_path / "Movies"
    tv_root = tmp_path / "TV Shows"
    movie_root.mkdir()
    tv_root.mkdir()
    (movie_root / "Transformers - Dark of the Moon").mkdir()
    fake_source = tmp_path / "src" / "movie--disc-01-abcdef0123456789-title-002.mkv"
    fake_source.parent.mkdir()
    fake_source.write_bytes(b"mkv")

    opened = store.open_local_session(
        label="Transformers - Dark of the Moon - 800p",
        words_path=words_path,
        evidence_path=evidence_path,
        metadata_path=meta_path,
        source_path=fake_source,
        ffprobe=None,
        disc_fingerprint="abcdef0123456789",
        title_index=2,
        library_relative=(
            "Transformers - Dark of the Moon/Transformers - Dark of the Moon - 800p.mkv"
        ),
    )

    class FakeProfiles(HandBrakeProfileStore):
        def __init__(self):
            pass

        def list(self):
            return (
                StoredHandBrakeProfile(
                    "balanced",
                    "Balanced",
                    True,
                    HandBrakeProfile(encoder="x264", encoder_preset="fast"),
                ),
            )

    class FakePipeline:
        def catalogue_title_history(self, fp):
            assert fp == "abcdef0123456789"
            return {
                2: {
                    "library_relative": (
                        "Transformers - Dark of the Moon/"
                        "Transformers - Dark of the Moon - 800p.mkv"
                    ),
                    "episode_id": None,
                    "series_name": None,
                    "movie_year": 2011,
                }
            }

    cfg = SimpleNamespace(
        default_handbrake_profile="balanced",
        default_handbrake_profile_480p=None,
        default_handbrake_profile_720p=None,
        default_handbrake_profile_1080p=None,
        default_handbrake_profile_2160p=None,
        jellyfin_movie_root=movie_root,
        jellyfin_tv_root=tv_root,
    )
    orig_probe = frs._probe
    try:
        frs._probe = lambda _exe, _p: {
            "streams": [
                {"codec_type": "video", "height": 800, "field_order": "progressive"}
            ]
        }
        opts = store.get_render_options(
            opened["session_id"],
            ffprobe=Path("ffprobe"),
            config=cfg,
            profile_store=FakeProfiles(),
            handbrake_available=False,
            pipeline_store=FakePipeline(),
        )
    finally:
        frs._probe = orig_probe

    assert opts["suggested_media_kind"] == "movie"
    assert opts["suggested_title"] == "Transformers - Dark of the Moon"
    assert opts["suggested_year"] == ""
    assert opts["matched_existing_folder"] == "Transformers - Dark of the Moon"
    assert str(tmp_path) not in json.dumps(opts)


def test_ffmpeg_video_options_for_vbr_profile_and_render_options(tmp_path):
    from types import SimpleNamespace

    from mkv_episode_matcher.backend import family_review_store as frs
    from mkv_episode_matcher.media.family_render import (
        _ffmpeg_video_options_for_profile,
    )
    from mkv_episode_matcher.media.handbrake import HandBrakeProfile
    from mkv_episode_matcher.media.handbrake_profiles import (
        HandBrakeProfileStore,
        StoredHandBrakeProfile,
    )

    amd_vbr = HandBrakeProfile(
        encoder="vce_h265",
        encoder_preset="quality",
        rate_control="vbr",
        bitrate_480p_kbps=1800,
        bitrate_720p_kbps=3000,
        bitrate_1080p_kbps=5000,
        bitrate_2160p_kbps=14000,
    )
    opts_amd, codec_amd, scale_amd = _ffmpeg_video_options_for_profile(
        {"height": 1080, "pix_fmt": "yuv420p"}, amd_vbr
    )
    assert codec_amd == "hevc"
    assert scale_amd is None
    assert opts_amd[:10] == [
        "-c:v",
        "hevc_amf",
        "-rc",
        "vbr_peak",
        "-b:v",
        "5000k",
        "-maxrate",
        "7500k",
        "-bufsize",
        "10000k",
    ]
    assert "-qvbr_quality_level" not in opts_amd

    x264_vbr = HandBrakeProfile(
        encoder="x264",
        encoder_preset="medium",
        rate_control="vbr",
        bitrate_480p_kbps=1800,
    )
    opts_x264, codec_x264, _ = _ffmpeg_video_options_for_profile(
        {"height": 480, "pix_fmt": "yuv420p"}, x264_vbr
    )
    assert codec_x264 == "h264"
    assert opts_x264[:8] == [
        "-c:v",
        "libx264",
        "-b:v",
        "1800k",
        "-maxrate",
        "2700k",
        "-bufsize",
        "3600k",
    ]

    store = _make_store(tmp_path)
    words_path, evidence_path, meta_path, _ = _write_fixtures(tmp_path)
    opened = store.open_local_session(
        label="VBR Movie (2020)",
        words_path=words_path,
        evidence_path=evidence_path,
        metadata_path=meta_path,
        source_path=None,
        ffprobe=None,
    )

    class FakeProfiles(HandBrakeProfileStore):
        def __init__(self):
            pass

        def list(self):
            return (StoredHandBrakeProfile("amd-vbr", "AMD VBR", False, amd_vbr),)

    cfg = SimpleNamespace(
        default_handbrake_profile="amd-vbr",
        default_handbrake_profile_480p=None,
        default_handbrake_profile_720p=None,
        default_handbrake_profile_1080p=None,
        default_handbrake_profile_2160p=None,
        jellyfin_movie_root=None,
        jellyfin_tv_root=None,
    )
    orig_probe = frs._probe
    try:
        frs._probe = lambda _exe, _p: {
            "streams": [
                {"codec_type": "video", "height": 1080, "field_order": "progressive"}
            ]
        }
        res = store.get_render_options(
            opened["session_id"],
            ffprobe=Path("ffprobe"),
            config=cfg,
            profile_store=FakeProfiles(),
            handbrake_available=True,
        )
    finally:
        frs._probe = orig_probe

    assert res["profiles"][0]["rate_control"] == "vbr"
    assert res["profiles"][0]["effective_bitrate_kbps"] == 4000
