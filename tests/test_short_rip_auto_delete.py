import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from mkv_episode_matcher.backend.routers.rip import _sync_contract_routing_assessment
from mkv_episode_matcher.core.models import Config
from mkv_episode_matcher.disc.rip_manifest import MediaContext
from mkv_episode_matcher.disc.ripper import RipJob, RipResult
from mkv_episode_matcher.disc.routing import DiscAssessment, TitleEvidence
from mkv_episode_matcher.pipeline_adapters import IdentifyStageAdapter
from mkv_episode_matcher.pipeline_queue import (
    PipelineQueueStore,
    build_artifact,
    enqueue_verified_rip_results,
)


def _make_rip(
    output_root: Path,
    *,
    job_id: str,
    title_index: int,
    duration_seconds: int,
    fingerprint: str = "6e5de1721cb910f2",
    media_prefix: str = "Test-Movie",
) -> tuple[RipJob, RipResult, Path]:
    basename = f"{media_prefix}--disc-01-{fingerprint}-title-{title_index:03d}.mkv"
    staging_rel = f".staging/disc-01/title-{title_index:03d}"
    staged = output_root / staging_rel / basename
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"synthetic-mkv-bytes")
    job = RipJob(
        job_id=job_id,
        drive_index=0,
        title_index=title_index,
        relative_output_dir=staging_rel,
        estimated_bytes=len(b"synthetic-mkv-bytes"),
        output_basename=basename,
        final_relative_dir=None,
        duration_seconds=duration_seconds,
    )
    result = RipResult(
        job_id=job_id,
        return_code=0,
        output_count=1,
        output_bytes=len(b"synthetic-mkv-bytes"),
        warning_count=0,
        started_at="2026-12-27T00:00:00+00:00",
        finished_at="2026-12-27T00:00:01+00:00",
    )
    return job, result, staged


def test_auto_delete_short_rips_and_zero_second_clips(tmp_path: Path):
    output_root = tmp_path / "rips"
    contract_root = tmp_path / "contracts"
    contract_root.mkdir()
    store = PipelineQueueStore(tmp_path / "pipeline.sqlite3")

    job0, res0, file0 = _make_rip(
        output_root, job_id="j0", title_index=0, duration_seconds=9263
    )
    job1, res1, file1 = _make_rip(
        output_root, job_id="j1", title_index=1, duration_seconds=15
    )
    job2, res2, file2 = _make_rip(
        output_root, job_id="j2", title_index=2, duration_seconds=0
    )
    job3, res3, file3 = _make_rip(
        output_root, job_id="j3", title_index=3, duration_seconds=66
    )
    context = MediaContext(
        disc_id="disc-01",
        series_name="Test Movie",
        season=None,
        content_hint="movie",
    )

    queued = enqueue_verified_rip_results(
        store,
        jobs=(job0, job1, job2, job3),
        results=(res0, res1, res2, res3),
        output_root=output_root,
        contract_root=contract_root,
        media_contexts={"disc-01": context},
        short_title_review_seconds=150,
        auto_delete_short_rip_seconds=60,
    )

    assert not file1.exists()
    assert not file2.exists()
    assert file0.exists()
    assert file3.exists()

    by_id = {item.media_id: item for item in queued}
    assert len(by_id) == 2
    t0 = next(item for id_, item in by_id.items() if "title-000" in id_)
    t3 = next(item for id_, item in by_id.items() if "title-003" in id_)
    assert t0.review_code is None
    assert t3.review_code == "short_title_review_required"

    dispositions = store.title_dispositions("6e5de1721cb910f2")
    assert dispositions[1]["disposition"] == "skip"
    assert dispositions[1]["reason"] == "short_title_auto_deleted"
    assert dispositions[2]["disposition"] == "skip"
    assert dispositions[2]["reason"] == "short_title_auto_deleted"


def test_zero_second_clip_becomes_short_title_review_when_auto_delete_disabled(
    tmp_path: Path,
):
    output_root = tmp_path / "rips"
    contract_root = tmp_path / "contracts"
    contract_root.mkdir()
    store = PipelineQueueStore(tmp_path / "pipeline.sqlite3")
    job, res, file0 = _make_rip(
        output_root, job_id="j0", title_index=45, duration_seconds=0
    )
    queued = enqueue_verified_rip_results(
        store,
        jobs=(job,),
        results=(res,),
        output_root=output_root,
        contract_root=contract_root,
        short_title_review_seconds=150,
        auto_delete_short_rip_seconds=0,
    )
    assert file0.exists()
    assert len(queued) == 1
    assert queued[0].review_code == "short_title_review_required"


