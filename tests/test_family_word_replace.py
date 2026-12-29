"""Tests for Phase 2 word replacement schema, suggestions, guardrails, and API."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf

from mkv_episode_matcher.backend.family_review_store import FamilyReviewStore
from mkv_episode_matcher.backend.routers import family as family_router
from mkv_episode_matcher.media.family_audio_stem import apply_ramped_vocal_mute
from mkv_episode_matcher.media.family_filter import (
    Edit,
    FamilyEvidence,
    FamilyRevision,
    Finding,
    Override,
    Span,
    effective_edits,
)
from mkv_episode_matcher.media.family_word_replace import (
    ConfiguredWordReplacer,
    SpanReplacementSpec,
    build_span_replacement_specs,
    estimate_syllables,
    suggest_word_replacements,
    suggest_word_replacements_llm,
)


def _evidence(*findings: Finding, duration_ms: int = 20_000) -> FamilyEvidence:
    return FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256="a" * 64,
        duration_ms=duration_ms,
        audio_stream_index=1,
        completed_categories=("profanity", "sexual_dialogue", "sexual_scene"),
        findings=tuple(findings),
    )


def _wav_bytes(audio: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, audio.astype(np.float32), sr, format="WAV", subtype="FLOAT")
    return buf.getvalue()


def test_override_replacement_text_validation_and_backward_compat():
    # Old JSON without replacement_text still validates.
    old_ov = Override.model_validate_json('{"decision":"mute","finding_id":"f1"}')
    assert old_ov.replacement_text is None

    ok_ov = Override(decision="mute", finding_id="f1", replacement_text="  freaking  ")
    assert ok_ov.replacement_text == "freaking"

    with pytest.raises(ValueError):
        Override(decision="skip", finding_id="f1", replacement_text="fudge")
    with pytest.raises(ValueError):
        Override(decision="restore", finding_id="f1", replacement_text="fudge")
    with pytest.raises(ValueError):
        Override(decision="mute", finding_id="f1", replacement_text=r"C:\bad.wav")


def test_effective_edits_preserves_and_drops_replacement_on_clip():
    ev = _evidence(
        Finding(
            finding_id="f1",
            category="profanity",
            start_ms=1000,
            end_ms=1500,
            uncertain=False,
        ),
        Finding(
            finding_id="f2",
            category="profanity",
            start_ms=5000,
            end_ms=6000,
            uncertain=False,
        ),
        Finding(
            finding_id="s1",
            category="sexual_scene",
            start_ms=5500,
            end_ms=7000,
            uncertain=False,
        ),
    )
    rev = FamilyRevision(
        evidence=ev,
        include_profanity=True,
        overrides=(
            Override(decision="mute", finding_id="f1", replacement_text="shoot"),
            Override(decision="mute", finding_id="f2", replacement_text="fudge"),
        ),
    )
    edits = effective_edits(rev)
    mutes = [e for e in edits if e.action == "mute"]
    assert mutes[0].replacement_text == "shoot"
    # f2 was clipped by s1 (5500..7000), so replacement_text must be cleared.
    assert mutes[1].start_ms == 5000 and mutes[1].end_ms == 5500
    assert mutes[1].replacement_text is None


def test_estimate_syllables_and_context_ranked_suggestions():
    assert estimate_syllables("shit") == 1
    assert estimate_syllables("fucking") == 2
    assert estimate_syllables("freaking") == 2
    assert estimate_syllables("son of a gun") == 4

    interj = suggest_word_replacements(
        "fuck", before_text="Oh what the", after_text="", duration_ms=220
    )
    assert interj["inferred_role"] == "interj"
    assert interj["suggestions"][0]["word"] in {"fudge", "frick", "heck"}  # type: ignore[index]
    assert interj["suggestions"][0]["fit"] in {"great", "tight"}  # type: ignore[index]

    noun = suggest_word_replacements(
        "fuck", before_text="give a", after_text="", duration_ms=200
    )
    assert noun["inferred_role"] == "noun"
    assert noun["suggestions"][0]["word"] == "junk"  # type: ignore[index]

    stretch = suggest_word_replacements(
        "shit", before_text="this", after_text="is bad", duration_ms=190
    )
    assert any(s["fit"] == "great" for s in stretch["suggestions"])  # type: ignore[attr-defined]


def test_suggest_word_replacements_llm_filters_and_degrades():
    class _FakeResp:
        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def read(self, _n: int = -1) -> bytes:
            return self._data

    cfg = SimpleNamespace(
        external_ai_enabled=True,
        external_llm_url="http://127.0.0.1:11437",
        external_llm_model="bonsai-test",
    )
    payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps({
                        "replacements": [
                            {"word": "ridiculous", "reason": "fits emphasis"},
                            {"word": "fucking", "reason": "should be blocked"},
                            {"word": r"C:\bad.wav", "reason": "path blocked"},
                        ]
                    })
                }
            }
        ]
    }
    rows = suggest_word_replacements_llm(
        "fucking",
        before_text="that is",
        after_text="insane",
        duration_ms=370,
        config=cfg,
        urlopen=lambda *_a, **_kw: _FakeResp(payload),
    )
    assert [r["word"] for r in rows] == ["ridiculous"]
    assert rows[0]["source"] == "local_llm"

    def _boom(*_a, **_kw):
        raise OSError("offline")

    assert (
        suggest_word_replacements_llm(
            "damn",
            before_text="oh",
            after_text="man",
            duration_ms=200,
            config=cfg,
            urlopen=_boom,
        )
        == []
    )


def test_configured_word_replacer_replaces_only_selected_and_falls_back():
    sr = 16_000
    n = sr * 6  # 6 seconds slice
    t = np.arange(n, dtype=np.float32) / sr
    voc = (0.3 * np.sin(2 * np.pi * 220 * t))[:, None]
    inst = (0.1 * np.sin(2 * np.pi * 880 * t))[:, None]
    orig = voc + inst

    spec = SpanReplacementSpec(
        start_ms=2500, end_ms=3000, replacement_text="shoot", ref_text="hello world"
    )
    synth_clip = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(0.5 * sr)) / sr))[:, None]

    # Span 1 (2.5..3.0s) has spec -> replaced; Span 2 (4.0..4.5s) has no spec -> muted!
    replacer = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(synth_clip, sr),
    )
    mutes = [(int(2.5 * sr), int(3.0 * sr)), (int(4.0 * sr), int(4.5 * sr))]
    mixed = apply_ramped_vocal_mute(
        voc, inst, orig, mutes, sr, word_replacer=replacer, window_start_sample=0
    )
    span1_rms = float(np.sqrt(np.mean(np.square(mixed[int(2.6 * sr) : int(2.9 * sr)]))))
    span2_rms = float(np.sqrt(np.mean(np.square(mixed[int(4.1 * sr) : int(4.4 * sr)]))))
    # Replaced span stays loud (vocals replaced + inst); muted span drops to inst only.
    assert span1_rms > 0.18
    assert span2_rms < 0.09

    # Excessive stretch (>1.15x) falls back to vocal-stem muting.
    too_long = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(0.9 * sr)) / sr))[:, None]
    stretch_replacer = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(too_long, sr),
    )
    fallback_mix = apply_ramped_vocal_mute(
        voc, inst, orig, [mutes[0]], sr, word_replacer=stretch_replacer
    )
    fb_rms = float(np.sqrt(np.mean(np.square(fallback_mix[int(2.6 * sr) : int(2.9 * sr)]))))
    assert fb_rms < 0.09

    # Short silent reference (<1.5s active speech) falls back to vocal-stem muting.
    silent_voc = np.zeros_like(voc)
    silent_mix = apply_ramped_vocal_mute(
        silent_voc, inst, inst.copy(), [mutes[0]], sr, word_replacer=replacer
    )
    assert float(np.sqrt(np.mean(np.square(silent_mix[int(2.6 * sr) : int(2.9 * sr)])))) < 0.09


def test_build_span_replacement_specs_extracts_context_excluding_flagged():
    edits = (
        Edit(start_ms=2000, end_ms=2400, action="mute", replacement_text="freaking"),
        Edit(start_ms=4000, end_ms=4400, action="mute"),
    )
    words = [
        {"text": "That", "start_ms": 1000, "end_ms": 1300},
        {"text": "is", "start_ms": 1400, "end_ms": 1600},
        {"text": "fucking", "start_ms": 2000, "end_ms": 2400},
        {"text": "wild", "start_ms": 2500, "end_ms": 2900},
    ]
    specs = build_span_replacement_specs(edits, words)
    assert len(specs) == 1
    assert specs[0].replacement_text == "freaking"
    assert specs[0].ref_text == "That is wild"


def test_review_store_revise_and_suggest_replacements_route(tmp_path: Path):
    words_path = tmp_path / "words.json"
    words_path.write_text(
        json.dumps({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "a" * 64,
            "duration_ms": 10_000,
            "audio_stream_index": 1,
            "words": [
                {"text": "What", "start": 1.0, "end": 1.2, "nyraTiming": {"start": 1.0, "end": 1.2}},
                {"text": "the", "start": 1.25, "end": 1.4, "nyraTiming": {"start": 1.25, "end": 1.4}},
                {"text": "hell", "start": 1.5, "end": 1.8, "nyraTiming": {"start": 1.5, "end": 1.8}},
                {"text": "was", "start": 1.9, "end": 2.1, "nyraTiming": {"start": 1.9, "end": 2.1}},
                {"text": "that", "start": 2.15, "end": 2.4, "nyraTiming": {"start": 2.15, "end": 2.4}},
            ],
        }),
        encoding="utf-8",
    )
    ev_path = tmp_path / "evidence.json"
    ev_path.write_text(
        _evidence(
            Finding(
                finding_id="f1",
                category="profanity",
                start_ms=1500,
                end_ms=1800,
                uncertain=False,
            ),
            duration_ms=10_000,
        ).model_dump_json(),
        encoding="utf-8",
    )
    store = FamilyReviewStore(tmp_path / "reviews")
    opened = store.open_local_session(
        label="Test Clip",
        words_path=words_path,
        evidence_path=ev_path,
    )
    sid = opened["session_id"]
    detail = store.revise_session(
        sid, {"op": "set_profanity", "include_profanity": True}
    )
    assert detail["findings"][0]["flagged_text"] == "hell"

    updated = store.revise_session(
        sid,
        {
            "op": "override",
            "finding_id": "f1",
            "decision": "mute",
            "start_ms": 1500,
            "end_ms": 1800,
            "replacement_text": "heck",
        },
    )
    assert updated["findings"][0]["replacement_text"] == "heck"
    assert updated["effective_edits"][0]["replacement_text"] == "heck"

    resp = family_router.suggest_replacements(
        sid,
        family_router.SuggestReplacementsRequest(start_ms=1500, end_ms=1800),
        store,
    )
    assert resp["flagged_text"] == "hell"
    assert resp["suggestions"][0]["word"] == "heck"

    with patch.object(
        family_router, "get_config_manager"
    ) as cfg_mock:
        cfg_mock.return_value.load.return_value = SimpleNamespace(
            family_audio_mute_mode="stem",
            family_surround_mute_mode="center_only",
            family_audio_fade_ms=20,
            family_word_replace_enabled=True,
            family_word_replace_mode="inpaint",
            external_ai_enabled=True,
            external_speech_replace_url="http://127.0.0.1:11444",
            external_speech_replace_model="f5-tts-v1",
            external_audio_sep_url=None,
            family_audio_sep_python=None,
            family_audio_sep_backend="auto",
        )
        rev, words = store.load_session_revision_and_words(sid)
        opts = family_router._build_stem_options(
            cfg_mock.return_value.load.return_value, revision=rev, words=words
        )
        assert opts is not None and opts.word_replacer is not None
        assert opts.word_replacer.specs[0].replacement_text == "heck"
        assert opts.word_replacer.specs[0].ref_text == "What the was that"
        # Unused Span import check
        assert Span(start_ms=0, end_ms=1).end_ms == 1


def test_local_word_replacer_and_remote_fallback(tmp_path: Path):
    sr = 16_000
    n = sr * 6
    t = np.arange(n, dtype=np.float32) / sr
    voc = (0.3 * np.sin(2 * np.pi * 220 * t))[:, None]
    inst = (0.1 * np.sin(2 * np.pi * 880 * t))[:, None]
    orig = voc + inst
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    synth_clip = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(0.5 * sr)) / sr))[:, None]
    spec = SpanReplacementSpec(
        start_ms=2500, end_ms=3000, replacement_text="shoot", ref_text="hello world"
    )
    mutes = [(int(2.5 * sr), int(3.0 * sr))]

    # 1. Local-only (no remote URL configured)
    local_calls: list[str] = []

    def _fake_local(_py, _ref, _sr, *, ref_text, replacement_text, mode):
        local_calls.append(f"{mode}:{replacement_text}")
        return synth_clip, sr

    local_only = ConfiguredWordReplacer(
        [spec], remote_url=None, local_python=fake_py, local_fn=_fake_local
    )
    mixed = apply_ramped_vocal_mute(voc, inst, orig, mutes, sr, word_replacer=local_only)
    assert local_calls == ["inpaint:shoot"]
    assert float(np.sqrt(np.mean(np.square(mixed[int(2.6 * sr) : int(2.9 * sr)])))) > 0.18

    # 2. Remote failure falls back cleanly to local worker
    local_calls.clear()
    remote_fallback = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        local_python=fake_py,
        remote_fn=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("offline")),
        local_fn=_fake_local,
    )
    fb_mix = apply_ramped_vocal_mute(
        voc, inst, orig, mutes, sr, word_replacer=remote_fallback
    )
    assert local_calls == ["inpaint:shoot"]
    assert float(np.sqrt(np.mean(np.square(fb_mix[int(2.6 * sr) : int(2.9 * sr)])))) > 0.18


def test_tool_catalog_includes_local_speech_replace_and_wiring(tmp_path: Path):
    from mkv_episode_matcher.backend.tool_installer import (
        TOOL_CATALOG,
        ToolInstallManager,
    )

    ids = {spec.tool_id for spec in TOOL_CATALOG}
    assert "family_speech_replace_cpu" in ids
    assert "family_speech_replace_cuda" in ids
    catalog = ToolInstallManager().get_catalog({})
    assert "speech_replace_installed" in catalog["family_runtimes"]

    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    ev = _evidence(
        Finding(
            finding_id="f1",
            category="profanity",
            start_ms=1000,
            end_ms=1400,
            uncertain=False,
        ),
        duration_ms=10_000,
    )
    rev = FamilyRevision(
        evidence=ev,
        include_profanity=True,
        overrides=(
            Override(decision="mute", finding_id="f1", replacement_text="heck"),
        ),
    )
    cfg = SimpleNamespace(
        family_audio_mute_mode="stem",
        family_surround_mute_mode="center_only",
        family_audio_fade_ms=20,
        family_word_replace_enabled=True,
        family_word_replace_mode="clone",
        family_speech_replace_python=fake_py,
        external_ai_enabled=False,
        external_ai_fallback_local=True,
        external_speech_replace_url=None,
        external_speech_replace_model="f5-tts-v1",
        external_audio_sep_url=None,
        family_audio_sep_python=None,
        family_audio_sep_backend="auto",
    )
    opts = family_router._build_stem_options(cfg, revision=rev, words=[])
    assert opts is not None and opts.word_replacer is not None
    assert opts.word_replacer.remote_url is None
    assert opts.word_replacer.local_python == fake_py
    assert opts.word_replacer.mode == "clone"


def test_review_store_batch_override_and_group_findings(tmp_path: Path):
    words_path = tmp_path / "words.json"
    words_path.write_text(
        json.dumps({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "a" * 64,
            "duration_ms": 20_000,
            "audio_stream_index": 1,
            "words": [
                {"text": "Hello", "start": 1.0, "end": 1.3, "nyraTiming": {"start": 1.0, "end": 1.3}},
            ],
        }),
        encoding="utf-8",
    )
    ev_path = tmp_path / "evidence.json"
    ev_path.write_text(
        _evidence(
            Finding(
                finding_id="a1",
                category="sexual_dialogue",
                start_ms=2000,
                end_ms=3000,
                uncertain=False,
            ),
            Finding(
                finding_id="v1",
                category="sexual_scene",
                start_ms=3200,
                end_ms=5500,
                uncertain=True,
            ),
            Finding(
                finding_id="a2",
                category="sexual_dialogue",
                start_ms=6000,
                end_ms=7000,
                uncertain=False,
            ),
            duration_ms=20_000,
        ).model_dump_json(),
        encoding="utf-8",
    )
    store = FamilyReviewStore(tmp_path / "reviews")
    opened = store.open_local_session(
        label="Batch Test",
        words_path=words_path,
        evidence_path=ev_path,
    )
    sid = opened["session_id"]

    # 1. Batch ignore a1 + v1 in ONE revision and undo atomically
    after_batch = store.revise_session(
        sid,
        {"op": "batch_override", "finding_ids": ["a1", "v1"], "decision": "restore"},
    )
    decisions = {row["finding_id"]: row["decision"] for row in after_batch["findings"]}
    assert decisions == {"a1": "restore", "v1": "restore", "a2": "mute"}
    undone_batch = store.revise_session(sid, {"op": "undo"})
    decisions_u = {row["finding_id"]: row["decision"] for row in undone_batch["findings"]}
    assert decisions_u == {"a1": "mute", "v1": "skip", "a2": "mute"}

    # 2. Group a1 + v1 + a2 into 1 single skip spanning [2000, 7000] and undo atomically
    grouped = store.revise_session(
        sid,
        {"op": "group_findings", "finding_ids": ["a1", "v1", "a2"], "action": "skip"},
    )
    assert len(grouped["findings"]) == 1
    single = grouped["findings"][0]
    assert single["effective_start_ms"] == 2000
    assert single["effective_end_ms"] == 7000
    assert single["effective_action"] == "skip"
    assert single["category"] == "sexual_scene"

    undone_group = store.revise_session(sid, {"op": "undo"})
    assert len(undone_group["findings"]) == 3
