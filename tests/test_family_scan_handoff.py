import json
import re
from types import SimpleNamespace

import pytest

from mkv_episode_matcher.backend.family_scan import (
    FamilyScanWorker,
    register_scan_handoff,
)
from mkv_episode_matcher.disc.orchestration_store import OrchestrationStore
from mkv_episode_matcher.disc.ripper import RipError
from mkv_episode_matcher.pipeline_queue import build_artifact
from tests.test_orchestration_store import _preview


def test_per_disc_opt_out_while_running_survives_completion(tmp_path):
    preview, _, _ = _preview(tmp_path)
    store = OrchestrationStore(tmp_path / "jobs.sqlite3")
    job = store.create_job(preview, idempotency_key="create-family-job")
    fingerprint = re.search(
        r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"]
    )[1]
    store.authorize(
        job.job_id,
        expected_plan_sha256=job.plan_sha256,
        idempotency_key="authorize-family-job",
    )
    store.queue(job.job_id, idempotency_key="queue-family-job")
    store.claim_for_dispatch(job.job_id, idempotency_key="run-family-job")
    store.register_family_scan_inputs(job.job_id, ((fingerprint, "synthetic-item"),))
    assert not store.family_scan_candidates(default=True)
    assert not store.claim_family_scan(job.job_id, "synthetic-item", default=True)
    with pytest.raises(RipError, match="did not bind"):
        store.set_family_scan(
            job.job_id, "0" * 16, False, idempotency_key="other-family-disc"
        )
    for _ in range(2):
        store.set_family_scan(
            job.job_id, fingerprint, False, idempotency_key="skip-family-scan"
        )
    store.complete(job.job_id, idempotency_key="finish-family-rip", completed_count=3)
    assert not store.family_scan_candidates(default=True)
    assert not store.pending_family_media_ids(default=True)
    assert store.family_scan_status(job.job_id)[0] == {fingerprint: False}
    assert (
        sum(
            event.event_type == "family_scan_preference_updated"
            for event in store.list_events(job.job_id)
        )
        == 1
    )


@pytest.mark.parametrize("is_movie", [True, False])
def test_verified_handoff_scans_only_an_identified_feature(
    tmp_path, monkeypatch, is_movie
):
    preview, _, staging = _preview(tmp_path)
    store = OrchestrationStore(tmp_path / "jobs.sqlite3")
    job = store.create_job(preview, idempotency_key="create-family-job")
    fingerprint = re.search(
        r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"]
    )[1]
    source = staging / "synthetic.mkv"
    source.write_bytes(b"synthetic source fixture")
    media_id = "synthetic-item"
    rip = tmp_path / "rip.json"
    rip.write_text(
        json.dumps({
            "mode": "verified-rip-contract",
            "media_id": media_id,
            "source_path": str(source),
            "source_size_bytes": source.stat().st_size,
            "disc_fingerprint": fingerprint,
        }),
        encoding="utf-8",
    )
    identify = tmp_path / "identify.json"
    identify.write_text(
        json.dumps({
            "mode": "identified-episode-contract",
            "source_path": str(source),
            "family_main_feature": is_movie,
        }),
        encoding="utf-8",
    )
    item = SimpleNamespace(
        media_id=media_id,
        stage="transcode",
        state="queued",
        artifact=build_artifact("identify", identify),
    )
    pipeline = SimpleNamespace(
        get=lambda _: item,
        rip_artifact=lambda _: build_artifact("rip", rip),
        is_paused=lambda: False,
    )
    register_scan_handoff(store, pipeline, job.job_id, (item,))
    store.authorize(
        job.job_id,
        expected_plan_sha256=job.plan_sha256,
        idempotency_key="authorize-family-job",
    )
    store.queue(job.job_id, idempotency_key="queue-family-job")
    store.claim_for_dispatch(job.job_id, idempotency_key="run-family-job")
    store.set_family_scan(
        job.job_id, fingerprint, True, idempotency_key="enable-family-scan"
    )
    store.complete(job.job_id, idempotency_key="finish-family-rip", completed_count=3)
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.family_scan.resolve_ffprobe_path",
        lambda path: path,
    )
    calls = []
    worker = FamilyScanWorker(
        store, pipeline, analyzer=lambda *args: calls.append(args)
    )
    config = SimpleNamespace(
        automatic_processing_enabled=True,
        automatic_family_scan=False,
        family_analyzer_path=tmp_path / "analyzer.exe",
        rip_output_root=staging,
        ffprobe_path=tmp_path / "ffprobe.exe",
        cache_dir=tmp_path / "cache",
    )
    assert worker.process_one(config) is is_movie
    assert not worker.process_one(config)
    assert len(calls) == int(is_movie)
    if is_movie:
        assert calls[0][1] == source and source.is_file()
        assert store.retained_family_media_ids() == {media_id}
    assert store.family_scan_status(job.job_id)[1] == {
        fingerprint: "ready" if is_movie else "skipped"
    }