def test_auto_delete_never_removes_included_or_triage_files(tmp_path: Path):
    output_root = tmp_path / "rips"
    contract_root = tmp_path / "contracts"
    contract_root.mkdir()
    store = PipelineQueueStore(tmp_path / "pipeline.sqlite3")
    with store._connect() as connection:
        connection.execute(
            """
            INSERT INTO disc_title_dispositions (
                disc_fingerprint, title_index, disposition, reason, updated_at
            ) VALUES (?, ?, 'include', 'reviewed_short_title', ?)
            """,
            ("6e5de1721cb910f2", 5, "2026-12-27T00:00:00+00:00"),
        )

    job_inc, res_inc, file_inc = _make_rip(
        output_root, job_id="j-inc", title_index=5, duration_seconds=20
    )
    job_tr, res_tr, file_tr = _make_rip(
        output_root,
        job_id="j-tr",
        title_index=6,
        duration_seconds=10,
        media_prefix="triage-sample",
    )

    queued = enqueue_verified_rip_results(
        store,
        jobs=(job_inc, job_tr),
        results=(res_inc, res_tr),
        output_root=output_root,
        contract_root=contract_root,
        media_id_overrides={"j-tr": "triage-6e5de1721cb910f2-title-006"},
        short_title_review_seconds=150,
        auto_delete_short_rip_seconds=60,
    )

    assert file_inc.exists()
    assert file_tr.exists()
    assert len(queued) == 2


def test_sync_contract_routing_assessment_updates_stale_revision(tmp_path: Path):
    store = PipelineQueueStore(tmp_path / "pipeline.sqlite3")
    fingerprint = "6e5de1721cb910f2"
    rev1 = DiscAssessment(
        inventory_fingerprint=fingerprint,
        title_indexes=(0,),
        revision=1,
        evidence=(),
    )
    rev2 = DiscAssessment(
        inventory_fingerprint=fingerprint,
        title_indexes=(0,),
        revision=2,
        evidence=(
            TitleEvidence(
                title_index=0,
                role="movie",
                source="content",
                status="supported",
            ),
        ),
    )
    store.routing_append(rev1, expected_revision=0)
    store.routing_append(rev2, expected_revision=1)

    source = tmp_path / "movie.mkv"
    source.write_bytes(b"synthetic-movie")
    contract_path = tmp_path / "movie.manual.json"
    context = {
        "series_name": "Transformers: Dark of the Moon",
        "special_feature_library_title": "Transformers - Dark of the Moon",
        "content_hint": None,
        "routing_assessment": rev1.to_dict(),
        "routing_assessment_digest": rev1.digest,
        "routing_assessment_revision": rev1.revision,
        "episode_assignments": [],
        "special_feature_assignments": [
            {
                "title_index": 0,
                "classification": "matched-feature",
                "fallback_name_policy": "none",
                "media_kind": "movie",
                "library_kind": "movie",
                "jellyfin_folder": "other",
                "matched_title": "Transformers - Dark of the Moon",
                "user_reviewed_name": True,
                "provisional_match": False,
                "identity_verification_status": "exact_verified",
            }
        ],
    }
    _sync_contract_routing_assessment(context, store, fingerprint)
    assert context["routing_assessment"]["revision"] == 2
    assert context["routing_assessment_revision"] == 2
    assert context["routing_assessment_digest"] == rev2.digest

    payload = {
        "schema_version": 1,
        "mode": "verified-rip-contract",
        "media_id": "Transformers-3-Ac--disc-01-6e5de1721cb910f2-title-000",
        "source_path": str(source),
        "source_size_bytes": len(b"synthetic-movie"),
        "duration_seconds": 9263,
        "disc_fingerprint": fingerprint,
        "title_index": 0,
        "media_context": context,
    }
    contract_path.write_text(json.dumps(payload), encoding="utf-8")
    item = store.enqueue_verified_rip(
        payload["media_id"], build_artifact("rip", contract_path)
    )
    adapter = IdentifyStageAdapter(
        engine=None,
        contract_root=tmp_path,
        routing_store=store,
    )
    # Must not raise PipelineReviewRequiredError("routing_assessment_review")
    out = adapter(item)
    assert out.stage == "identify"


def test_config_auto_delete_short_rip_seconds_validation():
    assert Config().auto_delete_short_rip_seconds == 60
    assert Config(auto_delete_short_rip_seconds=0).auto_delete_short_rip_seconds == 0
    assert (
        Config(auto_delete_short_rip_seconds=600).auto_delete_short_rip_seconds == 600
    )
    for bad in (-1, 601, True, False):
        with pytest.raises(ValidationError):
            Config(auto_delete_short_rip_seconds=bad)


