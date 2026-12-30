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
            external_audio_sep_url="http://127.0.0.1:11440",
            external_audio_sep_model="bs-roformer-v1",
            family_audio_sep_python=None,
            family_audio_sep_backend="remote",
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


def test_configured_word_replacer_records_outcomes():
    sr = 16_000
    n = sr * 6
    t = np.arange(n, dtype=np.float32) / sr
    voc = (0.3 * np.sin(2 * np.pi * 220 * t))[:, None]
    inst = (0.1 * np.sin(2 * np.pi * 880 * t))[:, None]
    orig = voc + inst
    spec = SpanReplacementSpec(
        start_ms=2500, end_ms=3000, replacement_text="self", ref_text="hello world"
    )
    mutes = [(int(2.5 * sr), int(3.0 * sr))]

    # 1. Successful replacement
    good_clip = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(0.5 * sr)) / sr))[:, None]
    ok_replacer = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(good_clip, sr),
    )
    apply_ramped_vocal_mute(voc, inst, orig, mutes, sr, word_replacer=ok_replacer)
    assert len(ok_replacer.last_outcomes) == 1
    assert ok_replacer.last_outcomes[0]["used_replacement"] is True
    assert ok_replacer.last_outcomes[0]["label"] == "self"
    assert "F5-TTS replaced" in str(ok_replacer.last_outcomes[0]["reason"])
    ok_replacer.clear_outcomes()
    assert ok_replacer.last_outcomes == []

    # 2. Out-of-range stretch fallback
    too_long = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(0.9 * sr)) / sr))[:, None]
    stretch_replacer = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(too_long, sr),
    )
    apply_ramped_vocal_mute(voc, inst, orig, mutes, sr, word_replacer=stretch_replacer)
    assert len(stretch_replacer.last_outcomes) == 1
    assert stretch_replacer.last_outcomes[0]["used_replacement"] is False
    assert "1.80×" in str(stretch_replacer.last_outcomes[0]["reason"])

    # 3. Short/silent reference speech fallback
    silent_voc = np.zeros_like(voc)
    short_replacer = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(good_clip, sr),
    )
    apply_ramped_vocal_mute(
        silent_voc, inst, inst.copy(), mutes, sr, word_replacer=short_replacer
    )
    assert len(short_replacer.last_outcomes) == 1
    assert short_replacer.last_outcomes[0]["used_replacement"] is False
    assert "1.5s" in str(short_replacer.last_outcomes[0]["reason"])