def test_set_default_family_scan_persists_toggle(monkeypatch, tmp_path):
    from mkv_episode_matcher.backend.routers import rip as rip_router
    from mkv_episode_matcher.core import config_manager
    from mkv_episode_matcher.core.models import Config

    saved = {"cfg": Config(cache_dir=tmp_path, automatic_family_scan=False)}

    class _FakeManager:
        def load(self):
            return saved["cfg"]

        def save(self, cfg):
            saved["cfg"] = cfg

    monkeypatch.setattr(config_manager, "get_config_manager", lambda: _FakeManager())

    on_resp = rip_router.set_default_family_scan(
        rip_router.DefaultFamilyScanRequest(enabled=True)
    )
    assert on_resp["automatic_family_scan"] is True
    assert saved["cfg"].automatic_family_scan is True

    off_resp = rip_router.set_default_family_scan(
        rip_router.DefaultFamilyScanRequest(enabled=False)
    )
    assert off_resp["automatic_family_scan"] is False
    assert saved["cfg"].automatic_family_scan is False


def test_disable_family_scan_releases_waiting_movies_to_transcode(
    monkeypatch, tmp_path
):
    from mkv_episode_matcher.backend.routers import rip as rip_router
    from mkv_episode_matcher.core import config_manager
    from mkv_episode_matcher.core.models import Config
    from mkv_episode_matcher.pipeline_queue import PipelineQueueStore

    orch_dir = tmp_path / "orchestration"
    orch_dir.mkdir()
    job_store = OrchestrationStore(orch_dir / "jobs.sqlite3")
    pipeline_store = PipelineQueueStore(orch_dir / "pipeline.sqlite3")
    preview, _, _ = _preview(tmp_path)
    job = job_store.create_job(preview, idempotency_key="fp-release-job")
    fingerprint = re.search(
        r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"]
    )[1]
    job_store.authorize(
        job.job_id,
        expected_plan_sha256=job.plan_sha256,
        idempotency_key="fp-release-auth",
    )
    job_store.queue(job.job_id, idempotency_key="fp-release-queue")
    job_store.claim_for_dispatch(job.job_id, idempotency_key="fp-release-run")
    job_store.register_family_scan_inputs(job.job_id, ((fingerprint, "movie-001"),))
    assert "movie-001" in job_store.pending_family_media_ids(default=True)

    saved = {"cfg": Config(cache_dir=tmp_path / "cache", automatic_family_scan=True)}

    class _FakeManager:
        def load(self):
            return saved["cfg"]

        def save(self, cfg):
            saved["cfg"] = cfg

    monkeypatch.setattr(config_manager, "get_config_manager", lambda: _FakeManager())
    monkeypatch.setattr(rip_router, "get_orchestration_store", lambda: job_store)
    monkeypatch.setattr(rip_router, "get_pipeline_queue_store", lambda: pipeline_store)

    resp = rip_router.set_default_family_scan(
        rip_router.DefaultFamilyScanRequest(enabled=False, release_waiting=True)
    )
    assert resp["automatic_family_scan"] is False
    assert resp["waiting_family_scan_count"] == 0
    assert resp["released_media_ids"] == ["movie-001"]
    assert "movie-001" not in job_store.pending_family_media_ids(default=True)
    assert "movie-001" not in job_store.pending_family_media_ids(default=False)


