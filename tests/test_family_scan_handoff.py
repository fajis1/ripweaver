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