def test_preview_meta_persisted_and_served_without_rerender(tmp_path: Path):
    source_mkv = tmp_path / "movie.mkv"
    source_mkv.write_bytes(b"fake-mkv")
    words_path = tmp_path / "words.json"
    words_path.write_text(
        json.dumps({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "a" * 64,
            "duration_ms": 12_000,
            "audio_stream_index": 1,
            "words": [
                {"text": "ass", "start": 2.5, "end": 3.0, "nyraTiming": {"start": 2.5, "end": 3.0}},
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
                start_ms=2500,
                end_ms=3000,
                uncertain=False,
            ),
            duration_ms=12_000,
        ).model_dump_json(),
        encoding="utf-8",
    )
    store = FamilyReviewStore(tmp_path / "reviews")
    opened = store.open_local_session(
        label="Meta Test",
        words_path=words_path,
        evidence_path=ev_path,
        source_path=source_mkv,
    )
    sid = opened["session_id"]
    store.revise_session(sid, {"op": "set_profanity", "include_profanity": True})
    store.revise_session(
        sid,
        {
            "op": "override",
            "finding_id": "f1",
            "decision": "mute",
            "start_ms": 2500,
            "end_ms": 3000,
            "replacement_text": "self",
        },
    )

    spec = SpanReplacementSpec(
        start_ms=2500, end_ms=3000, replacement_text="self", ref_text=""
    )
    fake_replacer = SimpleNamespace(
        specs=(spec,),
        last_outcomes=[
            {
                "label": "self",
                "used_replacement": True,
                "stretch_ratio": 1.04,
                "reason": 'F5-TTS replaced "self" (1.04×)',
            }
        ],
        clear_outcomes=lambda: None,
    )
    stem_opts = SimpleNamespace(
        separator=object(),
        surround_mode="center_only",
        fade_ms=20,
        word_replacer=fake_replacer,
    )
    fake_wav = tmp_path / "fake.wav"
    fake_wav.write_bytes(b"wav")

    def _fake_encode(*, cached: Path, **_kw):
        cached.write_bytes(b"mp4")

    with (
        patch.object(store, "_build_stem_preview_audio", return_value=fake_wav),
        patch.object(store, "_encode_preview_mp4", side_effect=_fake_encode),
    ):
        clip = store.render_preview_clip(
            sid,
            start_ms=0,
            end_ms=6000,
            mode="edited",
            ffmpeg=Path("ffmpeg"),
            stem_options=stem_opts,
        )
    assert clip.with_suffix(".meta.json").is_file()

    # Subsequent get_preview_meta must read the sidecar without rendering.
    meta = store.get_preview_meta(
        sid, start_ms=0, end_ms=6000, mode="edited", stem_options=stem_opts
    )
    assert meta["audio_mode"] == "word_replace"
    assert "self" in str(meta["detail"])

    # Original mode returns instantly.
    assert (
        store.get_preview_meta(sid, start_ms=0, end_ms=6000, mode="original")["audio_mode"]
        == "original"
    )

    # Router endpoint returns the same metadata.
    with patch.object(family_router, "get_config_manager") as cfg_mock:
        cfg_mock.return_value.load.return_value = SimpleNamespace(
            family_preview_stem_mute=True,
            family_audio_mute_mode="stem",
            family_surround_mute_mode="center_only",
            family_audio_fade_ms=20,
            family_word_replace_enabled=True,
            family_word_replace_mode="inpaint",
            external_ai_enabled=True,
            external_ai_fallback_local=False,
            external_speech_replace_url="http://127.0.0.1:11444",
            external_speech_replace_model="f5-tts-v1",
            external_audio_sep_url="http://127.0.0.1:11440",
            external_audio_sep_model="bs-roformer-v1",
            family_audio_sep_python=None,
            family_audio_sep_backend="remote",
        )
        route_meta = family_router.preview_clip_meta(
            sid, store, start_ms=0, end_ms=6000, mode="edited"
        )
    assert route_meta["audio_mode"] == "word_replace"

    # Fallback outcome persists as stem_mute_fallback.
    fake_replacer.last_outcomes = [
        {
            "label": "self",
            "used_replacement": False,
            "stretch_ratio": 1.62,
            "reason": '"self" fell back to stem mute (timing 1.62× outside 0.87–1.15×; try Nyra alignment)',
        }
    ]
    fb_meta = FamilyReviewStore._build_preview_meta(
        mode="edited", has_mute=True, used_stem=True, stem_options=stem_opts
    )
    assert fb_meta["audio_mode"] == "stem_mute_fallback"
    assert "1.62×" in str(fb_meta["detail"])


def test_voice_ref_spans_validation_and_effective_edits():
    from pydantic import ValidationError

    # Rejected on skip or restore
    with pytest.raises(ValidationError):
        Override(
            decision="skip",
            finding_id="f1",
            voice_ref_spans=(Span(start_ms=0, end_ms=500),),
        )
    with pytest.raises(ValidationError):
        Override(
            decision="restore",
            finding_id="f1",
            voice_ref_spans=(Span(start_ms=0, end_ms=500),),
        )

    # Cleared automatically when replacement_text is None
    cleared = Override(
        decision="mute",
        finding_id="f1",
        replacement_text=None,
        voice_ref_spans=(Span(start_ms=0, end_ms=500),),
    )
    assert cleared.voice_ref_spans == ()

    # Rejected if span exceeds movie duration
    ev = _evidence(
        Finding(
            finding_id="f1",
            category="profanity",
            start_ms=2000,
            end_ms=2500,
            uncertain=False,
        ),
        duration_ms=10_000,
    )
    with pytest.raises(ValidationError):
        FamilyRevision(
            evidence=ev,
            include_profanity=True,
            overrides=(
                Override(
                    decision="mute",
                    finding_id="f1",
                    replacement_text="tail",
                    voice_ref_spans=(Span(start_ms=9000, end_ms=11_000),),
                ),
            ),
        )

    # Preserved on untouched edit, cleared when clipped by skip
    ev2 = _evidence(
        Finding(
            finding_id="f1",
            category="profanity",
            start_ms=2000,
            end_ms=2500,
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
        duration_ms=10_000,
    )
    rev = FamilyRevision(
        evidence=ev2,
        include_profanity=True,
        overrides=(
            Override(
                decision="mute",
                finding_id="f1",
                replacement_text="tail",
                voice_ref_spans=(Span(start_ms=500, end_ms=1500),),
            ),
            Override(
                decision="mute",
                finding_id="f2",
                replacement_text="heck",
                voice_ref_spans=(Span(start_ms=4000, end_ms=4900),),
            ),
        ),
    )
    mutes = [e for e in effective_edits(rev) if e.action == "mute"]
    assert mutes[0].voice_ref_spans == (Span(start_ms=500, end_ms=1500),)
    assert mutes[1].replacement_text is None
    assert mutes[1].voice_ref_spans == ()


def test_select_clean_reference_combines_sides_and_explicit_ranges():
    from mkv_episode_matcher.media.family_word_replace import _select_clean_reference

    sr = 16_000
    # 1.0s before + 0.3s mute + 1.0s after = 2.0s combined (neither side alone >= 1.5s)
    total = int(2.3 * sr)
    t = np.arange(total, dtype=np.float32) / sr
    voc = (0.3 * np.sin(2 * np.pi * 220 * t))[:, None]
    mute_s, mute_e = int(1.0 * sr), int(1.3 * sr)
    chosen, err = _select_clean_reference(voc, mute_s, mute_e, sr)
    assert err is None and chosen is not None
    assert chosen.shape[0] >= int(1.9 * sr)

    # Explicit ranges exclude mute span and allow >= 0.6s clean speech
    exp, exp_err = _select_clean_reference(
        voc, mute_s, mute_e, sr, explicit_ranges=[(int(0.2 * sr), int(1.2 * sr))]
    )
    assert exp_err is None and exp is not None
    # Clamped at mute_s (1.0s) - 0.2s = 0.8s
    assert abs(exp.shape[0] - int(0.8 * sr)) <= 5

    # Explicit range too short (< 0.6s) fails with clear message
    short, short_err = _select_clean_reference(
        voc, mute_s, mute_e, sr, explicit_ranges=[(int(0.2 * sr), int(0.5 * sr))]
    )
    assert short is None and short_err is not None
    assert "selected actor voice" in short_err


def test_build_specs_and_plan_windows_with_voice_ref_spans():
    from mkv_episode_matcher.media.family_audio_stem import plan_padded_mute_windows

    ref_spans = (Span(start_ms=10_000, end_ms=11_500),)
    edit = Edit(
        start_ms=20_000,
        end_ms=20_200,
        action="mute",
        replacement_text="tail",
        voice_ref_spans=ref_spans,
    )
    words = [
        {"text": "ActorA", "start_ms": 10_000, "end_ms": 10_600},
        {"text": "line", "start_ms": 10_700, "end_ms": 11_400},
        {"text": "ActorB", "start_ms": 18_000, "end_ms": 18_800},
        {"text": "ass", "start_ms": 20_000, "end_ms": 20_200},
        {"text": "kicking", "start_ms": 20_300, "end_ms": 20_800},
    ]
    specs = build_span_replacement_specs([edit], words)
    assert specs[0].ref_text == "ActorA line"
    assert specs[0].voice_ref_spans == ((10_000, 11_500),)

    windows = plan_padded_mute_windows([edit], duration_ms=60_000, sample_rate=1000, pad_ms=5000)
    assert len(windows) == 1
    # Expanded to cover 10_000 - 500 = 9500 while keeping mute strictly at 20_000..20_200
    assert windows[0].start_sample == 9500
    assert windows[0].end_sample == 25_200
    assert windows[0].mutes == ((20_000 - 9500, 20_200 - 9500),)


def test_build_stem_preview_audio_pads_and_trims_exact_clip(tmp_path: Path):
    sr = 16_000
    total_ms = 20_000
    # Zoomed clip: 10.0s .. 12.0s (2.0s), replacement word at 10.8s .. 11.0s
    start_ms, end_ms = 10_000, 12_000
    # Explicit actor voice reference far left at 5.0s..6.0s
    spec = SpanReplacementSpec(
        start_ms=10_800,
        end_ms=11_000,
        replacement_text="tail",
        ref_text="Actor speaks",
        voice_ref_spans=((5_000, 6_000),),
    )
    synth_clip = (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(0.2 * sr)) / sr))[:, None]
    replacer = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(synth_clip, sr),
    )
    stem_opts = SimpleNamespace(
        separator=SimpleNamespace(model_filename="bs-roformer-v1"),
        surround_mode="center_only",
        fade_ms=20,
        word_replacer=replacer,
    )
    seen_bounds: list[tuple[int, int]] = []

    def _fake_load(*, start_ms: int, duration_ms: int, **_kw):
        seen_bounds.append((start_ms, start_ms + duration_ms))
        n = round(duration_ms * sr / 1000)
        t = np.arange(n, dtype=np.float32) / sr
        voc = (0.3 * np.sin(2 * np.pi * 220 * t))[:, None]
        inst = (0.05 * np.sin(2 * np.pi * 880 * t))[:, None]
        return voc + inst, voc, inst, sr

    store = FamilyReviewStore(tmp_path / "reviews")
    edits = (Edit(start_ms=10_800, end_ms=11_000, action="mute", replacement_text="tail"),)
    with patch.object(store, "_load_or_separate_preview_stems", side_effect=_fake_load):
        out_wav = store._build_stem_preview_audio(
            session_id="s1",
            source=tmp_path / "movie.mkv",
            start_ms=start_ms,
            end_ms=end_ms,
            audio_index=1,
            edits=edits,
            ffmpeg=Path("ffmpeg"),
            ffprobe=None,
            stem_options=stem_opts,
            movie_duration_ms=total_ms,
        )
    assert out_wav is not None and out_wav.is_file()
    # Padded ±6s around 10_000..12_000 -> 4_000..18_000 (also covers 5_000..6_000 ±500ms)
    assert seen_bounds == [(4_000, 18_000)]
    data, got_sr = sf.read(out_wav, dtype="float32", always_2d=True)
    assert got_sr == sr
    assert data.shape[0] == round((end_ms - start_ms) * sr / 1000)
    assert any(o.get("used_replacement") is True for o in replacer.last_outcomes)