def test_jellyfin_resolution_label_widescreen_1920x800():
    from mkv_episode_matcher.media.organizer import jellyfin_resolution_label

    assert (
        jellyfin_resolution_label(800, "progressive", width=1920)
        == "widescreen 1920x800"
    )
    assert jellyfin_resolution_label(1080, "progressive", width=1920) == "1080p"
    assert jellyfin_resolution_label(800, "progressive") == "800p"


def test_local_vision_accepts_custom_base_url():
    from mkv_episode_matcher.media.family_vision import LocalVision

    with LocalVision(base_url="http://127.0.0.1:11435/") as vision:
        assert vision.base_url == "http://127.0.0.1:11435"


def test_family_scan_queue_list_skip_and_requeue(tmp_path):
    store = OrchestrationStore(tmp_path / "jobs.sqlite3")
    preview, _, _ = _preview(tmp_path)
    job = store.create_job(preview, idempotency_key="queue-test-job")
    fingerprint = re.search(
        r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"]
    )[1]
    store.register_family_scan_inputs(job.job_id, ((fingerprint, "movie-q1"),))

    items = store.list_family_scan_queue(default=True)
    assert len(items) == 1
    assert items[0]["media_id"] == "movie-q1"
    assert items[0]["state"] == "waiting"
    assert items[0]["enabled"] is True

    assert store.skip_family_scan(job.job_id, "movie-q1") is True
    assert store.skip_family_scan(job.job_id, "movie-q1") is False
    items = store.list_family_scan_queue(default=True)
    assert items[0]["state"] == "skipped"
    assert items[0]["enabled"] is False

    assert store.requeue_family_scan(job.job_id, "movie-q1") is True
    items = store.list_family_scan_queue(default=True)
    assert items[0]["state"] == "waiting"
    assert items[0]["enabled"] is True


