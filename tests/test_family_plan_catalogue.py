from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mkv_episode_matcher.backend.catalogue_worker import CatalogueContributionWorker
from mkv_episode_matcher.backend.family_review_store import FamilyReviewStore
from mkv_episode_matcher.backend.routers import family as family_router
from mkv_episode_matcher.core.models import Config
from mkv_episode_matcher.disc.catalogue_contributions import (
    CatalogueContributionStore,
    CatalogueDiscSnapshot,
    CatalogueSnapshotTitle,
)
from mkv_episode_matcher.disc.family_plan_catalogue import (
    FamilyPlanError,
    FamilyPlanStore,
    build_family_plan_payload,
    canonical_plan_sha256,
    extract_disc_binding_from_source_path,
    revision_from_family_plan,
    validate_family_plan_payload,
)
from mkv_episode_matcher.disc.ripweaver_catalogue import (
    RipWeaverCatalogueClient,
)
from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    FamilyFilterError,
    FamilyRevision,
    Finding,
    Override,
    Span,
    effective_edits,
    write_record,
)
from mkv_episode_matcher.media.family_words import WordTimeline

_FP = "0123456789abcdef"
_CONTENT_HASH = "ABCDEF0123456789ABCDEF0123456789"
_SRC_SHA = "a" * 64
_REV_SHA = "b" * 64
_TOKEN = "rwc_" + "x" * 40


def _sample_revision() -> FamilyRevision:
    evidence = FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256=_SRC_SHA,
        duration_ms=120_000,
        audio_stream_index=1,
        completed_categories=("sexual_dialogue", "sexual_scene", "profanity"),
        findings=(
            Finding(
                finding_id="dlg-0001",
                category="sexual_dialogue",
                uncertain=False,
                start_ms=10_000,
                end_ms=12_500,
            ),
            Finding(
                finding_id="vis-0001",
                category="sexual_scene",
                uncertain=True,
                start_ms=40_000,
                end_ms=55_000,
            ),
            Finding(
                finding_id="prof-0001",
                category="profanity",
                uncertain=False,
                start_ms=70_000,
                end_ms=71_000,
            ),
        ),
    )
    return FamilyRevision(
        evidence=evidence,
        include_profanity=True,
        overrides=(
            Override(decision="restore", finding_id="dlg-0001", span=None),
            Override(
                decision="skip",
                finding_id="vis-0001",
                span=Span(start_ms=39_000, end_ms=56_000),
            ),
            Override(
                decision="restore",
                finding_id=None,
                span=Span(start_ms=70_200, end_ms=70_500),
            ),
        ),
    )


def _schema_v4_response(*, family_plans_supported: bool = False) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": 4,
        "service_version": "1.0.0",
        "public_lookup": False,
        "installation_registration": True,
        "metered_lookup": True,
        "manual_lookup_after_prompt": True,
        "contribution_credits": False,
        "support_checkout": True,
        "authenticated_submissions": True,
        "automatic_piecewise_consensus": False,
        "provisional_help": True,
        "independent_quorum": 2,
        "human_moderation_required": True,
        "submissions_quarantined": True,
        "quarantine_publication_enabled": False,
        "attachments_accepted": False,
        "media_accepted": False,
    }
    if family_plans_supported:
        payload["family_plans_supported"] = True
        payload["family_plan_schema_version"] = 1
        payload["family_plan_submissions_quarantined"] = True
    return payload


class _FakeResponse:
    def __init__(self, status_code: int, payload: object):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_build_plan_privacy_and_strict_validation() -> None:
    revision = _sample_revision()
    payload = build_family_plan_payload(
        revision,
        revision_sha256=_REV_SHA,
        disc_fingerprint=_FP,
        content_hash=_CONTENT_HASH,
        title_index=4,
        source_file="00800.mpls",
        segment_map=("501", "502"),
        media_type="bluray",
        media_title="Example Movie",
        media_year=2007,
        metadata_map={"dlg-0001": {"tier": "Mild", "action": "mute"}},
    )
    assert payload["mode"] == "ripweaver-family-plan"
    assert payload["schema_version"] == 1
    assert payload["disc_fingerprint"] == _FP
    assert payload["decisions"][0]["tier"] == "mild"
    assert payload["decisions"][0]["final_decision"] == "restore"
    assert payload["decisions"][1]["final_decision"] == "skip"
    assert payload["decisions"][1]["user_modified"] is True
    assert len(payload["range_restores"]) == 1
    assert len(payload["effective_edits"]) >= 2

    # Ensure no private/transcript keys exist
    serialized = json.dumps(payload)
    for forbidden in ("transcript", "words", "quote", "source_path", "C:\\"):
        assert forbidden not in serialized

    # Extra key rejected
    bad = dict(payload)
    bad["transcript"] = "forbidden"
    with pytest.raises(FamilyPlanError):
        validate_family_plan_payload(bad)

    # Path separator in media_title rejected
    bad_title = dict(payload)
    bad_title["media_title"] = r"Movies\Example"
    with pytest.raises(FamilyPlanError):
        validate_family_plan_payload(bad_title)