def test_render_audio_snippet_validates_and_caches(tmp_path: Path):
    src = tmp_path / "sample.mkv"
    src.write_bytes(b"mkv")
    words_path = tmp_path / "words.json"
    words_path.write_text(
        json.dumps({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "a" * 64,
            "duration_ms": 20_000,
            "audio_stream_index": 1,
            "words": [],
        }),
        encoding="utf-8",
    )
    ev_path = tmp_path / "evidence.json"
    ev_path.write_text(_evidence(duration_ms=20_000).model_dump_json(), encoding="utf-8")
    store = FamilyReviewStore(tmp_path / "reviews")
    opened = store.open_local_session(
        label="Snippet Test",
        words_path=words_path,
        evidence_path=ev_path,
        source_path=src,
    )
    sid = opened["session_id"]

    with pytest.raises(Exception, match="1ms and 15 seconds"):
        store.render_audio_snippet(sid, start_ms=0, end_ms=16_000, ffmpeg=Path("ffmpeg"))

    calls = 0

    def _fake_run(cmd, **_kw):
        nonlocal calls
        calls += 1
        Path(cmd[-1]).write_bytes(b"RIFFfakewav")
        return SimpleNamespace(returncode=0)

    with patch("mkv_episode_matcher.backend.family_review_store.subprocess.run", side_effect=_fake_run):
        first = store.render_audio_snippet(sid, start_ms=1000, end_ms=2500, ffmpeg=Path("ffmpeg"))
        second = store.render_audio_snippet(sid, start_ms=1000, end_ms=2500, ffmpeg=Path("ffmpeg"))
    assert first == second and first.is_file()
    assert calls == 1