def test_family_queue_api_routes(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from mkv_episode_matcher.backend.routers import family as family_router
    from mkv_episode_matcher.core import config_manager
    from mkv_episode_matcher.core.models import Config
    from mkv_episode_matcher.pipeline_queue import PipelineQueueStore

    orch_dir = tmp_path / "orchestration"
    orch_dir.mkdir()
    job_store = OrchestrationStore(orch_dir / "jobs.sqlite3")
    pipeline_store = PipelineQueueStore(orch_dir / "pipeline.sqlite3")
    review_store = family_router.FamilyReviewStore(root=orch_dir)
    preview, _, _ = _preview(tmp_path)
    job = job_store.create_job(preview, idempotency_key="api-queue-job")
    fingerprint = re.search(
        r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"]
    )[1]
    job_store.register_family_scan_inputs(
        job.job_id,
        ((fingerprint, "Movie-Test--disc-01-" + fingerprint + "-title-000"),),
    )
    job_store.settle_family_scan(
        job.job_id, "Movie-Test--disc-01-" + fingerprint + "-title-000", "skipped"
    )

    cfg = Config(cache_dir=tmp_path / "cache", automatic_family_scan=True)
    monkeypatch.setattr(
        config_manager, "get_config_manager", lambda: SimpleNamespace(load=lambda: cfg)
    )
    monkeypatch.setattr(family_router, "get_orchestration_store", lambda: job_store)
    monkeypatch.setattr(
        family_router, "get_pipeline_queue_store", lambda: pipeline_store
    )

    res = family_router.list_family_queue(review_store)
    assert len(res["items"]) == 1
    assert res["items"][0]["state"] == "skipped"
    assert res["items"][0]["title_index"] == 0
    assert res["worker"]["automatic_family_scan"] is True

    mid = "Movie-Test--disc-01-" + fingerprint + "-title-000"
    assert family_router.retry_family_queue_item(job.job_id, mid) == {"requeued": True}
    with pytest.raises(HTTPException) as caught:
        family_router.retry_family_queue_item(job.job_id, mid)
    assert caught.value.status_code == 404
    assert family_router.skip_family_queue_item(job.job_id, mid) == {"skipped": True}


def test_failed_family_scan_stays_held_until_explicit_skip_or_release(tmp_path):
    store = OrchestrationStore(tmp_path / "jobs.sqlite3")
    preview, _, _ = _preview(tmp_path)
    job = store.create_job(preview, idempotency_key="failed-hold-job")
    fingerprint = re.search(
        r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"]
    )[1]
    store.authorize(
        job.job_id,
        expected_plan_sha256=job.plan_sha256,
        idempotency_key="failed-hold-auth",
    )
    store.queue(job.job_id, idempotency_key="failed-hold-queue")
    store.claim_for_dispatch(job.job_id, idempotency_key="failed-hold-run")
    store.register_family_scan_inputs(job.job_id, ((fingerprint, "movie-failed"),))
    store.complete(job.job_id, idempotency_key="failed-hold-done", completed_count=1)
    store.settle_family_scan(job.job_id, "movie-failed", "failed")

    assert "movie-failed" in store.pending_family_media_ids(default=True)
    assert "movie-failed" not in store.pending_family_media_ids(default=False)

    assert store.skip_family_scan(job.job_id, "movie-failed") is True
    assert "movie-failed" not in store.pending_family_media_ids(default=True)

    assert store.requeue_family_scan(job.job_id, "movie-failed") is True
    store.settle_family_scan(job.job_id, "movie-failed", "failed")
    assert store.release_waiting_family_scans() == ["movie-failed"]
    assert "movie-failed" not in store.pending_family_media_ids(default=True)


@pytest.mark.parametrize("location", ["staging", "archive", "discarded"])
def test_organized_and_discarded_family_scan_handoff(tmp_path, monkeypatch, location):
    preview, _, staging = _preview(tmp_path)
    archive_root = tmp_path / "delete-queue"
    archive_root.mkdir()
    store = OrchestrationStore(tmp_path / "jobs.sqlite3")
    job = store.create_job(preview, idempotency_key=f"org-job-{location}")
    fingerprint = re.search(
        r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"]
    )[1]
    media_id = f"movie-{location}"
    rip_source = staging / f"{media_id}.mkv"
    archive_source = archive_root / f"{media_id}.mkv"
    if location == "staging":
        rip_source.write_bytes(b"staging original mkv")
        rip_size = rip_source.stat().st_size
        org_payload = {
            "mode": "organized-media-contract",
            "media_id": media_id,
            "archived_source_path": None,
            "archived_source_size_bytes": None,
        }
    elif location == "archive":
        archive_source.write_bytes(b"archived original mkv")
        rip_size = 123
        org_payload = {
            "mode": "organized-media-contract",
            "media_id": media_id,
            "archived_source_path": str(archive_source),
            "archived_source_size_bytes": archive_source.stat().st_size,
        }
    else:
        rip_source.write_bytes(b"discarded short clip")
        rip_size = rip_source.stat().st_size
        org_payload = {"mode": "verified-rip-contract", "media_id": media_id}

    rip_path = tmp_path / f"{media_id}.rip.json"
    rip_path.write_text(
        json.dumps({
            "mode": "verified-rip-contract",
            "media_id": media_id,
            "source_path": str(rip_source),
            "source_size_bytes": rip_size,
            "disc_fingerprint": fingerprint,
        }),
        encoding="utf-8",
    )
    art_path = tmp_path / f"{media_id}.art.json"
    art_path.write_text(json.dumps(org_payload), encoding="utf-8")

    # Note: real completed organize items carry artifact.stage == "transcode".
    item = SimpleNamespace(
        media_id=media_id,
        stage="identify" if location == "discarded" else "organize",
        state="discarded" if location == "discarded" else "completed",
        artifact=build_artifact(
            "rip" if location == "discarded" else "transcode", art_path
        ),
    )
    pipeline = SimpleNamespace(
        get=lambda _: item,
        rip_artifact=lambda _: build_artifact("rip", rip_path),
        is_paused=lambda: False,
    )
    store.authorize(
        job.job_id,
        expected_plan_sha256=job.plan_sha256,
        idempotency_key=f"org-auth-{location}",
    )
    store.queue(job.job_id, idempotency_key=f"org-queue-{location}")
    store.claim_for_dispatch(job.job_id, idempotency_key=f"org-run-{location}")
    store.register_family_scan_inputs(job.job_id, ((fingerprint, media_id),))
    store.complete(
        job.job_id, idempotency_key=f"org-done-{location}", completed_count=1
    )
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.family_scan.resolve_ffprobe_path",
        lambda path: path,
    )
    calls = []
    worker = FamilyScanWorker(
        store, pipeline, analyzer=lambda *args: calls.append(args)
    )
    config = SimpleNamespace(
        automatic_processing_enabled=True,
        automatic_family_scan=True,
        family_analyzer_path=tmp_path / "analyzer.exe",
        rip_output_root=staging,
        deletion_staging_root=archive_root,
        ffprobe_path=tmp_path / "ffprobe.exe",
        cache_dir=tmp_path / "cache",
    )
    expected_scan = location in {"staging", "archive"}
    assert worker.process_one(config) is expected_scan
    if location == "discarded":
        assert store.family_scan_status(job.job_id)[1] == {fingerprint: "skipped"}
        assert not calls
    else:
        assert len(calls) == 1
        expected_path = rip_source if location == "staging" else archive_source
        assert calls[0][1] == expected_path
        assert store.family_scan_status(job.job_id)[1] == {fingerprint: "ready"}