def test_extract_disc_binding_and_snapshot_enrichment(tmp_path: Path) -> None:
    store = CatalogueContributionStore(tmp_path / "catalogue.sqlite3")
    store.record_snapshot(
        CatalogueDiscSnapshot(
            content_hash=_CONTENT_HASH,
            disc_fingerprint=_FP,
            media_type="bluray",
            release_name="Example Release",
            titles=(
                CatalogueSnapshotTitle(
                    title_index=4,
                    source_file="00800.mpls",
                    segment_map=("501", "502"),
                    duration_seconds=120,
                    size_bytes=123456,
                ),
            ),
        )
    )
    mkv = tmp_path / f"Example--disc-01-{_FP}-title-004.mkv"
    binding = extract_disc_binding_from_source_path(mkv, catalogue_store=store)
    assert binding is not None
    assert binding.disc_fingerprint == _FP
    assert binding.title_index == 4
    assert binding.content_hash == _CONTENT_HASH
    assert binding.source_file == "00800.mpls"
    assert binding.segment_map == ("501", "502")
    assert binding.media_type == "bluray"
    assert binding.release_name == "Example Release"


def test_family_plan_store_supersede_and_idempotency(tmp_path: Path) -> None:
    plan_store = FamilyPlanStore(tmp_path / "plans.sqlite3")
    rev1 = _sample_revision()
    p1 = build_family_plan_payload(
        rev1,
        revision_sha256=_REV_SHA,
        disc_fingerprint=_FP,
        title_index=4,
        media_title="Example Movie",
    )
    saved1 = plan_store.record_plan(p1, queue_for_upload=False)
    assert saved1["state"] == "local_only"
    assert plan_store.pending(limit=5) == ()

    # Upgrade local_only -> pending
    queued1 = plan_store.record_plan(p1, queue_for_upload=True)
    assert queued1["state"] == "pending"
    assert queued1["payload_sha256"] == saved1["payload_sha256"]

    # Recording a newer pending plan for same (fingerprint, title_index) supersedes p1
    p2 = build_family_plan_payload(
        rev1.revise(Override(decision="restore", finding_id="prof-0001", span=None)),
        revision_sha256="c" * 64,
        disc_fingerprint=_FP,
        title_index=4,
        media_title="Example Movie",
    )
    queued2 = plan_store.record_plan(p2, queue_for_upload=True)
    assert queued2["state"] == "pending"
    status = plan_store.status()
    assert status["pending"] == 1
    assert status["superseded"] == 1

    # Fail once with backoff, then verify mark_sent requires pending state
    plan_store.mark_failed(str(queued2["payload_sha256"]), error_type="TimeoutError")
    records = plan_store.list_records(disc_fingerprint=_FP)
    row = next(r for r in records if r["payload_sha256"] == queued2["payload_sha256"])
    assert row["attempt_count"] == 1
    assert row["last_error_type"] == "TimeoutError"

    plan_store.mark_sent(str(queued2["payload_sha256"]), submission_id="fps_123")
    re_sent = plan_store.record_plan(p2, queue_for_upload=True)
    assert re_sent["state"] == "sent"
    assert re_sent["submission_id"] == "fps_123"


def test_revision_from_family_plan_round_trip_and_duration_guard() -> None:
    original = _sample_revision()
    plan = build_family_plan_payload(
        original,
        revision_sha256=_REV_SHA,
        disc_fingerprint=_FP,
        title_index=4,
    )
    rebuilt = revision_from_family_plan(
        plan,
        source_sha256="d" * 64,
        duration_ms=120_500,
        audio_stream_index=2,
    )
    assert effective_edits(rebuilt) == effective_edits(original)
    assert rebuilt.evidence.source_sha256 == "d" * 64
    assert rebuilt.evidence.audio_stream_index == 2

    # Minimal effective_edits-only server plan
    minimal = {
        "schema_version": 1,
        "mode": "ripweaver-family-plan",
        "disc_fingerprint": _FP,
        "duration_ms": 120_000,
        "include_profanity": False,
        "effective_edits": [{"start_ms": 5000, "end_ms": 9000, "action": "skip"}],
    }
    rebuilt_min = revision_from_family_plan(
        minimal, source_sha256="e" * 64, duration_ms=120_000, audio_stream_index=0
    )
    assert [(e.start_ms, e.end_ms, e.action) for e in effective_edits(rebuilt_min)] == [
        (5000, 9000, "skip")
    ]

    # Duration mismatch > 2000 ms refused
    with pytest.raises(FamilyFilterError, match="duration does not match"):
        revision_from_family_plan(
            plan,
            source_sha256="d" * 64,
            duration_ms=125_000,
            audio_stream_index=2,
        )