def test_configured_word_replacer_explicit_voice_ref_and_preview_cache_key(tmp_path: Path):
    sr = 16_000
    n = sr * 8
    voc = np.zeros((n, 1), dtype=np.float32)
    # Only put loud speech inside 1.0s..2.0s (other actor / silence around 5.0s..5.3s)
    t_ref = np.arange(sr, dtype=np.float32) / sr
    voc[sr : 2 * sr, 0] = 0.3 * np.sin(2 * np.pi * 220 * t_ref)
    inst = np.zeros((n, 1), dtype=np.float32)
    spec = SpanReplacementSpec(
        start_ms=5000,
        end_ms=5300,
        replacement_text="tail",
        ref_text="Actor line",
        voice_ref_spans=((1000, 2000),),
    )
    synth_clip = (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(0.3 * sr)) / sr))[:, None]
    replacer = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(synth_clip, sr),
    )
    mixed = apply_ramped_vocal_mute(
        voc, inst, voc + inst, [(5 * sr, int(5.3 * sr))], sr, word_replacer=replacer
    )
    assert float(np.sqrt(np.mean(np.square(mixed[int(5.05 * sr) : int(5.25 * sr)])))) > 0.15
    assert replacer.last_outcomes[0]["used_replacement"] is True

    # Changing voice_ref_spans must change stem_key in _preview_cache_keys.
    store = FamilyReviewStore(tmp_path / "reviews")
    edits = (Edit(start_ms=5000, end_ms=5300, action="mute", replacement_text="tail"),)
    opts_a = SimpleNamespace(
        separator=SimpleNamespace(model_filename="bs-roformer-v1"),
        surround_mode="center_only",
        fade_ms=20,
        word_replacer=SimpleNamespace(specs=(spec,)),
    )
    spec_b = SpanReplacementSpec(
        start_ms=5000,
        end_ms=5300,
        replacement_text="tail",
        ref_text="Other line",
        voice_ref_spans=((2000, 3000),),
    )
    opts_b = SimpleNamespace(
        separator=SimpleNamespace(model_filename="bs-roformer-v1"),
        surround_mode="center_only",
        fade_ms=20,
        word_replacer=SimpleNamespace(specs=(spec_b,)),
    )
    _, key_a, _, _ = store._preview_cache_keys(
        "s1", digest="a" * 64, start_ms=4000, end_ms=6000, mode="edited", edits=edits, stem_options=opts_a
    )
    _, key_b, _, _ = store._preview_cache_keys(
        "s1", digest="a" * 64, start_ms=4000, end_ms=6000, mode="edited", edits=edits, stem_options=opts_b
    )
    assert key_a != key_b