def test_fallback_timing_runtime_autodetects_and_queue_hides_discarded(
    tmp_path, monkeypatch
):
    from mkv_episode_matcher.backend import family_scan as fs
    from mkv_episode_matcher.backend.routers import family as family_router
    from mkv_episode_matcher.core import config_manager
    from mkv_episode_matcher.core.models import Config
    from mkv_episode_matcher.media import family_setup

    py_path = tmp_path / "python.exe"
    snap_dir = tmp_path / "snap"
    py_path.write_bytes(b"exe")
    snap_dir.mkdir()
    monkeypatch.setattr(
        family_setup,
        "detected_timing_tools",
        lambda: [
            {"label": "ReScript", "python": str(py_path), "snapshot": str(snap_dir)}
        ],
    )
    monkeypatch.setattr(fs, "check_timing_runtime", lambda _p, _s: None)
    cfg = Config(
        cache_dir=tmp_path / "cache",
        external_ai_fallback_local=True,
        automatic_family_scan=True,
    )
    got_py, got_snap = fs._resolve_fallback_timing_runtime(cfg)
    assert got_py == py_path
    assert got_snap == snap_dir

    orch_dir = tmp_path / "orchestration"
    orch_dir.mkdir()
    jobs = OrchestrationStore(orch_dir / "jobs.sqlite3")
    preview, _, _ = _preview(tmp_path)
    job = jobs.create_job(preview, idempotency_key="hide-disc-job")
    fp = re.search(r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"])[
        1
    ]
    jobs.register_family_scan_inputs(job.job_id, ((fp, "keep-me"), (fp, "drop-me")))
    states = {"keep-me": "queued", "drop-me": "discarded"}
    pipeline = SimpleNamespace(
        get=lambda mid: SimpleNamespace(state=states[mid], artifact=None),
        is_paused=lambda: False,
    )
    monkeypatch.setattr(
        config_manager, "get_config_manager", lambda: SimpleNamespace(load=lambda: cfg)
    )
    monkeypatch.setattr(family_router, "get_orchestration_store", lambda: jobs)
    monkeypatch.setattr(family_router, "get_pipeline_queue_store", lambda: pipeline)
    res = family_router.list_family_queue(
        family_router.FamilyReviewStore(root=orch_dir)
    )
    assert [row["media_id"] for row in res["items"]] == ["keep-me"]


