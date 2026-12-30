"""Tests for Language Audit batch mute, fast audio transcript, and queue server plans."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mkv_episode_matcher.backend.family_review_store import FamilyReviewStore
from mkv_episode_matcher.backend.routers import family as family_router
from mkv_episode_matcher.disc.family_plan_catalogue import FamilyPlanPayload
from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    Finding,
)
from mkv_episode_matcher.media.family_local_analysis import TimedWord


def _evidence(*findings: Finding, duration_ms: int = 30_000) -> FamilyEvidence:
    return FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256="c" * 64,
        duration_ms=duration_ms,
        audio_stream_index=1,
        completed_categories=("profanity", "sexual_dialogue", "sexual_scene"),
        findings=tuple(findings),
    )


def _sample_plan(duration_ms: int = 30_000, fingerprint: str = "0123456789abcdef") -> dict:
    payload = FamilyPlanPayload(
        disc_fingerprint=fingerprint,
        title_index=0,
        duration_ms=duration_ms,
        completed_categories=("sexual_dialogue", "sexual_scene", "profanity"),
        include_profanity=False,
        revision_sha256="d" * 64,
        decisions=(),
        range_restores=(),
        effective_edits=(
            {"start_ms": 10_000, "end_ms": 12_000, "action": "skip"},
        ),
    )
    return payload.model_dump(mode="json")


def test_batch_add_manual_deduplicates_and_undoes_atomically(tmp_path: Path):
    words_path = tmp_path / "words.json"
    words_path.write_text(
        json.dumps({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "c" * 64,
            "duration_ms": 30_000,
            "audio_stream_index": 1,
            "words": [
                {"text": "fuck", "start": 2.0, "end": 2.4},
                {"text": "shit", "start": 5.0, "end": 5.4},
                {"text": "damn", "start": 10.5, "end": 10.9},
            ],
        }),
        encoding="utf-8",
    )
    ev_path = tmp_path / "ev.json"
    ev_path.write_text(
        _evidence(
            Finding(
                finding_id="s1",
                category="sexual_scene",
                start_ms=10_000,
                end_ms=12_000,
                uncertain=False,
            )
        ).model_dump_json(),
        encoding="utf-8",
    )
    store = FamilyReviewStore(tmp_path / "reviews")
    opened = store.open_local_session(
        label="Batch Mute Test",
        words_path=words_path,
        evidence_path=ev_path,
    )
    sid = opened["session_id"]

    # Add fuck (2.0..2.4), shit (5.0..5.4), duplicate fuck, and damn inside skip s1 (10.5..10.9)
    updated = store.revise_session(
        sid,
        {
            "op": "batch_add_manual",
            "items": [
                {"start_ms": 2000, "end_ms": 2400, "action": "mute", "category": "profanity"},
                {"start_ms": 5000, "end_ms": 5400, "action": "mute", "category": "profanity"},
                {"start_ms": 2000, "end_ms": 2400, "action": "mute", "category": "profanity"},
                {"start_ms": 10500, "end_ms": 10900, "action": "mute", "category": "profanity"},
            ],
        },
    )
    assert updated["session"]["include_profanity"] is True
    assert updated["session"]["mute_count"] == 2
    assert len(updated["findings"]) == 3  # s1 + 2 manual mutes

    # Single Ctrl+Z undo reverts the entire batch atomically.
    reverted = store.revise_session(sid, {"op": "undo"})
    assert reverted["session"]["mute_count"] == 0
    assert reverted["session"]["include_profanity"] is False
    assert len(reverted["findings"]) == 1


def test_start_session_audio_transcript_attaches_words(tmp_path: Path):
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake-mkv")
    store = FamilyReviewStore(tmp_path / "reviews")
    fake_probe = {
        "format": {"duration": "30.0"},
        "streams": [
            {
                "index": 1,
                "codec_type": "audio",
                "disposition": {"default": 1},
                "tags": {},
            }
        ],
    }
    with patch(
        "mkv_episode_matcher.backend.family_review_store._probe",
        return_value=fake_probe,
    ):
        opened = store.open_session_from_family_plan(
            label="Plan Only Movie",
            source_path=source,
            plan=_sample_plan(30_000),
            ffprobe=Path("ffprobe"),
        )
    sid = opened["session"]["session_id"]
    assert opened["words"] == []

    def _fake_transcribe(_src, _attempt, *, duration, audio_index, progress):
        assert duration == 30_000
        assert audio_index == 1
        progress(15_000, 30_000)
        progress(30_000, 30_000)
        return [
            TimedWord("What", 1000, 1200, True),
            TimedWord("the", 1250, 1400, True),
            TimedWord("fuck", 1450, 1800, False),
        ]

    started = store.start_session_audio_transcript(
        sid, ffmpeg=Path("ffmpeg"), transcriber=_fake_transcribe
    )
    assert started["status"] == "running"

    deadline = time.monotonic() + 5.0
    status = started
    while status["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        status = store.get_transcribe_status(sid)

    assert status["status"] == "completed"
    assert status["word_count"] == 3
    detail = store.get_session_detail(sid)
    assert [w["text"] for w in detail["words"]] == ["What", "the", "fuck"]
    assert [w["aligned"] for w in detail["words"]] == [True, True, False]


def test_queue_server_plan_lookup_and_apply_settles_failed_item(tmp_path: Path):
    family_router._QUEUE_PLAN_CACHE.clear()
    rip_root = tmp_path / "rips"
    rip_root.mkdir()
    source = rip_root / "movie.mkv"
    source.write_bytes(b"fake-mkv")
    store = FamilyReviewStore(tmp_path / "reviews")

    class _FakeJobs:
        def __init__(self):
            self.requeued = False
            self.settled: list[tuple[str, str, str]] = []
            self.state = "failed"

        def list_family_scan_queue(self, **_kw):
            return [
                {
                    "job_id": "job-1",
                    "media_id": "movie-0123456789abcdef-title-0",
                    "fingerprint": "0123456789abcdef",
                    "state": self.state,
                    "enabled": True,
                    "job_state": "completed",
                    "created_at": "2026-12-29T00:00:00+00:00",
                }
            ]

        def requeue_family_scan(self, _jid, _mid):
            self.requeued = True
            self.state = "waiting"
            return True

        def settle_family_scan(self, jid, mid, state):
            self.settled.append((jid, mid, state))
            self.state = state

    fake_jobs = _FakeJobs()
    fake_plan_payload = _sample_plan(30_000)

    class _FakeClient:
        def __init__(self, **_kw):
            pass

        def capabilities(self):
            return SimpleNamespace(compatible=True, family_plans_supported=True)

        def lookup_family_plans(self, _fp, **_kw):
            return [
                SimpleNamespace(
                    plan_id="fp_test_1",
                    disc_fingerprint="0123456789abcdef",
                    content_hash=None,
                    title_index=0,
                    state="confirmed",
                    independent_support=2,
                    duration_ms=30_000,
                    payload=fake_plan_payload,
                )
            ]

    cfg = SimpleNamespace(
        ripweaver_catalogue_enabled=True,
        ripweaver_catalogue_url="https://api.example.invalid",
        automatic_family_scan=True,
        family_scan_mode="balanced",
        rip_output_root=rip_root,
        deletion_staging_root=None,
        ffprobe_path=None,
        external_ai_enabled=False,
        external_asr_url=None,
        family_timing_python=None,
        family_crisper_snapshot=None,
    )
    fake_probe = {
        "format": {"duration": "30.0"},
        "streams": [
            {
                "index": 1,
                "codec_type": "audio",
                "disposition": {"default": 1},
                "tags": {},
            }
        ],
    }

    with (
        patch.object(family_router, "get_config_manager") as cfg_mock,
        patch.object(family_router, "get_orchestration_store", return_value=fake_jobs),
        patch.object(family_router, "get_pipeline_queue_store") as pipe_mock,
        patch.object(
            family_router,
            "load_environment_settings",
            return_value=SimpleNamespace(ripweaver_catalogue_token="rwc_test"),
        ),
        patch.object(family_router, "RipWeaverCatalogueClient", _FakeClient),
        patch.object(family_router, "_queue_source_duration_ms", return_value=30_000),
        patch.object(family_router, "resolve_ffprobe_path", return_value=Path("ffprobe")),
        patch.object(family_router, "resolve_ffmpeg_path", return_value=Path("ffmpeg")),
        patch.object(family_router, "_queue_display_title", return_value="Example Movie"),
        patch.object(family_router, "get_catalogue_contribution_store", return_value=None),
        patch(
            "mkv_episode_matcher.backend.family_scan._verified_source",
            return_value=source,
        ),
        patch(
            "mkv_episode_matcher.backend.family_review_store._probe",
            return_value=fake_probe,
        ),
    ):
        cfg_mock.return_value.load.return_value = cfg
        pipe_mock.return_value.get.return_value = SimpleNamespace()
        lookup = family_router.lookup_queue_server_plans(
            "job-1", "movie-0123456789abcdef-title-0"
        )
        assert lookup["supported"] is True
        assert len(lookup["plans"]) == 1  # type: ignore[arg-type]
        assert lookup["plans"][0]["compatible"] is True  # type: ignore[index]

        applied = family_router.apply_queue_server_plan(
            "job-1",
            "movie-0123456789abcdef-title-0",
            family_router.ApplyQueueServerPlanRequest(
                plan=fake_plan_payload,
                run_audio_transcript=False,
            ),
            store,
        )
    assert applied["session_id"]
    assert fake_jobs.requeued is True
    assert fake_jobs.settled == [("job-1", "movie-0123456789abcdef-title-0", "ready")]