def test_six_channel_word_replace_collapses_mono_24k_caps_10s_and_pans():
    sr = 48_000
    n = sr * 14  # 14s window (> 10s cap)
    t = np.arange(n, dtype=np.float32) / sr
    # Speech panned across FR (ch1) and FC (ch2); FL/LFE/SL/SR silent.
    voc = np.zeros((n, 6), dtype=np.float32)
    voc[:, 1] = 0.20 * np.sin(2 * np.pi * 220 * t)
    voc[:, 2] = 0.20 * np.sin(2 * np.pi * 220 * t)
    inst = np.zeros((n, 6), dtype=np.float32)
    inst[:, 0] = 0.05 * np.sin(2 * np.pi * 880 * t)
    orig = voc + inst

    captured_wav: list[tuple[int, int]] = []

    def _fake_remote(_url, wav_bytes, **_kw):
        arr, got_sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=True)
        captured_wav.append((arr.shape[1], got_sr))
        assert arr.shape[0] <= 10 * 24_000 + 2
        # Return shorter natural word (0.68x of 200ms = 136ms)
        synth = (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(0.136 * 24_000)) / 24_000))[:, None]
        return _wav_bytes(synth, 24_000)

    spec = SpanReplacementSpec(
        start_ms=7000, end_ms=7200, replacement_text="tail", ref_text="hello world"
    )
    replacer = ConfiguredWordReplacer(
        [spec], remote_url="http://127.0.0.1:11444", remote_fn=_fake_remote
    )
    mutes = [(7 * sr, int(7.2 * sr))]
    mixed = apply_ramped_vocal_mute(voc, inst, orig, mutes, sr, word_replacer=replacer)

    assert captured_wav == [(1, 24_000)]
    assert replacer.last_outcomes[0]["used_replacement"] is True
    assert "natural fit 0.68×" in str(replacer.last_outcomes[0]["reason"])
    # Check spatial panning: FR (ch1) and FC (ch2) both carry replacement energy, FL (ch0) only has inst.
    mid_s, mid_e = int(7.08 * sr), int(7.12 * sr)
    rms_ch0 = float(np.sqrt(np.mean(np.square(mixed[mid_s:mid_e, 0]))))
    rms_ch1 = float(np.sqrt(np.mean(np.square(mixed[mid_s:mid_e, 1]))))
    rms_ch2 = float(np.sqrt(np.mean(np.square(mixed[mid_s:mid_e, 2]))))
    assert rms_ch0 < 0.05
    assert rms_ch1 > 0.10 and rms_ch2 > 0.10
    assert abs(rms_ch1 - rms_ch2) < 0.03