def test_hash_cache_and_cpu_gated_prehash(tmp_path, monkeypatch):
    import hashlib
    import threading

    from mkv_episode_matcher.backend import family_scan as fs

    cache_path = tmp_path / "orchestration" / "family-hash-cache.json"
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"first-content-123456")
    expected = hashlib.sha256(b"first-content-123456").hexdigest()
    stop = threading.Event()

    # First call computes & caches digest; second call hits cache immediately.
    assert fs._hash_file_cached(movie, cache_path, stop) == expected
    assert fs._lookup_cached_hash(movie, cache_path) == expected

    # Modifying size invalidates cache and recomputes digest.
    movie.write_bytes(b"updated-longer-content-987654321")
    updated_expected = hashlib.sha256(b"updated-longer-content-987654321").hexdigest()
    assert fs._lookup_cached_hash(movie, cache_path) is None
    assert fs._hash_file_cached(movie, cache_path, stop) == updated_expected

    # Pre-hasher skips when CPU >= threshold or active hash is running, and caches when idle.
    preview, _, staging = _preview(tmp_path)
    jobs = OrchestrationStore(tmp_path / "jobs.sqlite3")
    job = jobs.create_job(preview, idempotency_key="prehash-job")
    fp = re.search(r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"])[
        1
    ]
    jobs.authorize(
        job.job_id,
        expected_plan_sha256=job.plan_sha256,
        idempotency_key="prehash-auth",
    )
    jobs.queue(job.job_id, idempotency_key="prehash-queue")
    jobs.claim_for_dispatch(job.job_id, idempotency_key="prehash-run")
    jobs.register_family_scan_inputs(job.job_id, ((fp, "prehash-item"),))
    jobs.complete(job.job_id, idempotency_key="prehash-done", completed_count=1)

    staged_mkv = staging / "prehash-item.mkv"
    staged_mkv.write_bytes(b"prehash-synthetic-mkv")
    rip_json = tmp_path / "prehash.rip.json"
    rip_json.write_text(
        json.dumps({
            "mode": "verified-rip-contract",
            "media_id": "prehash-item",
            "source_path": str(staged_mkv),
            "source_size_bytes": staged_mkv.stat().st_size,
            "disc_fingerprint": fp,
        }),
        encoding="utf-8",
    )
    id_json = tmp_path / "prehash.id.json"
    id_json.write_text(
        json.dumps({
            "mode": "identified-episode-contract",
            "source_path": str(staged_mkv),
            "family_main_feature": True,
        }),
        encoding="utf-8",
    )
    item = SimpleNamespace(
        media_id="prehash-item",
        stage="transcode",
        state="queued",
        artifact=build_artifact("identify", id_json),
    )
    pipeline = SimpleNamespace(
        get=lambda _: item,
        rip_artifact=lambda _: build_artifact("rip", rip_json),
        is_paused=lambda: False,
    )
    worker = FamilyScanWorker(jobs, pipeline)
    cfg = SimpleNamespace(
        automatic_processing_enabled=True,
        automatic_family_scan=True,
        rip_output_root=staging,
        deletion_staging_root=None,
        cache_dir=tmp_path / "cache",
    )
    worker_cache = cfg.cache_dir.parent / "orchestration" / "family-hash-cache.json"

    monkeypatch.setattr(fs, "_cpu_busy_pct", lambda: 90.0)
    assert worker.prehash_one(cfg) is False
    assert fs._lookup_cached_hash(staged_mkv, worker_cache) is None

    monkeypatch.setattr(fs, "_cpu_busy_pct", lambda: 20.0)
    worker._active_hashing.set()
    assert worker.prehash_one(cfg) is False
    worker._active_hashing.clear()

    assert worker.prehash_one(cfg) is True
    assert (
        fs._lookup_cached_hash(staged_mkv, worker_cache)
        == hashlib.sha256(b"prehash-synthetic-mkv").hexdigest()
    )
    assert worker.prehash_one(cfg) is False  # Already cached.