def test_catalogue_client_backwards_compat_and_family_plan_endpoints() -> None:
    # Legacy schema_version 4 without family_plans_supported remains compatible
    legacy_client = RipWeaverCatalogueClient(
        base_url="https://api.example.test",
        request=lambda *_a, **_k: _FakeResponse(
            200, _schema_v4_response(family_plans_supported=False)
        ),
    )
    legacy_caps = legacy_client.capabilities()
    assert legacy_caps.compatible is True
    assert legacy_caps.family_plans_supported is False

    # New server advertising family_plans_supported
    plan = build_family_plan_payload(
        _sample_revision(),
        revision_sha256=_REV_SHA,
        disc_fingerprint=_FP,
        title_index=4,
    )
    digest = canonical_plan_sha256(plan)

    def fake_request(method: str, url: str, **_kwargs):
        if method == "GET" and url.endswith("/v1/schema"):
            return _FakeResponse(200, _schema_v4_response(family_plans_supported=True))
        if method == "POST" and url.endswith("/v1/family-plans/submissions"):
            return _FakeResponse(
                202,
                {
                    "submission_id": "fps_abc123",
                    "disc_fingerprint": _FP,
                    "payload_sha256": digest,
                    "status": "pending",
                    "validation_version": 1,
                    "publication_eligible": False,
                },
            )
        if method == "GET" and f"/v1/family-plans/by-fingerprint/{_FP}" in url:
            return _FakeResponse(
                200,
                {
                    "disc_fingerprint": _FP,
                    "plans": [
                        {
                            "plan_id": "fp_001",
                            "content_hash": _CONTENT_HASH,
                            "title_index": 4,
                            "state": "confirmed",
                            "independent_support": 2,
                            "plan": plan,
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected request: {method} {url}")

    client = RipWeaverCatalogueClient(
        base_url="https://api.example.test", request=fake_request
    )
    caps = client.capabilities()
    assert caps.compatible is True
    assert caps.family_plans_supported is True
    assert caps.family_plan_schema_version == 1

    receipt = client.contribute_family_plan(
        plan,
        token=_TOKEN,
        idempotency_key=f"family-plan-{digest}",
        client_version="0.1.0",
    )
    assert receipt.submission_id == "fps_abc123"
    assert receipt.payload_sha256 == digest
    assert receipt.publication_eligible is False

    found = client.lookup_family_plans(_FP, token=_TOKEN, title_index=4)
    assert len(found) == 1
    assert found[0].plan_id == "fp_001"
    assert found[0].independent_support == 2


def test_worker_defers_until_server_advertises_family_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_store = FamilyPlanStore(tmp_path / "plans.sqlite3")
    contrib_store = CatalogueContributionStore(tmp_path / "contrib.sqlite3")
    plan = build_family_plan_payload(
        _sample_revision(),
        revision_sha256=_REV_SHA,
        disc_fingerprint=_FP,
        title_index=4,
    )
    saved = plan_store.record_plan(plan, queue_for_upload=True)
    digest = str(saved["payload_sha256"])

    cfg = Config(
        ripweaver_catalogue_enabled=True,
        ripweaver_catalogue_contributions_enabled=False,
        ripweaver_family_plan_sharing_enabled=True,
        ripweaver_catalogue_url="https://api.example.test",
    )
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.catalogue_worker.get_config_manager",
        lambda: MagicMock(load=lambda: cfg),
    )
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.catalogue_worker.load_environment_settings",
        lambda: MagicMock(ripweaver_catalogue_token=_TOKEN),
    )

    # First turn: server lacks family_plans_supported -> defers cleanly
    fake_client = MagicMock()
    fake_client.capabilities.return_value = MagicMock(
        compatible=True, family_plans_supported=False
    )
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.catalogue_worker.RipWeaverCatalogueClient",
        lambda **_k: fake_client,
    )
    worker = CatalogueContributionWorker(
        contrib_store, MagicMock(), family_plan_store=plan_store
    )
    assert worker.run_once() is False
    row = plan_store.list_records()[0]
    assert row["state"] == "pending"
    assert row["attempt_count"] == 0
    fake_client.contribute_family_plan.assert_not_called()

    # Second turn: server supports family plans -> submits and marks sent
    fake_client.capabilities.return_value = MagicMock(
        compatible=True, family_plans_supported=True
    )
    fake_client.contribute_family_plan.return_value = MagicMock(
        payload_sha256=digest, submission_id="fps_live_1"
    )
    assert worker.run_once() is True
    row_after = plan_store.list_records()[0]
    assert row_after["state"] == "sent"
    assert row_after["submission_id"] == "fps_live_1"


def test_family_plan_api_routes_and_apply_to_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FamilyReviewStore(tmp_path / "orchestration")
    plan_store = FamilyPlanStore(tmp_path / "family-plans.sqlite3")
    contrib_store = CatalogueContributionStore(tmp_path / "contrib.sqlite3")

    words_path = tmp_path / "words.json"
    evidence_path = tmp_path / "evidence.json"
    source_mkv = tmp_path / f"Movie--disc-01-{_FP}-title-004.mkv"
    source_mkv.write_bytes(b"synthetic-mkv")
    source_sha = hashlib.sha256(b"synthetic-mkv").hexdigest()

    timeline = WordTimeline.model_validate({
        "mode": "family-filter-words",
        "schema_version": 1,
        "source_sha256": source_sha,
        "duration_ms": 120_000,
        "audio_stream_index": 1,
        "words": [{"text": "hello", "start": 1.0, "end": 1.5}],
    })
    write_record(words_path, timeline)
    evidence = _sample_revision().evidence.model_copy(
        update={"source_sha256": source_sha}
    )
    write_record(evidence_path, evidence)
    opened = store.open_local_session(
        label="Example Movie 2007",
        words_path=words_path,
        evidence_path=evidence_path,
        source_path=source_mkv,
    )
    session_id = opened["session_id"]
    assert opened["disc_fingerprint"] == _FP
    assert opened["title_index"] == 4

    cfg = Config(
        ripweaver_catalogue_enabled=True,
        ripweaver_family_plan_sharing_enabled=True,
        ripweaver_catalogue_url="https://api.example.test",
    )
    monkeypatch.setattr(
        family_router, "get_config_manager", lambda: MagicMock(load=lambda: cfg)
    )
    monkeypatch.setattr(family_router, "get_family_plan_store", lambda: plan_store)
    monkeypatch.setattr(
        family_router, "get_catalogue_contribution_store", lambda: contrib_store
    )
    monkeypatch.setattr(
        family_router,
        "load_environment_settings",
        lambda: MagicMock(ripweaver_catalogue_token=_TOKEN),
    )

    # Record & queue plan from session
    rec = family_router.record_session_family_plan(
        session_id,
        family_router.RecordPlanRequest(queue_for_server=True),
        store,
    )
    saved_plan = rec["plan"]
    assert saved_plan["state"] == "pending"
    assert saved_plan["disc_fingerprint"] == _FP

    # List local plans
    listed = family_router.list_local_family_plans(disc_fingerprint=_FP)
    assert len(listed["plans"]) == 1

    # Server lookup when server does not yet advertise family_plans_supported
    monkeypatch.setattr(
        family_router,
        "RipWeaverCatalogueClient",
        lambda **_k: MagicMock(
            capabilities=lambda: MagicMock(
                compatible=True, family_plans_supported=False
            )
        ),
    )
    srv = family_router.lookup_server_family_plans(disc_fingerprint=_FP)
    assert srv["supported"] is False
    assert srv["plans"] == []

    # Apply saved local plan directly to the session (creates new revision)
    applied = family_router.apply_family_plan(
        session_id,
        family_router.ApplyPlanRequest(payload_sha256=saved_plan["payload_sha256"]),
        store,
    )
    assert applied["session"]["revision_version"] == 2
    assert applied["session"]["can_undo"] is True

    # Apply directly to a fresh source MKV without prior AI scan
    monkeypatch.setattr(
        family_router, "resolve_ffprobe_path", lambda _p: tmp_path / "ffprobe.exe"
    )
    monkeypatch.setattr(
        "mkv_episode_matcher.backend.family_review_store._probe",
        lambda _ffprobe, _src: {
            "format": {"duration": "120.0"},
            "streams": [
                {
                    "index": 1,
                    "codec_type": "audio",
                    "disposition": {"default": 1, "comment": 0},
                    "tags": {"language": "eng"},
                }
            ],
        },
    )
    applied_src = family_router.apply_family_plan_to_source(
        family_router.ApplyPlanToSourceRequest(
            label="Fresh Rip Copy",
            source_path=str(source_mkv),
            payload_sha256=saved_plan["payload_sha256"],
        ),
        store,
    )
    src_session = applied_src["session"]
    assert src_session["disc_fingerprint"] == _FP
    assert src_session["word_count"] == 0
    assert src_session["effective_edit_count"] >= 1