def test_word_replace_rejects_too_short_and_surfaces_remote_error():
    from mkv_episode_matcher.core.external_ai import ExternalAIError

    sr = 16_000
    n = sr * 6
    t = np.arange(n, dtype=np.float32) / sr
    voc = (0.3 * np.sin(2 * np.pi * 220 * t))[:, None]
    inst = np.zeros_like(voc)
    spec = SpanReplacementSpec(
        start_ms=2500, end_ms=3000, replacement_text="tail", ref_text="hello world"
    )
    mutes = [(int(2.5 * sr), int(3.0 * sr))]

    # Too short (< 0.40x) falls back
    tiny = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(0.15 * sr)) / sr))[:, None]
    tiny_rep = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        remote_fn=lambda *_a, **_kw: _wav_bytes(tiny, sr),
    )
    apply_ramped_vocal_mute(voc, inst, voc.copy(), mutes, sr, word_replacer=tiny_rep)
    assert tiny_rep.last_outcomes[0]["used_replacement"] is False
    assert "0.40–1.15×" in str(tiny_rep.last_outcomes[0]["reason"])

    # ExternalAIError detail surfaces in reason
    def _http_422(*_a, **_kw):
        raise ExternalAIError("External server returned HTTP 422")

    err_rep = ConfiguredWordReplacer(
        [spec], remote_url="http://127.0.0.1:11444", remote_fn=_http_422
    )
    apply_ramped_vocal_mute(voc, inst, voc.copy(), mutes, sr, word_replacer=err_rep)
    assert err_rep.last_outcomes[0]["used_replacement"] is False
    assert "HTTP 422" in str(err_rep.last_outcomes[0]["reason"])


def test_update_surround_mute_mode_route():
    from mkv_episode_matcher.core.models import Config

    cfg = Config()
    saved: list[Config] = []

    class _FakeMgr:
        def load(self):
            return cfg

        def save(self, updated):
            saved.append(updated)

    with patch.object(family_router, "get_config_manager", return_value=_FakeMgr()):
        resp = family_router.update_surround_mute_mode(
            family_router.UpdateSurroundModeRequest(surround_mute_mode="front_lcr")
        )
    assert resp == {"surround_mute_mode": "front_lcr"}
    assert saved and saved[0].family_surround_mute_mode == "front_lcr"