def test_three_level_family_scan_mode_precedence_and_tv_disc_scope(
    tmp_path, monkeypatch
):
    from mkv_episode_matcher.backend.routers import family as family_router

    store = OrchestrationStore(tmp_path / "jobs.sqlite3")
    preview, _, _ = _preview(tmp_path)
    job = store.create_job(preview, idempotency_key="scan-mode-test-01")
    fp = re.search(r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"])[
        1
    ]
    ep1 = f"show--disc-01-{fp}-title-000"
    ep2 = f"show--disc-01-{fp}-title-001"
    store.register_family_scan_inputs(job.job_id, ((fp, ep1), (fp, ep2)))

    # 1. Global default when no disc or video override exists.
    assert store.resolve_family_scan_mode(job.job_id, ep1, default_mode="balanced") == (
        "balanced",
        "default",
    )

    # 2. Disc override applies to all episodes on the disc.
    assert store.set_family_scan_mode_for_disc(job.job_id, fp, "fast_vision") is True
    assert store.resolve_family_scan_mode(job.job_id, ep1, default_mode="balanced") == (
        "fast_vision",
        "disc",
    )
    assert store.resolve_family_scan_mode(job.job_id, ep2, default_mode="balanced") == (
        "fast_vision",
        "disc",
    )

    # 3. Single-video override only affects that episode.
    assert store.set_family_scan_mode_for_video(job.job_id, ep1, "audio_only") is True
    assert store.resolve_family_scan_mode(job.job_id, ep1, default_mode="balanced") == (
        "audio_only",
        "video",
    )
    assert store.resolve_family_scan_mode(job.job_id, ep2, default_mode="balanced") == (
        "fast_vision",
        "disc",
    )

    # 4. API route with scope="disc" clears per-video overrides across the TV disc.
    from types import SimpleNamespace

    monkeypatch.setattr(
        family_router,
        "get_config_manager",
        lambda: SimpleNamespace(
            load=lambda: SimpleNamespace(
                automatic_family_scan=True,
                family_scan_mode="balanced",
            )
        ),
    )
    monkeypatch.setattr(family_router, "get_orchestration_store", lambda: store)
    resp = family_router.update_family_queue_scan_mode(
        job.job_id,
        ep2,
        family_router.UpdateQueueScanModeRequest(
            scan_mode="split_dialogue_vision", scope="disc"
        ),
    )
    assert resp["updated"] is True
    assert resp["scan_mode"] == "split_dialogue_vision"
    assert store.resolve_family_scan_mode(job.job_id, ep1, default_mode="balanced") == (
        "split_dialogue_vision",
        "disc",
    )
    assert store.resolve_family_scan_mode(job.job_id, ep2, default_mode="balanced") == (
        "split_dialogue_vision",
        "disc",
    )

    rows = store.list_family_scan_queue(default=True, default_mode="balanced")
    assert all(
        r["scan_mode"] == "split_dialogue_vision" and r["scan_mode_source"] == "disc"
        for r in rows
    )
    assert all(r["video_scan_mode"] is None for r in rows)


