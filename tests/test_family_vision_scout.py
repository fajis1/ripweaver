"""Tests for DoesTheDogDie, AngelFin timestamp parsing, and Vision Scout funnel."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mkv_episode_matcher.backend.family_scan import _resolve_guided_advisory
from mkv_episode_matcher.core.config_manager import SECRET_CONFIG_FIELDS
from mkv_episode_matcher.core.credentials import CREDENTIAL_SPECS
from mkv_episode_matcher.core.external_ai import ExternalAIError
from mkv_episode_matcher.media.family_advisory import (
    MovieAdvisory,
    extract_angelfin_work_ids,
    lookup_movie_advisory_dtdd,
    merge_advisories,
    parse_angelfin_and_timestamp_hints,
)
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    TimedWord,
)
from mkv_episode_matcher.media.family_vision import WindowFindings
from mkv_episode_matcher.media.family_vision_scout import (
    FallbackVisionScout,
    RemoteVisionScout,
    ScoutFrameHit,
    VisionScoutUnavailableError,
)


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


def test_dtdd_credential_is_secret_and_never_serialized():
    assert "doesthedogdie" in CREDENTIAL_SPECS
    assert CREDENTIAL_SPECS["doesthedogdie"].environment_variable == (
        "DOESTHEDOGDIE_API_KEY"
    )
    assert "doesthedogdie_api_key" in SECRET_CONFIG_FIELDS


def test_lookup_movie_advisory_dtdd_uses_header_and_classifies_severity():
    calls: list[dict] = []

    def fake_get(url, params=None, headers=None, timeout=None, allow_redirects=None):
        calls.append({
            "url": url,
            "params": params,
            "headers": headers,
            "allow_redirects": allow_redirects,
        })
        if url.endswith("/api/v3/items"):
            return _FakeResp(
                200,
                [
                    {
                        "id": 11,
                        "name": "Target Film",
                        "releaseYear": 1999,
                        "itemTypeName": "TV",
                    },
                    {
                        "id": 42,
                        "name": "Target Film",
                        "releaseYear": 2009,
                        "itemTypeName": "Movie",
                    },
                ],
            )
        if url.endswith("/api/v3/items/42/ratings"):
            return _FakeResp(
                200,
                [
                    {
                        "id": 1001,
                        "yes": 1,
                        "no": 0,
                        "position1": 0,
                        "position2": 12,
                        "position3": 10,
                        "safePosition1": 0,
                        "safePosition2": 13,
                        "safePosition3": 0,
                        "cueDescription": "Stairs scene begins",
                        "triggerDescription": "Revealing lingerie shot",
                    },
                    {
                        "id": 1002,
                        "yes": 0,
                        "no": 1,
                        "position1": 0,
                        "position2": 50,
                        "position3": 0,
                        "triggerDescription": "Should be ignored",
                    },
                ],
            )
        return _FakeResp(
            200,
            {
                "id": 42,
                "topicItemStats": [
                    {
                        "topicId": 77,
                        "yesSum": 8,
                        "noSum": 1,
                        "numComments": 3,
                        "topicName": "there are sexual scenes",
                    },
                    {
                        "topicId": 88,
                        "yesSum": 0,
                        "noSum": 10,
                        "numComments": 0,
                        "topicName": "explicit nudity",
                    },
                    {
                        "topicId": 99,
                        "yesSum": 20,
                        "noSum": 0,
                        "numComments": 5,
                        "topicName": "a car is destroyed",
                    },
                ],
            },
        )

    adv = lookup_movie_advisory_dtdd(
        "Target Film (2009) - 1080p",
        None,
        api_key="dtdd-secret",
        duration_ms=7_200_000,
        pad_ms=30_000,
        get=fake_get,
    )
    assert adv.source == "doesthedogdie"
    assert adv.sex_nudity_severity == "moderate"
    assert "Stairs scene begins" in adv.scene_cues
    assert "Revealing lingerie shot" in adv.scene_cues
    assert "there are sexual scenes" in adv.scene_cues
    assert "Should be ignored" not in adv.scene_cues
    # 12:10 = 730s (-30s = 700s), 13:00 = 780s (+30s = 810s)
    assert adv.direct_windows == ((700_000, 810_000),)
    assert len(calls) == 3
    assert "dtdd-secret" not in calls[0]["url"]
    assert calls[0]["params"] == {"q": "Target Film 2009"}
    assert calls[0]["headers"]["X-API-KEY"] == "dtdd-secret"
    assert calls[0]["allow_redirects"] is False
    assert calls[1]["url"].endswith("/api/v3/items/42")
    assert calls[2]["url"].endswith("/api/v3/items/42/ratings")
    assert calls[2]["params"] == {"topicId": 77}


def test_lookup_movie_advisory_dtdd_reports_none_severe_and_429_degrades():
    def none_get(url, **_kw):
        if url.endswith("/api/v3/items"):
            return _FakeResp(
                200, [{"id": 1, "releaseYear": 2020, "itemTypeName": "Movie"}]
            )
        return _FakeResp(
            200,
            {
                "topicItemStats": [
                    {"yesSum": 0, "noSum": 6, "topicName": "nudity"},
                    {"yesSum": 0, "noSum": 5, "topicName": "sex scenes"},
                ]
            },
        )

    assert (
        lookup_movie_advisory_dtdd(
            "Safe", 2020, api_key="k", get=none_get
        ).sex_nudity_severity
        == "none"
    )

    def severe_rate_limited_get(url, **_kw):
        if url.endswith("/api/v3/items"):
            return _FakeResp(
                200, [{"id": 2, "releaseYear": 2020, "itemTypeName": "Movie"}]
            )
        if url.endswith("/ratings"):
            return _FakeResp(429, {"error": "rate_limit_exceeded"})
        return _FakeResp(
            200,
            {
                "topicItemStats": [
                    {
                        "topicId": 55,
                        "yesSum": 10,
                        "noSum": 1,
                        "numComments": 4,
                        "topicName": "explicit sexual content",
                    }
                ]
            },
        )

    adv = lookup_movie_advisory_dtdd(
        "Adult", 2020, api_key="k", get=severe_rate_limited_get
    )
    assert adv.sex_nudity_severity == "severe"
    assert adv.scene_cues == ("explicit sexual content",)
    assert adv.direct_windows == ()


def test_parse_angelfin_json_and_timestamp_ranges():
    payload = json.dumps({
        "media_id": "tmdb:123",
        "segments": [
            {
                "start": 100.0,
                "end": 110.0,
                "category": "language",
                "action": "mute",
                "description": "swearing",
            },
            {
                "start": 200.0,
                "end": 220.0,
                "category": "nudity",
                "action": "skip",
                "description": "Stairs lingerie scene",
            },
            {
                "start": 240.0,
                "end": 250.0,
                "category": "visual",
                "action": "skip",
            },
        ],
    })
    windows, cues = parse_angelfin_and_timestamp_hints(
        payload, duration_ms=400_000, pad_ms=30_000
    )
    # 200-30=170s..220+30=250s merges with 240-30=210s..250+30=280s
    assert windows == [(170_000, 280_000)]
    assert cues == ("Stairs lingerie scene",)

    text_hints = (
        "01:10-01:25 Alice dorm scene\n"
        "01:02:00 - 01:02:30 Bedroom scene\n"
        "Carly tight outfit\n"
    )
    t_windows, t_cues = parse_angelfin_and_timestamp_hints(
        text_hints, duration_ms=4_000_000, pad_ms=10_000
    )
    assert t_windows == [(60_000, 95_000), (3_710_000, 3_760_000)]
    assert t_cues == ("Alice dorm scene", "Bedroom scene", "Carly tight outfit")


def test_parse_angelfin_v1_schema_and_extract_work_ids():
    payload = json.dumps({
        "schemaVersion": 1,
        "work": {
            "title": "Example Movie",
            "year": 2009,
            "imdbId": "tt1234567",
            "tmdbId": 9876,
            "mediaType": "movie",
        },
        "edition": {"name": "Streaming cut", "runtimeMs": 7_200_000},
        "entries": [
            {
                "startMs": 100_000,
                "endMs": 120_000,
                "category": "sexNudity",
                "subcategory": "partial-nudity",
                "recommendedAction": "skip",
                "label": "Revealing outfit scene",
            },
            {
                "startMs": 200_000,
                "endMs": 210_000,
                "category": "sexNudity",
                "subcategory": "explicit-words",
                "recommendedAction": "mute",
                "label": "Crude joke dialogue",
            },
            {
                "startMs": 300_000,
                "endMs": 315_000,
                "category": "sexNudity",
                "subcategory": "explicit-words",
                "recommendedAction": "skip",
                "label": "Dialogue-only skip entry",
            },
            {
                "startMs": 400_000,
                "endMs": 430_000,
                "category": "violence",
                "subcategory": "moderate",
                "recommendedAction": "skip",
                "label": "Explosion fight",
            },
            {
                "startMs": 500_000,
                "endMs": 505_000,
                "category": "language",
                "subcategory": "general-profanity",
                "recommendedAction": "mute",
                "label": "Strong profanity",
            },
            {
                "startMs": 600_000,
                "endMs": 620_000,
                "category": "substances",
                "subcategory": "illegal-drugs",
                "recommendedAction": "skip",
                "label": "Drug reference",
            },
            {
                "startMs": 700_000,
                "endMs": 715_000,
                "category": "sexNudity",
                "subcategory": "implied-sex",
                "recommendedAction": "skip",
                "label": "Bedroom scene",
            },
        ],
    })
    assert extract_angelfin_work_ids(payload) == ("tt1234567", 9876)
    assert extract_angelfin_work_ids(
        json.dumps({"work": {"imdbId": "invalid", "tmdbId": True}})
    ) == (None, None)
    assert extract_angelfin_work_ids("01:00-01:10 Manual cue") == (None, None)

    windows, cues = parse_angelfin_and_timestamp_hints(
        payload, duration_ms=1_000_000, pad_ms=30_000
    )
    assert windows == [(70_000, 150_000), (670_000, 745_000)]
    assert cues == ("Revealing outfit scene", "Bedroom scene")


def test_merge_advisories_prioritizes_highest_severity():
    merged = merge_advisories(
        MovieAdvisory(sex_nudity_severity="none", scene_cues=(), source="doesthedogdie"),
        MovieAdvisory(
            sex_nudity_severity="moderate",
            scene_cues=("Carly stairs",),
            source="gemini_search",
        ),
    )
    assert merged.source == "combined"
    assert merged.sex_nudity_severity == "moderate"
    assert merged.scene_cues == ("Carly stairs",)


def test_remote_vision_scout_and_fallback(tmp_path: Path):
    f1 = tmp_path / "f1.jpg"
    f2 = tmp_path / "f2.jpg"
    f1.write_bytes(b"\xff\xd8f1")
    f2.write_bytes(b"\xff\xd8f2")

    remote = RemoteVisionScout(
        "http://127.0.0.1:11442", nudenet_threshold=0.45, siglip_threshold=0.22
    )
    with patch(
        "mkv_episode_matcher.media.family_vision_scout.scout_remote_frames_batch",
        return_value=[
            {"flagged": False, "nudenet_score": 0.1, "siglip_score": 0.05, "label": None},
            {
                "flagged": True,
                "nudenet_score": 0.05,
                "siglip_score": 0.41,
                "label": "suggestive_scene",
            },
        ],
    ):
        hits = remote.score_frames([(f1, 0), (f2, 2000)])
    assert hits == [
        ScoutFrameHit(
            frame_index=1, timestamp_ms=2000, score=0.41, reason="suggestive_scene"
        )
    ]

    fallback = FallbackVisionScout(remote, local=None)
    with (
        patch(
            "mkv_episode_matcher.media.family_vision_scout.scout_remote_frames_batch",
            side_effect=ExternalAIError("down"),
        ),
        patch("mkv_episode_matcher.media.family_vision_scout.time.sleep"),
        pytest.raises(VisionScoutUnavailableError),
    ):
        fallback.score_frames([(f1, 0)])


class _StubScout:
    def __init__(self, hits: list[ScoutFrameHit] | None = None, fail: bool = False):
        self.hits = hits or []
        self.fail = fail
        self.calls = 0

    def score_frames(self, frames):
        self.calls += 1
        if self.fail:
            raise VisionScoutUnavailableError("scout offline")
        return list(self.hits)


class _StubVision:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def check(self):
        return None

    def classify_dialogue_only(self, words):
        return WindowFindings(dialogue=(), scenes=())

    def locate_scene_cues(self, cues, outline, max_minute):
        return []

    def classify_scenes_only(self, frames):
        return WindowFindings(dialogue=(), scenes=())


def test_local_analysis_uses_vision_scout_and_direct_windows(tmp_path: Path):
    source = tmp_path / "m.mkv"
    source.write_bytes(b"fake")
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    extracted: list[tuple[int, int, int]] = []

    def fake_extract(self, src, directory, *, start, chunk_end, video_index, step_ms):
        extracted.append((start, chunk_end, step_ms))
        f = directory / "f.jpg"
        f.write_bytes(b"img")
        return [(f, start)]

    scout = _StubScout(
        hits=[ScoutFrameHit(frame_index=0, timestamp_ms=200_000, score=0.7, reason="siglip")]
    )
    worker = LocalMovieAnalysis(
        ffmpeg=tmp_path / "ffmpeg.exe",
        timing_python=None,
        remote_asr_url="http://127.0.0.1:11438",
        stop=threading.Event(),
        scan_mode="guided_vision",
        direct_hint_windows=((30_000, 60_000),),
        vision_scout=scout,
        scout_step_seconds=2,
    )
    with (
        patch(
            "mkv_episode_matcher.media.family_local_analysis.LocalVision",
            return_value=_StubVision(),
        ),
        patch.object(
            LocalMovieAnalysis,
            "_transcribe_chunk",
            return_value=[TimedWord("hi", 5000, 5500, True)],
        ),
        patch.object(LocalMovieAnalysis, "_extract_chunk_frames", fake_extract),
    ):
        worker.scan(
            source,
            attempt,
            duration=300_000,
            audio_index=1,
            video_index=0,
            checkpoint_root=tmp_path / "ckpt",
        )

    assert scout.calls >= 1
    assert any(step == 2000 for _, _, step in extracted)
    # Judge VLM 1fps runs on AngelFin window (30s..60s) and Scout hit window (180s..220s)
    vlm_1fps = [(s, e) for s, e, step in extracted if step == 1000]
    assert (30_000, 60_000) in vlm_1fps
    assert (180_000, 220_000) in vlm_1fps


def test_local_analysis_falls_back_to_coarse_when_scout_fails(tmp_path: Path):
    source = tmp_path / "m.mkv"
    source.write_bytes(b"fake")
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    steps: list[int] = []

    def fake_extract(self, src, directory, *, start, chunk_end, video_index, step_ms):
        steps.append(step_ms)
        f = directory / "f.jpg"
        f.write_bytes(b"img")
        return [(f, start)]

    worker = LocalMovieAnalysis(
        ffmpeg=tmp_path / "ffmpeg.exe",
        timing_python=None,
        remote_asr_url="http://127.0.0.1:11438",
        stop=threading.Event(),
        scan_mode="coarse_to_fine",
        coarse_step_seconds=12,
        vision_scout=_StubScout(fail=True),
    )
    with (
        patch(
            "mkv_episode_matcher.media.family_local_analysis.LocalVision",
            return_value=_StubVision(),
        ),
        patch.object(
            LocalMovieAnalysis,
            "_transcribe_chunk",
            return_value=[TimedWord("hi", 5000, 5500, True)],
        ),
        patch.object(LocalMovieAnalysis, "_extract_chunk_frames", fake_extract),
    ):
        worker.scan(source, attempt, duration=120_000, audio_index=1, video_index=0)

    assert 12_000 in steps


def test_resolve_guided_advisory_reads_gemini_primary_and_merges_dtdd():
    cfg = SimpleNamespace(
        family_dtdd_enabled=True,
        family_advisory_search_enabled=True,
        gemini_model="gemini-3.6-flash",
        gemini_fallback_models=("gemini-2.5-flash",),
    )
    env = SimpleNamespace(
        doesthedogdie_api_key="dtdd-key",
        gemini_primary_api_key="gem-key",
        gemini_paid_api_key=None,
    )
    with (
        patch(
            "mkv_episode_matcher.backend.family_scan.load_environment_settings",
            return_value=env,
        ),
        patch(
            "mkv_episode_matcher.backend.family_scan.lookup_movie_advisory_dtdd",
            return_value=MovieAdvisory(
                sex_nudity_severity="mild",
                scene_cues=("Are there sexual scenes",),
                source="doesthedogdie",
            ),
        ) as dtdd_mock,
        patch(
            "mkv_episode_matcher.backend.family_scan.lookup_movie_advisory_gemini",
            return_value=MovieAdvisory(
                sex_nudity_severity="moderate",
                scene_cues=("Carly stairs scene",),
                source="gemini_search",
            ),
        ) as gem_mock,
    ):
        cues, severity, direct = _resolve_guided_advisory(
            cfg,
            effective_mode="guided_vision",
            scene_hints="01:10-01:20 Dorm scene",
            display_title="Transformers (2009) - 1080p",
            duration_ms=300_000,
            progress_callback=None,
        )
    assert dtdd_mock.called
    assert gem_mock.called
    assert gem_mock.call_args.kwargs["api_key"] == "gem-key"
    assert severity == "moderate"
    assert direct == ((40_000, 110_000),)
    assert "Dorm scene" in cues
    assert "Are there sexual scenes" in cues
    assert "Carly stairs scene" in cues


def test_resolve_guided_advisory_passes_angelfin_work_ids_to_dtdd():
    cfg = SimpleNamespace(
        family_dtdd_enabled=True,
        family_advisory_search_enabled=False,
        gemini_model="gemini-3.6-flash",
        gemini_fallback_models=(),
    )
    env = SimpleNamespace(
        doesthedogdie_api_key="dtdd-key",
        gemini_primary_api_key=None,
        gemini_paid_api_key=None,
    )
    angelfin_json = json.dumps({
        "schemaVersion": 1,
        "work": {"title": "Example", "year": 2009, "imdbId": "tt1234567", "tmdbId": 4321},
        "entries": [
            {
                "startMs": 100_000,
                "endMs": 110_000,
                "category": "sexNudity",
                "subcategory": "partial-nudity",
                "recommendedAction": "skip",
                "label": "Beach scene",
            }
        ],
    })
    with (
        patch(
            "mkv_episode_matcher.backend.family_scan.load_environment_settings",
            return_value=env,
        ),
        patch(
            "mkv_episode_matcher.backend.family_scan.lookup_movie_advisory_dtdd",
            return_value=MovieAdvisory(source="doesthedogdie"),
        ) as dtdd_mock,
    ):
        cues, _severity, direct = _resolve_guided_advisory(
            cfg,
            effective_mode="guided_vision",
            scene_hints=angelfin_json,
            display_title="Example (2009)",
            duration_ms=500_000,
            progress_callback=None,
        )
    assert dtdd_mock.called
    assert dtdd_mock.call_args.kwargs["imdb_id"] == "tt1234567"
    assert dtdd_mock.call_args.kwargs["tmdb_id"] == 4321
    assert cues == ("Beach scene",)
    assert direct == ((70_000, 140_000),)


def test_tool_catalog_includes_local_vision_scout_and_isolated_worker(tmp_path: Path):
    from mkv_episode_matcher.backend.tool_installer import (
        TOOL_CATALOG,
        ToolInstallManager,
    )
    from mkv_episode_matcher.media.family_vision_scout import LocalOnnxVisionScout

    ids = {spec.tool_id for spec in TOOL_CATALOG}
    assert "family_vision_scout_cpu" in ids
    catalog = ToolInstallManager().get_catalog({})
    assert "vision_scout_installed" in catalog["family_runtimes"]

    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"\xff\xd8jpg")
    scout = LocalOnnxVisionScout(nudenet_threshold=0.45, python_path=fake_py)
    assert LocalOnnxVisionScout.is_available(fake_py) is True

    fake_proc = SimpleNamespace(
        returncode=0,
        stdout=json.dumps([{"index": 0, "score": 0.72, "label": "buttocks_exposed"}]),
    )
    with patch(
        "mkv_episode_matcher.media.family_vision_scout.subprocess.run",
        return_value=fake_proc,
    ) as run_mock:
        hits = scout.score_frames([(frame, 12_000)])
    assert hits == [
        ScoutFrameHit(
            frame_index=0, timestamp_ms=12_000, score=0.72, reason="buttocks_exposed"
        )
    ]
    cmd = run_mock.call_args.args[0]
    assert "--score-manifest" in cmd
    assert str(fake_py) == cmd[0]