def test_prepare_reference_snaps_words_strips_dangling_and_adds_silence_tail():
    from mkv_episode_matcher.media.family_word_replace import (
        REF_SILENCE_TAIL_MS,
        _prepare_reference_and_text,
    )

    sr = 16_000
    n = sr * 10
    t = np.arange(n, dtype=np.float32) / sr
    voc = (0.25 * np.sin(2 * np.pi * 220 * t))[:, None]
    words = [
        {"text": "That", "start_ms": 1000, "end_ms": 1300},
        {"text": "hurt", "start_ms": 1400, "end_ms": 1800},
        {"text": "man", "start_ms": 1900, "end_ms": 2300},
        {"text": "It's", "start_ms": 2600, "end_ms": 2850},
        {"text": "supposed", "start_ms": 2900, "end_ms": 3400},
        {"text": "to", "start_ms": 3450, "end_ms": 3600},
        {"text": "hurt", "start_ms": 3650, "end_ms": 4000},
        {"text": "It's", "start_ms": 4200, "end_ms": 4400},
        {"text": "an", "start_ms": 4420, "end_ms": 4580},
        {"text": "ass", "start_ms": 4600, "end_ms": 4860},
        {"text": "kicking", "start_ms": 4900, "end_ms": 5300},
    ]
    edits = (Edit(start_ms=4600, end_ms=4860, action="mute", replacement_text="butt"),)
    spec = build_span_replacement_specs(edits, words)[0]
    ref, ref_rms, ref_text, err = _prepare_reference_and_text(
        voc,
        int(4.6 * sr),
        int(4.86 * sr),
        sr,
        window_start_sample=0,
        spec=spec,
    )
    assert err is None and ref is not None
    assert ref_rms > 0.1
    # Dangling "It's an" stripped, "kicking" after mute excluded, terminal period added.
    assert ref_text == "That hurt man It's supposed to hurt."
    # Silence tail appended cleanly (last 100ms is zero).
    assert ref.shape[0] > round(REF_SILENCE_TAIL_MS * sr / 1000)
    assert float(np.max(np.abs(ref[-round(0.10 * sr) :]))) == 0.0


def test_synthesis_budget_and_silence_trim_and_atempo_cap(tmp_path: Path):
    from mkv_episode_matcher.media.family_word_replace import (
        _synthesis_budget_ms,
        _trim_synth_silence,
    )

    assert _synthesis_budget_ms("butt", 200) >= 520
    assert _synthesis_budget_ms("buttocks", 200) >= 900

    # 600ms clip with 260ms spoken tone surrounded by silence -> trimmed to ~290ms (~1.1x)
    sr = 16_000
    padded = np.zeros((int(0.6 * sr), 1), dtype=np.float32)
    t_tone = np.arange(int(0.26 * sr), dtype=np.float32) / sr
    padded[int(0.15 * sr) : int(0.41 * sr), 0] = 0.25 * np.sin(2 * np.pi * 440 * t_tone)
    trimmed = _trim_synth_silence(padded, sr)
    assert 0.24 * sr <= trimmed.shape[0] <= 0.32 * sr

    # With ffmpeg present, 1.30x ratio succeeds via pitch-preserving atempo; >1.40x gives helpful hint.
    n = sr * 6
    t = np.arange(n, dtype=np.float32) / sr
    voc = (0.3 * np.sin(2 * np.pi * 220 * t))[:, None]
    inst = np.zeros_like(voc)
    spec = SpanReplacementSpec(
        start_ms=2500, end_ms=2800, replacement_text="butt", ref_text="hello world"
    )
    mutes = [(int(2.5 * sr), int(2.8 * sr))]
    clip_130 = (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(0.39 * sr)) / sr))[:, None]

    with patch(
        "mkv_episode_matcher.media.family_word_replace._time_stretch_ffmpeg",
        side_effect=lambda _ff, audio, _sr, _ratio: audio[: int(0.3 * sr)],
    ):
        rep_ok = ConfiguredWordReplacer(
            [spec],
            remote_url="http://127.0.0.1:11444",
            ffmpeg=Path("ffmpeg"),
            remote_fn=lambda *_a, **_kw: _wav_bytes(clip_130, sr),
        )
        apply_ramped_vocal_mute(voc, inst, voc.copy(), mutes, sr, word_replacer=rep_ok)
    assert rep_ok.last_outcomes[0]["used_replacement"] is True

    # >1.40x even with ffmpeg rejects with helpful phrase/shorter-word guidance.
    clip_160 = (0.25 * np.sin(2 * np.pi * 440 * np.arange(int(0.48 * sr)) / sr))[:, None]
    rep_too_long = ConfiguredWordReplacer(
        [spec],
        remote_url="http://127.0.0.1:11444",
        ffmpeg=Path("ffmpeg"),
        remote_fn=lambda *_a, **_kw: _wav_bytes(clip_160, sr),
    )
    apply_ramped_vocal_mute(voc, inst, voc.copy(), mutes, sr, word_replacer=rep_too_long)
    assert rep_too_long.last_outcomes[0]["used_replacement"] is False
    assert "try a shorter word or widen selection" in str(rep_too_long.last_outcomes[0]["reason"])