def test_sqlite_migration_adds_scan_mode_columns_to_existing_db(tmp_path):
    import sqlite3

    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                plan_sha256 TEXT NOT NULL,
                preview_json TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                authorization_sha256 TEXT,
                executor_attached INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE job_pipeline_settings (
                job_id TEXT PRIMARY KEY,
                content_hint TEXT,
                handbrake_profile_id TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE family_scan_preferences (
                job_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                enabled INTEGER NOT NULL,
                PRIMARY KEY (job_id, fingerprint)
            );
            CREATE TABLE family_scan_inputs (
                job_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                media_id TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'waiting',
                PRIMARY KEY (job_id, media_id)
            );
            """
        )
    OrchestrationStore(db_path)
    with sqlite3.connect(db_path) as db:
        for table, col in (
            ("job_pipeline_settings", "family_scan_mode"),
            ("family_scan_preferences", "scan_mode"),
            ("family_scan_inputs", "scan_mode"),
        ):
            cols = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            assert col in cols


def test_reconcile_family_scans_requeues_interrupted_scanning_to_waiting(tmp_path):
    store = OrchestrationStore(tmp_path / "jobs.sqlite3")
    preview, _, _ = _preview(tmp_path)
    job = store.create_job(preview, idempotency_key="reconcile-scan-01")
    fp = re.search(r"/([0-9a-f]{16})/", job.preview["jobs"][0]["staging_destination"])[
        1
    ]
    media_id = f"movie-{fp}-title-000"
    store.authorize(
        job.job_id,
        expected_plan_sha256=job.plan_sha256,
        idempotency_key="reconcile-auth-01",
    )
    store.queue(job.job_id, idempotency_key="reconcile-queue-01")
    store.claim_for_dispatch(job.job_id, idempotency_key="reconcile-claim-01")
    store.complete(job.job_id, idempotency_key="reconcile-done-01", completed_count=1)
    store.register_family_scan_inputs(job.job_id, ((fp, media_id),))
    assert store.claim_family_scan(job.job_id, media_id, default=True) is True

    # Simulate restart after crash: scanning returns to waiting so chunks resume.
    store.reconcile_family_scans()
    candidates = store.family_scan_candidates(default=True)
    assert candidates == ((job.job_id, fp, media_id),)


def test_display_labels_strip_jellyfin_resolution_suffixes(tmp_path):
    from mkv_episode_matcher.backend.family_scan import (
        _contract_library_relative,
        _display_label_for_item,
    )
    from mkv_episode_matcher.backend.routers.family import _queue_display_title

    c1 = tmp_path / "c1.json"
    c1.write_text(
        json.dumps({
            "mode": "verified-transcode-contract",
            "library_relative": (
                "Transformers - Dark of the Moon/"
                "Transformers - Dark of the Moon - 800p.mkv"
            ),
        }),
        encoding="utf-8",
    )
    c2 = tmp_path / "c2.json"
    c2.write_text(
        json.dumps({
            "mode": "verified-transcode-contract",
            "library_relative": (
                "Transformers Revenge of the Fallen/"
                "Transformers Revenge of the Fallen - widescreen 1920x800.mkv"
            ),
        }),
        encoding="utf-8",
    )
    item1 = SimpleNamespace(media_id="m1", artifact=SimpleNamespace(contract_path=c1))
    item2 = SimpleNamespace(media_id="m2", artifact=SimpleNamespace(contract_path=c2))
    pipeline = SimpleNamespace(get=lambda mid: item1 if mid == "m1" else item2)

    assert _display_label_for_item(item1) == "Transformers - Dark of the Moon"
    assert _display_label_for_item(item2) == "Transformers Revenge of the Fallen"
    assert _queue_display_title(pipeline, "m1") == "Transformers - Dark of the Moon"
    assert _queue_display_title(pipeline, "m2") == "Transformers Revenge of the Fallen"
    assert _contract_library_relative(item1) == (
        "Transformers - Dark of the Moon/Transformers - Dark of the Moon - 800p.mkv"
    )
    assert _contract_library_relative(item2) == (
        "Transformers Revenge of the Fallen/"
        "Transformers Revenge of the Fallen - widescreen 1920x800.mkv"
    )