def test_batch_succeeds_when_short_titles_missing_or_partial_and_long_titles_complete(
    tmp_path: Path,
):
    from mkv_episode_matcher.disc.batch_ripper import (
        BatchInventoryTitle,
        plan_single_open_batch,
        run_single_open_batch,
    )
    from mkv_episode_matcher.disc.ripper import JsonlRipLog
    from tests.test_ripper import FakeProcess

    executable = tmp_path / "makemkvcon64.exe"
    executable.write_bytes(b"fixture")
    output_root = tmp_path / "output"
    output_root.mkdir()
    log_path = tmp_path / "events.jsonl"

    jobs = (
        RipJob(
            job_id="disc-01-title-000",
            drive_index=1,
            title_index=0,
            relative_output_dir="disc-01/title-000",
            estimated_bytes=2_000_000,
            output_basename="safe-title-000.mkv",
            duration_seconds=3600,
        ),
        RipJob(
            job_id="disc-01-title-001",
            drive_index=1,
            title_index=1,
            relative_output_dir="disc-01/title-001",
            estimated_bytes=500_000,
            output_basename="safe-title-001.mkv",
            duration_seconds=15,
        ),
        RipJob(
            job_id="disc-01-title-002",
            drive_index=1,
            title_index=2,
            relative_output_dir="disc-01/title-002",
            estimated_bytes=500_000,
            output_basename="safe-title-002.mkv",
            duration_seconds=30,
        ),
    )
    inventory = (
        BatchInventoryTitle(0, 3600, "disc_t00.mkv"),
        BatchInventoryTitle(1, 15, "disc_t01.mkv"),
        BatchInventoryTitle(2, 30, "disc_t02.mkv"),
    )
    plan = plan_single_open_batch(jobs, inventory)

    def fake_popen(command, **_kwargs):
        workspace = Path(command[-1])
        # Title 0 (>= 60s) wrote completely; title 1 is missing; title 2 is truncated.
        (workspace / "disc_t00.mkv").write_bytes(b"x" * 2_000_000)
        (workspace / "disc_t02.mkv").write_bytes(b"p" * 100)
        return FakeProcess(
            "MSG:0,0,0,Failed to save title 1 to file disc_t01.mkv\n",
            return_code=1,
        )

    with JsonlRipLog(log_path) as event_log:
        results = run_single_open_batch(
            executable,
            output_root,
            plan,
            event_log,
            popen_factory=fake_popen,
            ignore_short_failures_under_seconds=60,
        )

    assert len(results) == 3
    by_id = {r.job_id: r for r in results}
    assert by_id["disc-01-title-000"].output_count == 1
    assert by_id["disc-01-title-000"].output_bytes == 2_000_000
    assert by_id["disc-01-title-001"].output_count == 0
    assert by_id["disc-01-title-001"].output_bytes == 0
    assert by_id["disc-01-title-002"].output_count == 0
    assert by_id["disc-01-title-002"].output_bytes == 0
    assert (output_root / "disc-01/title-000/safe-title-000.mkv").is_file()
    assert not (output_root / "disc-01/title-000/disc_t02.mkv").exists()


def test_batch_still_fails_when_long_title_missing_or_partial(tmp_path: Path):
    from mkv_episode_matcher.disc.batch_ripper import (
        BatchInventoryTitle,
        plan_single_open_batch,
        run_single_open_batch,
    )
    from mkv_episode_matcher.disc.ripper import JsonlRipLog, RipError
    from tests.test_ripper import FakeProcess

    executable = tmp_path / "makemkvcon64.exe"
    executable.write_bytes(b"fixture")
    output_root = tmp_path / "output"
    output_root.mkdir()
    log_path = tmp_path / "events.jsonl"

    jobs = (
        RipJob(
            job_id="disc-01-title-000",
            drive_index=1,
            title_index=0,
            relative_output_dir="disc-01/title-000",
            estimated_bytes=2_000_000,
            output_basename="safe-title-000.mkv",
            duration_seconds=3600,
        ),
        RipJob(
            job_id="disc-01-title-001",
            drive_index=1,
            title_index=1,
            relative_output_dir="disc-01/title-001",
            estimated_bytes=500_000,
            output_basename="safe-title-001.mkv",
            duration_seconds=15,
        ),
    )
    plan = plan_single_open_batch(
        jobs,
        (
            BatchInventoryTitle(0, 3600, "disc_t00.mkv"),
            BatchInventoryTitle(1, 15, "disc_t01.mkv"),
        ),
    )

    def fake_popen(command, **_kwargs):
        workspace = Path(command[-1])
        (workspace / "disc_t00.mkv").write_bytes(b"x" * 100)
        (workspace / "disc_t01.mkv").write_bytes(b"y" * 500_000)
        return FakeProcess(
            "MSG:0,0,0,Failed to save title 0 to file disc_t00.mkv\n",
            return_code=1,
        )

    with JsonlRipLog(log_path) as event_log:
        with pytest.raises(RipError, match="fatal batch error"):
            run_single_open_batch(
                executable,
                output_root,
                plan,
                event_log,
                popen_factory=fake_popen,
                ignore_short_failures_under_seconds=60,
            )


