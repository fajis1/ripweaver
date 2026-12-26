import json
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from mkv_episode_matcher.media import family_local_analysis
from mkv_episode_matcher.media.family_filter import FamilyFilterError
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    _read_words,
)
from mkv_episode_matcher.media.family_timing_worker import _refine
from mkv_episode_matcher.media.family_vision import (
    VISION_MODEL,
    Candidate,
    LocalVision,
    WindowFindings,
)


def test_nyra_refinement_rejects_displaced_words():
    words = [
        {"text": "alpha", "start": 0.2, "end": 0.5, "aligned": False},
        {"text": "beta", "start": 0.8, "end": 1.0, "aligned": False},
    ]
    _refine(
        words,
        [
            SimpleNamespace(word="alpha", start=0.25, end=0.45),
            SimpleNamespace(word="beta", start=2.0, end=2.3),
        ],
        3.0,
    )
    assert words[0]["aligned"] and words[0]["end"] == 0.45
    assert not words[1]["aligned"] and words[1]["end"] == 1.0


def test_refinement_validates_against_kept_neighbor_times():
    words = [
        {"text": "alpha", "start": 0.5, "end": 0.8, "aligned": False},
        {"text": "beta", "start": 1.0, "end": 1.1, "aligned": False},
        {"text": "gamma", "start": 1.2, "end": 1.3, "aligned": False},
    ]
    _refine(
        words,
        [
            SimpleNamespace(word="beta", start=0.7, end=0.75),
            SimpleNamespace(word="gamma", start=0.8, end=0.9),
        ],
        3.0,
    )
    assert [word["start"] for word in words] == [0.5, 1.0, 1.2]
    assert all(not word["aligned"] for word in words)


def test_invalid_timing_does_not_claim_coverage(tmp_path):
    report = tmp_path / "words.json"
    report.write_text(
        '[{"text":"fixture","start":1.0,"end":12.0,"aligned":true}]',
        encoding="utf-8",
    )
    with pytest.raises(FamilyFilterError, match="outside"):
        _read_words(report, 12000, 15000)


def test_ollama_cloud_model_is_not_used(monkeypatch):
    with LocalVision() as vision:
        monkeypatch.setattr(
            vision,
            "_request",
            lambda *a, **kw: {
                "models": [
                    {
                        "name": VISION_MODEL,
                        "size": 1024,
                        "remote_host": "example.invalid",
                    }
                ]
            },
        )
        with pytest.raises(FamilyFilterError, match="local Qwen"):
            vision.check()


class _FakeTiming:
    def __init__(self, *_args, **_kwargs):
        self.stdin = self

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        pass

    def poll(self):
        return None

    def kill(self):
        pass

    def wait(self, timeout):
        return 0

    def close(self):
        pass

    def write(self, data):
        request = json.loads(data)
        Path(request["out"]).write_text(
            json.dumps([
                {"text": "fixture", "start": 0.5, "end": 0.7, "aligned": True}
            ]),
            encoding="utf-8",
        )

    def flush(self):
        pass


def test_local_scan_samples_silent_final_window_and_keeps_tight_dialogue(
    tmp_path, monkeypatch
):
    executable = shutil.which("ffmpeg")
    if not executable:
        pytest.skip("Synthetic window extraction needs FFmpeg")
    source = tmp_path / "fixture.mkv"
    subprocess.run(
        [
            executable,
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x72:rate=25:duration=13.4",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono:d=13.4",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    reads = []

    class FakeVision(LocalVision):
        def check(self):
            pass

        def classify(self, frames, words):
            reads.append((len(frames), words))
            hit = Candidate(first=0, last=0, uncertain=False)
            return WindowFindings(
                dialogue=(hit,) if words else (),
                scenes=(hit,) if len(frames) < 6 else (),
            )

    # Keep subprocess.run's real FFmpeg runner while replacing only the timing child.
    monkeypatch.setattr(
        family_local_analysis,
        "subprocess",
        SimpleNamespace(
            run=subprocess.run,
            Popen=_FakeTiming,
            PIPE=subprocess.PIPE,
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )
    monkeypatch.setattr(
        family_local_analysis, "timing_command", lambda *_args: ["fixture"]
    )
    monkeypatch.setattr(family_local_analysis, "LocalVision", FakeVision)
    attempt = tmp_path / "analysis"
    attempt.mkdir()
    analysis = LocalMovieAnalysis(
        ffmpeg=Path(executable),
        timing_python=Path("fixture"),
        snapshot=None,
        environment={},
        stop=threading.Event(),
    )
    findings = analysis.scan(
        source, attempt, duration=13_400, audio_index=1, video_index=0
    )
    assert reads == [(6, ["fixture"]), (6, []), (2, [])]
    assert [(row.start_ms, row.end_ms, row.category) for row in findings] == [
        (470, 730, "sexual_dialogue"),
        (11_000, 13_400, "sexual_scene"),
    ]
    assert not list(attempt.iterdir())

    checkpoint = tmp_path / "chunks"
    checkpoint.mkdir()
    first_pass = analysis.transcribe(
        source, attempt, duration=13_400, audio_index=1, checkpoint_root=checkpoint
    )

    def unexpected_extraction(*_args, **_kwargs):
        pytest.fail("A verified timing chunk should be reused")

    monkeypatch.setattr(family_local_analysis, "_extract", unexpected_extraction)
    assert first_pass
    assert (
        analysis.transcribe(
            source, attempt, duration=13_400, audio_index=1, checkpoint_root=checkpoint
        )
        == first_pass
    )
    assert not list(attempt.iterdir())
