"""Tests for advisory-guided vision, cue anchoring, and coarse-to-fine scanning."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from mkv_episode_matcher.disc.orchestration_store import OrchestrationStore
from mkv_episode_matcher.disc.ripper import RipError
from mkv_episode_matcher.mcp_server import SCAN_MODES
from mkv_episode_matcher.media.family_advisory import (
    MovieAdvisory,
    anchor_cues_to_windows,
    build_minute_transcript_outline,
    keyword_fallback_windows,
    lookup_movie_advisory_gemini,
    merge_advisories,
    parse_manual_scene_hints,
    sanitize_title_for_advisory,
    subtract_intervals,
)
from mkv_episode_matcher.media.family_filter import FamilyFilterError
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    TimedWord,
    resolve_scan_mode_spec,
)
from mkv_episode_matcher.media.family_vision import (
    Candidate,
    LocalVision,
    WindowFindings,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict, text: str | None = None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)

    def json(self) -> dict:
        return self._payload


def test_sanitize_title_for_advisory_strips_suffixes_and_rejects_paths():
    assert sanitize_title_for_advisory(
        "Transformers - Dark of the Moon - widescreen 1920x800"
    ) == ("Transformers Dark of the Moon", None)
    assert sanitize_title_for_advisory("Transformers (2007) - 1080p") == (
        "Transformers",
        2007,
    )
    assert sanitize_title_for_advisory("Example Film 2011 --disc-01-title-000") == (
        "Example Film",
        2011,
    )
    assert sanitize_title_for_advisory(r"C:\Movies\Example.mkv") == ("", None)
    assert sanitize_title_for_advisory(r"\\server\share\film.mkv") == ("", None)


def test_parse_manual_scene_hints_dedups_and_drops_paths():
    raw = (
        "- Carly walking up stairs in underwear\n"
        "* carly walking up stairs in underwear\n"
        "2. Alice dorm bedroom scene; C:\\Users\\Example\\secret.mkv\n"
        "• Restroom slapstick scene"
    )
    cues = parse_manual_scene_hints(raw)
    assert cues == (
        "Carly walking up stairs in underwear",
        "Alice dorm bedroom scene",
        "Restroom slapstick scene",
    )


def test_lookup_movie_advisory_gemini_uses_header_key_and_google_search():
    calls: list[dict] = []

    def fake_post(url, headers, json, timeout, allow_redirects):  # noqa: A002
        calls.append({
            "url": url,
            "headers": headers,
            "body": json,
            "allow_redirects": allow_redirects,
        })
        return _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": (
                                        "```json\n"
                                        '{"sex_nudity_severity":"moderate","scene_cues":'
                                        '["Carly stairs underwear intro",'
                                        '"C:\\\\bad\\\\path.mkv",'
                                        '"Sam and Carly bed scene"]}\n'
                                        "```"
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    adv = lookup_movie_advisory_gemini(
        "Transformers - Dark of the Moon (2011) - 800p",
        None,
        api_key="test-key-value",
        primary_model="gemini-3.6-flash",
        fallback_models=("gemini-2.5-flash",),
        post=fake_post,
    )
    assert adv.sex_nudity_severity == "moderate"
    assert adv.source == "gemini_search"
    assert adv.scene_cues == (
        "Carly stairs underwear intro",
        "Sam and Carly bed scene",
    )
    assert len(calls) == 1
    assert "test-key-value" not in calls[0]["url"]
    assert calls[0]["headers"]["x-goog-api-key"] == "test-key-value"
    assert calls[0]["allow_redirects"] is False
    assert calls[0]["body"]["tools"] == [{"google_search": {}}]
    prompt_text = calls[0]["body"]["contents"][0]["parts"][0]["text"]
    assert "Transformers Dark of the Moon (2011)" in prompt_text
    assert "800p" not in prompt_text


def test_lookup_movie_advisory_gemini_falls_back_on_unavailable_model():
    urls: list[str] = []

    def fake_post(url, headers, json, timeout, allow_redirects):  # noqa: A002
        urls.append(url)
        if len(urls) == 1:
            return _FakeResponse(
                404,
                {"error": {"message": "models/gemini-3.6-flash is not found"}},
                "models/gemini-3.6-flash is not found",
            )
        return _FakeResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": '{"sex_nudity_severity":"mild","scene_cues":["Brief kissing"]}'
                                }
                            ]
                        }
                    }
                ]
            },
        )

    adv = lookup_movie_advisory_gemini(
        "Example Movie",
        2010,
        api_key="fake-key",
        primary_model="gemini-3.6-flash",
        fallback_models=("gemini-2.5-flash",),
        post=fake_post,
    )
    assert len(urls) == 2
    assert "gemini-3.6-flash" in urls[0]
    assert "gemini-2.5-flash" in urls[1]
    assert adv.sex_nudity_severity == "mild"
    assert adv.scene_cues == ("Brief kissing",)


def test_lookup_movie_advisory_gemini_skips_path_or_empty_key():
    called = False

    def fail_post(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Should not call HTTP transport")

    assert lookup_movie_advisory_gemini(
        r"C:\Movies\Film.mkv", None, api_key="k", primary_model="m", post=fail_post
    ) == MovieAdvisory()
    assert lookup_movie_advisory_gemini(
        "Valid Title", 2020, api_key="", primary_model="m", post=fail_post
    ) == MovieAdvisory()
    assert not called


def test_merge_advisories_combines_sources_and_dedups():
    manual = MovieAdvisory(
        sex_nudity_severity="unknown",
        scene_cues=("Alice dorm bedroom scene",),
        source="manual_hints",
    )
    remote = MovieAdvisory(
        sex_nudity_severity="moderate",
        scene_cues=("alice dorm bedroom scene", "Carly stairs scene"),
        source="gemini_search",
    )
    merged = merge_advisories(manual, remote)
    assert merged.source == "combined"
    assert merged.sex_nudity_severity == "moderate"
    assert merged.scene_cues == ("Alice dorm bedroom scene", "Carly stairs scene")


def test_outline_keyword_fallback_and_anchor_cues():
    words = [
        TimedWord("Hello", 10_000, 10_500, True),
        TimedWord("Carly", 125_000, 125_500, True),
        TimedWord("stairs", 126_000, 126_600, True),
        TimedWord("coffee", 127_000, 127_600, True),
        TimedWord("battle", 420_000, 420_500, True),
    ]
    outline = build_minute_transcript_outline(words, 600_000)
    assert [row["minute"] for row in outline] == [0, 2, 7]
    assert keyword_fallback_windows(["Carly walking up stairs"], outline) == [(2, 3)]

    def broken_matcher(_cues, _outline, _max_min):
        raise FamilyFilterError("LLM busy")

    windows = anchor_cues_to_windows(
        ["Carly walking up stairs"],
        words,
        600_000,
        matcher_fn=broken_matcher,
        pad_ms=60_000,
    )
    assert windows == [(60_000, 300_000)]

    llm_windows = anchor_cues_to_windows(
        ["Climax scene"],
        words,
        600_000,
        matcher_fn=lambda _c, _o, _m: [(6, 7), (7, 8)],
        pad_ms=30_000,
    )
    assert llm_windows == [(330_000, 570_000)]
    assert subtract_intervals(600_000, llm_windows) == [
        (0, 330_000),
        (570_000, 600_000),
    ]


def test_local_vision_locate_scene_cues_validates_and_clamps():
    vision = LocalVision(base_url="http://127.0.0.1:11434", model="qwen3-vl:8b-instruct")
    fake_payload = {
        "done_reason": "stop",
        "message": {
            "content": json.dumps({
                "windows": [
                    {"start_minute": 8, "end_minute": 5},
                    {"start_minute": 120, "end_minute": 130},
                ]
            })
        },
    }
    with patch.object(vision, "_request", return_value=fake_payload) as req:
        windows = vision.locate_scene_cues(
            ["Carly stairs"], [{"minute": 5, "text": "Carly morning"}], max_minute=10
        )
    assert windows == [(5, 8)]
    body = req.call_args.kwargs["body"]
    assert "images" not in body["messages"][1]


class _FakeVisionCtx:
    def __init__(self, *, locate_result, coarse_hit_ts=None, zoom_hit=False):
        self.locate_result = locate_result
        self.coarse_hit_ts = coarse_hit_ts
        self.zoom_hit = zoom_hit
        self.calls: list[tuple[str, int]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def check(self):
        return None

    def classify_dialogue_only(self, words):
        return WindowFindings(dialogue=(), scenes=())

    def locate_scene_cues(self, cues, outline, max_minute):
        return list(self.locate_result)

    def classify_scenes_only(self, frames):
        self.calls.append(("scenes", len(frames)))
        # Detect coarse vs zoom by the fake filename prefix encoded in path
        names = [p.name for p in frames]
        if self.coarse_hit_ts is not None and any(
            name.startswith(f"hit-{self.coarse_hit_ts}") for name in names
        ):
            return WindowFindings(
                dialogue=(), scenes=(Candidate(first=0, last=0, uncertain=False),)
            )
        if self.zoom_hit and any(name.startswith("zoom-") for name in names):
            return WindowFindings(
                dialogue=(), scenes=(Candidate(first=0, last=0, uncertain=False),)
            )
        return WindowFindings(dialogue=(), scenes=())


def test_guided_vision_and_coarse_to_fine_passes(tmp_path: Path):
    _, guided_spec = resolve_scan_mode_spec("guided_vision")
    assert guided_spec.advisory_guided is True
    assert guided_spec.coarse_to_fine is True
    assert guided_spec.split_passes is True

    _, c2f_spec = resolve_scan_mode_spec("coarse_to_fine")
    assert c2f_spec.advisory_guided is False
    assert c2f_spec.coarse_to_fine is True

    stop = threading.Event()
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake")
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    ckpt_root = tmp_path / "ckpt"

    extracted_steps: list[tuple[int, int, int]] = []

    def fake_extract(self, src, directory, *, start, chunk_end, video_index, step_ms):
        extracted_steps.append((start, chunk_end, step_ms))
        if step_ms >= 10_000 and start <= 200_000 <= chunk_end:
            f = directory / "hit-200000.jpg"
            f.write_bytes(b"img")
            return [(f, 200_000)]
        if step_ms == 1000 and start >= 160_000:
            f = directory / "zoom-200000.jpg"
            f.write_bytes(b"img")
            return [(f, start)]
        f = directory / "frame-001.jpg"
        f.write_bytes(b"img")
        return [(f, start)]

    fake_vision = _FakeVisionCtx(
        locate_result=[(0, 0)], coarse_hit_ts=200_000, zoom_hit=True
    )

    worker = LocalMovieAnalysis(
        ffmpeg=tmp_path / "ffmpeg.exe",
        timing_python=None,
        remote_asr_url="http://127.0.0.1:11438",
        stop=stop,
        scan_mode="guided_vision",
        coarse_step_seconds=12,
        guided_window_pad_seconds=30,
        scene_cues=("Carly stairs intro",),
        advisory_severity="moderate",
    )

    with (
        patch(
            "mkv_episode_matcher.media.family_local_analysis.LocalVision",
            return_value=fake_vision,
        ),
        patch.object(
            LocalMovieAnalysis,
            "_transcribe_chunk",
            return_value=[TimedWord("Carly", 10_000, 10_500, True)],
        ),
        patch.object(LocalMovieAnalysis, "_extract_chunk_frames", fake_extract),
    ):
        findings = worker.scan(
            source,
            attempt,
            duration=300_000,
            audio_index=1,
            video_index=0,
            checkpoint_root=ckpt_root,
        )

    # Guided window covers minute 0 + 30s pad = [0, 90_000] at 1000ms
    assert (0, 90_000, 1000) in extracted_steps
    # Coarse sweep runs on uncovered [90_000, 300_000] at 12_000ms
    assert any(step == 12_000 and s >= 90_000 for s, _, step in extracted_steps)
    # Zoom-in runs around coarse hit 200_000ms (±30s) at 1000ms
    assert any(step == 1000 and s >= 158_000 for s, _, step in extracted_steps)
    assert len(findings) >= 1

    # Re-running with existing checkpoints should skip extraction completely
    extracted_steps.clear()
    with (
        patch(
            "mkv_episode_matcher.media.family_local_analysis.LocalVision",
            return_value=fake_vision,
        ),
        patch.object(LocalMovieAnalysis, "_extract_chunk_frames", fake_extract),
    ):
        resumed = worker.scan(
            source,
            attempt,
            duration=300_000,
            audio_index=1,
            video_index=0,
            checkpoint_root=ckpt_root,
        )
    assert extracted_steps == []
    assert len(resumed) == len(findings)


def test_guided_vision_zero_coarse_step_skips_coarse_net_when_cues_match(
    tmp_path: Path,
):
    stop = threading.Event()
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake")
    attempt = tmp_path / "attempt"
    attempt.mkdir()

    extracted_steps: list[int] = []

    def fake_extract(self, src, directory, *, start, chunk_end, video_index, step_ms):
        extracted_steps.append(step_ms)
        f = directory / "frame-001.jpg"
        f.write_bytes(b"img")
        return [(f, start)]

    fake_vision = _FakeVisionCtx(locate_result=[(1, 1)])
    worker = LocalMovieAnalysis(
        ffmpeg=tmp_path / "ffmpeg.exe",
        timing_python=None,
        remote_asr_url="http://127.0.0.1:11438",
        stop=stop,
        scan_mode="guided_vision",
        coarse_step_seconds=0,
        guided_window_pad_seconds=30,
        scene_cues=("Bed scene",),
        advisory_severity="mild",
    )
    with (
        patch(
            "mkv_episode_matcher.media.family_local_analysis.LocalVision",
            return_value=fake_vision,
        ),
        patch.object(
            LocalMovieAnalysis,
            "_transcribe_chunk",
            return_value=[TimedWord("hello", 65_000, 65_500, True)],
        ),
        patch.object(LocalMovieAnalysis, "_extract_chunk_frames", fake_extract),
    ):
        worker.scan(
            source, attempt, duration=300_000, audio_index=1, video_index=0
        )
    assert extracted_steps == [1000]


def test_orchestration_store_scan_modes_and_scene_hints(tmp_path: Path):
    from fastapi import HTTPException

    from mkv_episode_matcher.backend.routers import family as family_router
    from tests.test_orchestration_store import _preview

    assert "guided_vision" in SCAN_MODES
    assert "coarse_to_fine" in SCAN_MODES

    store = OrchestrationStore(tmp_path / "orchestration.db")
    preview, _report, _output_root = _preview(tmp_path)
    job = store.create_job(preview, idempotency_key="advisory-test-job-0001")
    fp = "0123456789abcdef"
    media_id = f"Movie--disc-01-{fp}-title-000"
    store.register_family_scan_inputs(job.job_id, ((fp, media_id),))

    assert store.set_family_scan_mode_for_video(job.job_id, media_id, "guided_vision")
    assert store.resolve_family_scan_mode(job.job_id, media_id) == (
        "guided_vision",
        "video",
    )
    assert store.set_family_scan_mode_for_disc(
        job.job_id, fp, "coarse_to_fine", clear_video_overrides=True
    )
    assert store.resolve_family_scan_mode(job.job_id, media_id) == (
        "coarse_to_fine",
        "disc",
    )

    assert store.set_family_scene_hints(job.job_id, media_id, "Carly stairs scene")
    assert store.get_family_scene_hints(job.job_id, media_id) == "Carly stairs scene"
    rows = store.list_family_scan_queue(default=True, default_mode="guided_vision")
    assert rows[0]["scene_hints"] == "Carly stairs scene"

    with pytest.raises(RipError):
        store.set_family_scene_hints(job.job_id, media_id, r"C:\Movies\secret.mkv")
    with pytest.raises(RipError):
        store.set_family_scene_hints(job.job_id, media_id, "x" * 256001)

    with patch.object(family_router, "get_orchestration_store", return_value=store):
        resp = family_router.update_family_queue_scene_hints(
            job.job_id,
            media_id,
            family_router.UpdateQueueSceneHintsRequest(
                scene_hints="Alice dorm bedroom scene"
            ),
        )
        assert resp == {
            "updated": True,
            "scene_hints": "Alice dorm bedroom scene",
        }
        with pytest.raises(HTTPException) as bad:
            family_router.update_family_queue_scene_hints(
                job.job_id,
                media_id,
                family_router.UpdateQueueSceneHintsRequest(
                    scene_hints=r"C:\bad\path.mkv"
                ),
            )
        assert bad.value.status_code == 400
        with pytest.raises(HTTPException) as missing:
            family_router.update_family_queue_scene_hints(
                job.job_id,
                "nonexistent",
                family_router.UpdateQueueSceneHintsRequest(scene_hints="ok"),
            )
        assert missing.value.status_code == 404

    assert store.set_family_scene_hints(job.job_id, media_id, "   ")
    assert store.get_family_scene_hints(job.job_id, media_id) is None