def test_per_title_orchestrator_ignores_short_title_failure_and_completes_long_titles(
    tmp_path: Path,
):
    from mkv_episode_matcher.disc.rip_orchestrator import run_auto_rip_queue
    from mkv_episode_matcher.disc.ripper import RipError

    executable = tmp_path / "makemkvcon64.exe"
    executable.write_bytes(b"fixture")
    output_root = tmp_path / "output"
    output_root.mkdir()
    log_path = tmp_path / "events.jsonl"

    short_job = RipJob(
        job_id="disc-01-title-000",
        drive_index=1,
        title_index=0,
        relative_output_dir="disc-01/title-000",
        estimated_bytes=500_000,
        output_basename="safe-title-000.mkv",
        duration_seconds=20,
    )
    long_job = RipJob(
        job_id="disc-01-title-001",
        drive_index=1,
        title_index=1,
        relative_output_dir="disc-01/title-001",
        estimated_bytes=2_000_000,
        output_basename="safe-title-001.mkv",
        duration_seconds=1800,
    )

    def fake_job_runner(_exe, _root, job, _log, **_kwargs):
        if job.title_index == 0:
            raise RipError("Synthetic short-title read failure")
        return RipResult(
            job_id=job.job_id,
            return_code=0,
            output_count=1,
            output_bytes=2_000_000,
            warning_count=0,
            started_at="2026-12-27T00:00:00+00:00",
            finished_at="2026-12-27T00:00:01+00:00",
        )

    results = run_auto_rip_queue(
        executable,
        output_root,
        (short_job, long_job),
        log_path,
        batch_plans={},
        job_runner=fake_job_runner,
        ignore_short_failures_under_seconds=60,
    )
    assert [r.output_count for r in results] == [0, 1]

    def failing_long_runner(_exe, _root, job, _log, **_kwargs):
        raise RipError("Synthetic long-title read failure")

    with pytest.raises(RipError, match="long-title"):
        run_auto_rip_queue(
            executable,
            output_root,
            (long_job,),
            tmp_path / "events-2.jsonl",
            batch_plans={},
            job_runner=failing_long_runner,
            ignore_short_failures_under_seconds=60,
        )


def test_enqueue_handles_zero_output_graceful_skip_without_error(tmp_path: Path):
    output_root = tmp_path / "rips"
    contract_root = tmp_path / "contracts"
    contract_root.mkdir()
    store = PipelineQueueStore(tmp_path / "pipeline.sqlite3")

    job0, res0, _file0 = _make_rip(
        output_root, job_id="j0", title_index=0, duration_seconds=9263
    )
    skipped_job = RipJob(
        job_id="j1",
        drive_index=0,
        title_index=1,
        relative_output_dir=".staging/disc-01/title-001",
        estimated_bytes=500_000,
        output_basename="Test-Movie--disc-01-6e5de1721cb910f2-title-001.mkv",
        duration_seconds=12,
    )
    skipped_res = RipResult(
        job_id="j1",
        return_code=0,
        output_count=0,
        output_bytes=0,
        warning_count=0,
        started_at="2026-12-27T00:00:00+00:00",
        finished_at="2026-12-27T00:00:01+00:00",
    )

    queued = enqueue_verified_rip_results(
        store,
        jobs=(job0, skipped_job),
        results=(res0, skipped_res),
        output_root=output_root,
        contract_root=contract_root,
        short_title_review_seconds=150,
        auto_delete_short_rip_seconds=60,
    )
    assert len(queued) == 1
    assert "title-000" in queued[0].media_id
    dispositions = store.title_dispositions("6e5de1721cb910f2")
    assert dispositions[1]["disposition"] == "skip"
    assert dispositions[1]["reason"] == "short_title_auto_deleted"
