import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mkv_episode_matcher.media import family_local_analysis
from mkv_episode_matcher.media.family_filter import FamilyFilterError
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    TimedWord,
    _read_words,
    apply_aligned_clip,
    merge_alignment_clips,
)
from mkv_episode_matcher.media.family_timing_worker import (
    _align_words,
    _refine,
    _transcribe,
)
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
    progress_events: list[tuple[str, float]] = []
    collected_words: list[TimedWord] = []
    findings = analysis.scan(
        source,
        attempt,
        duration=13_400,
        audio_index=1,
        video_index=0,
        progress_callback=lambda stage, pct: progress_events.append((stage, pct)),
        words_out=collected_words,
    )
    assert len(progress_events) == 2
    assert progress_events[0][1] < progress_events[1][1]
    assert len(collected_words) == 1
    assert collected_words[0].text == "fixture"
    assert collected_words[0].aligned is True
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


def _chunk_analysis(tmp_path, monkeypatch):
    monkeypatch.setattr(
        family_local_analysis, "timing_command", lambda *_args: ["fixture"]
    )
    monkeypatch.setattr(family_local_analysis, "_extract", lambda *a, **k: None)
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    analysis = LocalMovieAnalysis(
        ffmpeg=Path("fixture"),
        timing_python=Path("fixture"),
        snapshot=None,
        environment={},
        stop=threading.Event(),
    )
    return analysis, attempt


class _FailingTiming:
    def __init__(self, written: dict[str, str], returncode: int | None):
        self.stdin = self
        self.returncode = returncode
        self._written = written

    def poll(self):
        return self.returncode

    def write(self, data):
        request = json.loads(data)
        out = Path(request["out"])
        for suffix, content in self._written.items():
            out.with_suffix(suffix).write_text(content, encoding="utf-8")

    def flush(self):
        pass


def test_worker_failure_reports_only_safe_diagnostics(tmp_path, monkeypatch):
    analysis, attempt = _chunk_analysis(tmp_path, monkeypatch)
    timing = _FailingTiming(
        {
            ".error.json": json.dumps({
                "stage": "align",
                "error": "RuntimeError",
                "word_count": 17,
            })
        },
        returncode=None,
    )
    # The process exits only after receiving the chunk.
    original_write = timing.write

    def write_then_exit(data):
        original_write(data)
        timing.returncode = 1

    timing.write = write_then_exit
    with pytest.raises(FamilyFilterError) as caught:
        analysis._transcribe_chunk(
            timing,
            Path("source.mkv"),
            attempt,
            start=0,
            duration=300_000,
            audio_index=1,
            deadline=time.monotonic() + 60,
        )
    message = str(caught.value)
    for expected in (
        "chunk 0ms",
        "stage=align",
        "error=RuntimeError",
        "words=17",
        "exit=1",
    ):
        assert expected in message


def test_worker_diagnostics_reject_unsanitized_values(tmp_path):
    timed = tmp_path / "words.json"
    timed.with_suffix(".error.json").write_text(
        json.dumps({
            "stage": "C:/private/movie.mkv",
            "error": "bad value with spaces",
            "word_count": True,
        }),
        encoding="utf-8",
    )
    assert family_local_analysis._read_worker_diagnostic(timed) == {}
    assert (
        family_local_analysis._format_worker_detail(start=5, timed=timed, returncode=3)
        == " (chunk 5ms, exit=3)"
    )


def test_worker_timeout_reports_last_stage(tmp_path, monkeypatch):
    analysis, attempt = _chunk_analysis(tmp_path, monkeypatch)
    timing = _FailingTiming({".stage": "transcribe"}, returncode=None)
    with pytest.raises(FamilyFilterError) as caught:
        analysis._transcribe_chunk(
            timing,
            Path("source.mkv"),
            attempt,
            start=0,
            duration=300_000,
            audio_index=1,
            deadline=time.monotonic() + 0.05,
        )
    assert "chunk 0ms" in str(caught.value)
    assert "stage=transcribe" in str(caught.value)


def test_invalid_word_timing_report_omits_dialogue(tmp_path):
    report = tmp_path / "words.json"
    secret = "x" * 200
    report.write_text(
        json.dumps([{"text": secret, "start": 0.1, "end": 0.2, "aligned": True}]),
        encoding="utf-8",
    )
    with pytest.raises(FamilyFilterError) as caught:
        _read_words(report, 0, 5000)
    assert "string_too_long" in str(caught.value)
    assert "0..5000ms" in str(caught.value)
    assert secret not in str(caught.value)


def test_timing_worker_skips_untimed_words_and_nonlexical_alignment(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "soundfile",
        SimpleNamespace(
            info=lambda _path: SimpleNamespace(
                samplerate=16000, channels=1, duration=5.0
            )
        ),
    )
    calls = []
    aligner = SimpleNamespace(
        align=lambda *args: calls.append(args) or SimpleNamespace(words=[])
    )

    def model(words):
        return SimpleNamespace(transcribe=lambda *a, **k: SimpleNamespace(words=words))

    untimed = SimpleNamespace(word="lost", start=None, end=1.0)
    music = SimpleNamespace(word="...", start=1.0, end=1.5)
    state = {}
    result = _transcribe(
        Path("fixture.wav"), model([untimed, music]), aligner, state=state
    )
    assert [row["text"] for row in result] == ["..."]
    assert calls == []
    assert state == {"stage": "transcribe", "word_count": 1}

    spoken = SimpleNamespace(word="hello", start=2.0, end=2.4)
    result = _transcribe(Path("fixture.wav"), model([spoken]), aligner, state=state)
    assert len(calls) == 1
    assert state["stage"] == "refine"
    assert result[0]["text"] == "hello"


def test_first_pass_transcription_never_calls_nyra(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "soundfile",
        SimpleNamespace(
            info=lambda _path: SimpleNamespace(
                samplerate=16000, channels=1, duration=5.0
            )
        ),
    )
    spoken = SimpleNamespace(word="hello", start=1.0, end=1.4)
    model = SimpleNamespace(transcribe=lambda *a, **k: SimpleNamespace(words=[spoken]))
    result = _transcribe(Path("fixture.wav"), model)
    assert result == [{"text": "hello", "start": 1.0, "end": 1.4, "aligned": False}]


def test_align_only_mode_tightens_given_words(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "soundfile",
        SimpleNamespace(
            info=lambda _path: SimpleNamespace(
                samplerate=16000, channels=1, duration=5.0
            )
        ),
    )
    calls = []

    def align(path, text):
        calls.append(text)
        return SimpleNamespace(
            words=[SimpleNamespace(word="hello", start=1.05, end=1.3)]
        )

    result = _align_words(
        Path("fixture.wav"),
        [{"text": "hello", "start": 1.0, "end": 1.4, "aligned": False}],
        SimpleNamespace(align=align),
    )
    assert calls == ["hello"]
    assert result == [{"text": "hello", "start": 1.05, "end": 1.3, "aligned": True}]
    with pytest.raises(ValueError, match="out of order"):
        _align_words(
            Path("fixture.wav"),
            [
                {"text": "b", "start": 2.0, "end": 2.1},
                {"text": "a", "start": 1.0, "end": 1.1},
            ],
            SimpleNamespace(align=align),
        )


def test_alignment_clips_pad_merge_and_split():
    # Explicit 5s padding
    assert merge_alignment_clips([(10_000, 11_000)], 60_000, padding_ms=5_000) == [
        (5_000, 16_000)
    ]
    assert merge_alignment_clips([(1_000, 2_000)], 60_000, padding_ms=5_000) == [
        (0, 7_000)
    ]
    assert merge_alignment_clips([(58_000, 59_500)], 60_000, padding_ms=5_000) == [
        (53_000, 60_000)
    ]
    assert merge_alignment_clips(
        [(10_000, 11_000), (14_000, 15_000), (40_000, 41_000)],
        60_000,
        padding_ms=5_000,
    ) == [(5_000, 20_000), (35_000, 46_000)]
    assert merge_alignment_clips([(30_000, 20_000)], 60_000) == []
    # Default 60s padding before and after, merged before balanced splitting
    assert merge_alignment_clips([(120_000, 121_000)], 300_000) == [
        (60_000, 120_500),
        (120_500, 181_000),
    ]
    clips = merge_alignment_clips([(0, 250_000)], 400_000, max_clip_ms=120_000)
    assert all(right - left <= 120_000 for left, right in clips)
    assert clips[0][0] == 0
    assert clips[-1][1] == 310_000
    # Disjoint and contiguous (no overlapping duplicate clips)
    for (_, prev_end), (next_start, _) in zip(clips, clips[1:], strict=False):
        assert prev_end == next_start


def test_aligned_clip_keeps_timeline_ordered_and_rejects_mismatches():
    words = [
        TimedWord("alpha", 1000, 1300, False),
        TimedWord("beta", 1400, 1700, False),
        TimedWord("gamma", 1800, 2000, False),
    ]
    updated = apply_aligned_clip(
        words,
        [0, 1, 2],
        [
            TimedWord("alpha", 1050, 1250, True),
            TimedWord("beta", 1900, 2100, True),
            TimedWord("gamma", 1850, 1950, False),
        ],
    )
    assert updated[0] == TimedWord("alpha", 1050, 1250, True)
    assert updated[1] == words[1]
    assert updated[2] == words[2]
    with pytest.raises(FamilyFilterError, match="did not match"):
        apply_aligned_clip(words, [0], [TimedWord("other", 1000, 1100, True)])


def test_scan_aligns_only_windows_with_dialogue_hits(tmp_path, monkeypatch):
    requests = []

    class RecordingTiming(_FailingTiming):
        def write(self, data):
            request = json.loads(data)
            requests.append(request)
            if request["mode"] == "align":
                rows = [
                    {**row, "start": row["start"] + 0.01, "aligned": True}
                    for row in request["words"]
                ]
            else:
                rows = [
                    {"text": "fixture", "start": 0.5, "end": 0.7, "aligned": False},
                    {"text": "quiet", "start": 8.0, "end": 8.2, "aligned": False},
                ]
            Path(request["out"]).write_text(json.dumps(rows), encoding="utf-8")

    analysis, attempt = _chunk_analysis(tmp_path, monkeypatch)
    monkeypatch.setattr(family_local_analysis, "_window_findings", lambda *a: [])

    class FakeVision:
        def classify(self, frames, words):
            hit = Candidate(first=0, last=0, uncertain=False)
            return WindowFindings(
                dialogue=(hit,) if "fixture" in words else (), scenes=()
            )

    def fake_extract(_ffmpeg, _source, _start, _duration, output):
        if output[-1].endswith("frame-%02d.jpg"):
            for number in range(1, 7):
                Path(output[-1] % number).write_bytes(b"frame")

    monkeypatch.setattr(family_local_analysis, "_extract", fake_extract)
    analysis._scan_chunk(
        RecordingTiming({}, None),
        FakeVision(),
        Path("source.mkv"),
        attempt,
        start=0,
        duration=12_000,
        audio_index=1,
        video_index=0,
        deadline=time.monotonic() + 60,
    )
    modes = [(row["mode"], row.get("align")) for row in requests]
    assert modes == [("transcribe", False), ("align", None)]
    assert [row["text"] for row in requests[1]["words"]] == ["fixture"]


def test_transcribe_chunk_sends_absolute_paths_for_relative_attempt(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        family_local_analysis, "timing_command", lambda *_args: ["fixture"]
    )
    monkeypatch.setattr(family_local_analysis, "_extract", lambda *a, **k: None)
    relative_attempt = Path("relative-attempt")
    relative_attempt.mkdir()
    captured = {}

    class Recording(_FailingTiming):
        def write(self, data):
            request = json.loads(data)
            captured.update(request)
            Path(request["out"]).write_text("[]", encoding="utf-8")

    analysis = LocalMovieAnalysis(
        ffmpeg=Path("fixture"),
        timing_python=Path("fixture"),
        snapshot=None,
        environment={},
        stop=threading.Event(),
    )
    analysis._transcribe_chunk(
        Recording({}, None),
        Path("source.mkv"),
        relative_attempt,
        start=0,
        duration=120_000,
        audio_index=1,
        deadline=time.monotonic() + 60,
    )
    assert Path(captured["wav"]).is_absolute()
    assert Path(captured["out"]).is_absolute()


def test_transcribe_retries_with_chunked_lcs_on_decoder_overflow(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "soundfile",
        SimpleNamespace(
            info=lambda _path: SimpleNamespace(
                samplerate=16000, channels=1, duration=120.0
            )
        ),
    )
    calls = []

    def transcribe(_audio, **kwargs):
        calls.append(kwargs.get("longform_strategy"))
        if "longform_strategy" not in kwargs:
            raise ValueError(
                "decoder_input_ids plus max_new_tokens exceeds max_target_positions"
            )
        return SimpleNamespace(words=[SimpleNamespace(word="ok", start=1.0, end=1.2)])

    result = _transcribe(Path("fixture.wav"), SimpleNamespace(transcribe=transcribe))
    assert calls == [None, "chunked_lcs"]
    assert result == [{"text": "ok", "start": 1.0, "end": 1.2, "aligned": False}]

    def other_failure(_audio, **_kwargs):
        raise ValueError("unrelated error")

    with pytest.raises(ValueError, match="unrelated error"):
        _transcribe(Path("fixture.wav"), SimpleNamespace(transcribe=other_failure))


def test_remote_asr_retries_transient_then_falls_back_to_local(tmp_path, monkeypatch):
    monkeypatch.setattr(family_local_analysis, "_REMOTE_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(family_local_analysis, "_extract", lambda *a, **k: None)
    monkeypatch.setattr(
        family_local_analysis, "timing_command", lambda *_args: ["fixture"]
    )
    attempt = tmp_path / "attempt"
    attempt.mkdir()

    # Case 1: transient failure recovers on attempt 2 without launching local process.
    calls = {"remote": 0}

    def flaky_remote(*_a, **_kw):
        calls["remote"] += 1
        if calls["remote"] == 1:
            raise family_local_analysis.ExternalAIError("transient timeout")
        return {"words": [{"text": "hello", "start": 0.1, "end": 0.3}]}

    monkeypatch.setattr(family_local_analysis, "transcribe_remote_audio", flaky_remote)
    analysis = LocalMovieAnalysis(
        ffmpeg=Path("ffmpeg"),
        timing_python=Path("local-py"),
        stop=threading.Event(),
        remote_asr_url="http://127.0.0.1:11438",
        fallback_local=True,
    )
    words = analysis._transcribe_chunk(
        _FakeTiming(),
        Path("movie.mkv"),
        attempt,
        start=0,
        duration=10_000,
        audio_index=1,
        deadline=time.monotonic() + 60,
    )
    assert calls["remote"] == 2
    assert [w.text for w in words] == ["hello"]

    # Case 2: persistent remote failure falls back cleanly to local timing worker.
    def always_down(*_a, **_kw):
        raise family_local_analysis.ExternalAIError("server offline")

    monkeypatch.setattr(family_local_analysis, "transcribe_remote_audio", always_down)
    words_fb = analysis._transcribe_chunk(
        _FakeTiming(),
        Path("movie.mkv"),
        attempt,
        start=0,
        duration=10_000,
        audio_index=1,
        deadline=time.monotonic() + 60,
    )
    assert [w.text for w in words_fb] == ["fixture"]


def test_scan_vision_retry_and_chunk_checkpoint_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(family_local_analysis, "_VISION_RETRY_DELAYS", (0.0,))
    monkeypatch.setattr(family_local_analysis, "_extract", lambda *a, **k: None)
    monkeypatch.setattr(
        family_local_analysis, "timing_command", lambda *_args: ["fixture"]
    )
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
    classify_calls = {"count": 0}

    class _FlakyVision(LocalVision):
        def check(self):
            pass

        def classify(self, _frames, _words):
            classify_calls["count"] += 1
            if classify_calls["count"] == 1:
                raise FamilyFilterError("temporary Ollama hiccup")
            return WindowFindings(
                dialogue=(Candidate(first=0, last=0, uncertain=False),), scenes=()
            )

    monkeypatch.setattr(family_local_analysis, "LocalVision", _FlakyVision)
    orig_extract = family_local_analysis._extract

    def _fake_extract(_ff, _src, _start, dur, out):
        frame_dir = Path(out[-1]).parent
        for idx in range(max(1, round(dur / 1000))):
            (frame_dir / f"frame-{idx + 1:02d}.jpg").write_bytes(b"jpg")

    monkeypatch.setattr(family_local_analysis, "_extract", _fake_extract)
    assert orig_extract is not None
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    ckpt = tmp_path / "ckpt"
    analysis = LocalMovieAnalysis(
        ffmpeg=Path("ffmpeg"),
        timing_python=Path("fixture"),
        stop=threading.Event(),
    )
    words_1: list[TimedWord] = []
    f1 = analysis.scan(
        Path("movie.mkv"),
        attempt,
        duration=6_000,
        audio_index=1,
        video_index=0,
        words_out=words_1,
        checkpoint_root=ckpt,
    )
    assert classify_calls["count"] == 2
    assert len(f1) == 1
    assert len(words_1) == 1

    # Second run resumes from checkpoint without calling vision again.
    classify_calls["count"] = 0
    words_2: list[TimedWord] = []
    f2 = analysis.scan(
        Path("movie.mkv"),
        attempt,
        duration=6_000,
        audio_index=1,
        video_index=0,
        words_out=words_2,
        checkpoint_root=ckpt,
    )
    assert classify_calls["count"] == 0
    assert f2 == f1
    assert words_2 == words_1


def test_sanitize_vision_indices_clamps_swaps_and_drops():
    from mkv_episode_matcher.media.family_vision import _sanitize_indices

    # Empty input drops all hallucinated ranges.
    assert _sanitize_indices((Candidate(first=0, last=0, uncertain=False),), 0) == ()

    # Off-by-one last gets clamped and marked uncertain; inverted swaps and marks uncertain;
    # completely out-of-range gets dropped.
    raw = (
        Candidate(first=0, last=2, uncertain=False),
        Candidate(first=1, last=3, uncertain=False),
        Candidate(first=2, last=1, uncertain=False),
        Candidate(first=5, last=6, uncertain=False),
    )
    sanitized = _sanitize_indices(raw, 3)
    assert sanitized == (
        Candidate(first=0, last=2, uncertain=False),
        Candidate(first=1, last=2, uncertain=True),
        Candidate(first=1, last=2, uncertain=True),
    )


def test_align_clip_clamps_boundary_straddle_and_tighten_falls_back(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(family_local_analysis, "_REMOTE_RETRY_DELAYS", (0.0,))
    monkeypatch.setattr(family_local_analysis, "_extract", lambda *a, **k: None)
    attempt = tmp_path / "attempt"
    attempt.mkdir()

    # Simulate exact Dark of the Moon boundary: window 209920..226850ms, word ends at 227100ms,
    # and remote aligner overshoots clip end by 80ms.
    left, right = 209_920, 226_850
    clip_sec = (right - left) / 1000.0
    straddle_words = [
        TimedWord("hello", 210_000, 210_400, False),
        TimedWord("world", 226_400, 227_100, False),
    ]
    seen_relative: list[list[dict[str, object]]] = []

    def fake_align(_url, _wav, rel, **_kw):
        seen_relative.append(rel)
        return [
            {"text": "hello", "start": 0.08, "end": 0.45, "aligned": True},
            {"text": "world", "start": 16.48, "end": clip_sec + 0.08, "aligned": True},
        ]

    monkeypatch.setattr(family_local_analysis, "align_remote_audio", fake_align)
    analysis = LocalMovieAnalysis(
        ffmpeg=Path("ffmpeg"),
        timing_python=None,
        stop=threading.Event(),
        remote_asr_url="http://127.0.0.1:11438",
        fallback_local=False,
    )
    aligned = analysis._align_clip(
        None,
        Path("movie.mkv"),
        attempt,
        left=left,
        right=right,
        clip_words=straddle_words,
        audio_index=1,
        deadline=time.monotonic() + 60,
    )
    assert seen_relative[0][-1]["end"] <= clip_sec
    assert len(aligned) == 2
    assert aligned[-1].end_ms <= right

    # _tighten_hits preserves original unaligned words instead of crashing the movie scan.
    monkeypatch.setattr(
        analysis,
        "_align_range",
        lambda *_a, **_kw: (_ for _ in ()).throw(FamilyFilterError("bad single clip")),
    )
    kept = analysis._tighten_hits(
        None,
        Path("movie.mkv"),
        attempt,
        words=straddle_words,
        nearby_indices=[0, 1],
        hits=(Candidate(first=0, last=0, uncertain=False),),
        duration=300_000,
        audio_index=1,
        deadline=time.monotonic() + 60,
    )
    assert kept == straddle_words


def test_scan_modes_balanced_fast_vision_and_audio_only(tmp_path, monkeypatch):
    # Scene timestamp scaling respects frame_step_ms (e.g., 2000ms for balanced).
    hit = Candidate(first=1, last=2, uncertain=False)
    findings_2s = family_local_analysis._window_findings(
        WindowFindings(dialogue=(), scenes=(hit,)), [], 10_000, 60_000, 2000
    )
    assert len(findings_2s) == 1
    assert findings_2s[0].start_ms == 10_000  # 10_000 + 1*2000 - 2000
    assert findings_2s[0].end_ms == 18_000  # 10_000 + 2*2000 + 2*2000

    # Audio-only mode extracts zero video frames and calls classify_dialogue_only.
    analysis, attempt = _chunk_analysis(tmp_path, monkeypatch)
    analysis.scan_mode = "audio_only"
    analysis._scan_spec = family_local_analysis.SCAN_MODE_SPECS["audio_only"]
    frame_extractions = 0
    dialogue_calls = 0

    def fake_extract(_ff, _src, _start, _dur, out):
        nonlocal frame_extractions
        if out[-1].endswith(".jpg"):
            frame_extractions += 1

    class FakeDialogueVision:
        def check(self):
            pass

        def classify(self, _frames, _words):
            raise AssertionError("Vision classify should not run in audio_only mode")

        def classify_dialogue_only(self, words):
            nonlocal dialogue_calls
            dialogue_calls += 1
            return WindowFindings(
                dialogue=(Candidate(first=0, last=0, uncertain=False),)
                if words
                else (),
                scenes=(),
            )

    monkeypatch.setattr(family_local_analysis, "_extract", fake_extract)
    monkeypatch.setattr(
        analysis,
        "_transcribe_chunk",
        lambda *_a, **_kw: [
            TimedWord(text="sample", start_ms=500, end_ms=900, aligned=True)
        ],
    )
    out_findings, _out_words = analysis._scan_chunk_with_words(
        None,
        FakeDialogueVision(),
        Path("source.mkv"),
        attempt,
        start=0,
        duration=12_000,
        audio_index=1,
        video_index=0,
        deadline=time.monotonic() + 60,
        chunk_index=0,
        total_chunks=1,
        progress_callback=None,
    )
    assert frame_extractions == 0
    assert dialogue_calls == 1
    assert len(out_findings) == 1
    assert out_findings[0].category == "sexual_dialogue"

    # Checkpoint written in audio_only is invalidated when vision is required,
    # while a vision checkpoint is reused when switching to audio_only.
    ckpt = tmp_path / "scan-chunk-000000000.json"
    family_local_analysis._write_scan_chunk_checkpoint(
        ckpt, out_findings, [], scan_mode="audio_only"
    )
    assert (
        family_local_analysis._read_scan_chunk_checkpoint(
            ckpt, 12_000, require_vision=True
        )
        is None
    )
    assert (
        family_local_analysis._read_scan_chunk_checkpoint(
            ckpt, 12_000, require_vision=False
        )
        is not None
    )
    family_local_analysis._write_scan_chunk_checkpoint(
        ckpt, out_findings, [], scan_mode="balanced"
    )
    assert (
        family_local_analysis._read_scan_chunk_checkpoint(
            ckpt, 12_000, require_vision=True
        )
        is not None
    )


def test_fast_vision_uses_3s_select_step(tmp_path, monkeypatch):
    analysis, attempt = _chunk_analysis(tmp_path, monkeypatch)
    analysis.scan_mode = "fast_vision"
    analysis._scan_spec = family_local_analysis.SCAN_MODE_SPECS["fast_vision"]
    seen_vf: list[str] = []

    def fake_extract(_ff, _src, _start, _dur, out):
        if "-vf" in out:
            seen_vf.append(out[out.index("-vf") + 1])
            frame_dir = Path(out[-1]).parent
            (frame_dir / "frame-01.jpg").write_bytes(b"jpg")

    class FakeVision:
        def classify(self, _frames, _words):
            return WindowFindings(dialogue=(), scenes=())

    monkeypatch.setattr(family_local_analysis, "_extract", fake_extract)
    monkeypatch.setattr(analysis, "_transcribe_chunk", lambda *_a, **_kw: [])
    analysis._scan_chunk_with_words(
        None,
        FakeVision(),
        Path("source.mkv"),
        attempt,
        start=0,
        duration=18_000,
        audio_index=1,
        video_index=0,
        deadline=time.monotonic() + 60,
        chunk_index=0,
        total_chunks=1,
        progress_callback=None,
    )
    assert len(seen_vf) == 1
    assert "floor(t/3)" in seen_vf[0]


def test_filter_static_and_dark_frames_and_split_dialogue_vision(tmp_path, monkeypatch):
    from PIL import Image

    black = tmp_path / "f0.jpg"
    dup1 = tmp_path / "f1.jpg"
    dup2 = tmp_path / "f2.jpg"
    diff = tmp_path / "f3.jpg"
    Image.new("RGB", (64, 36), (2, 2, 2)).save(black)
    Image.new("RGB", (64, 36), (120, 80, 40)).save(dup1)
    Image.new("RGB", (64, 36), (120, 80, 40)).save(dup2)
    Image.new("RGB", (64, 36), (20, 180, 220)).save(diff)

    kept = family_local_analysis._filter_static_and_dark_frames([
        (black, 0),
        (dup1, 2000),
        (dup2, 4000),
        (diff, 6000),
    ])
    assert [ts for _, ts in kept] == [2000, 6000]

    # split_dialogue_vision runs Pass 1 (audio) -> Pass 2 (dialogue) -> Pass 3 (scenes)
    events: list[str] = []
    seen_models: list[str] = []

    class FakeSplitVision(LocalVision):
        def __init__(self, base_url=None, model=None):
            super().__init__(base_url=base_url, model=model)
            seen_models.append(self.model)

        def check(self):
            pass

        def classify_dialogue_only(self, words):
            events.append("dialogue")
            return WindowFindings(
                dialogue=(Candidate(first=0, last=0, uncertain=False),)
                if words
                else (),
                scenes=(),
            )

        def classify_scenes_only(self, frames):
            events.append(f"scenes:{len(frames)}")
            return WindowFindings(
                dialogue=(),
                scenes=(Candidate(first=1, last=1, uncertain=False),),
            )

    monkeypatch.setattr(family_local_analysis, "LocalVision", FakeSplitVision)
    analysis, attempt = _chunk_analysis(tmp_path, monkeypatch)
    analysis.scan_mode = "split_dialogue_vision"
    analysis._scan_spec = family_local_analysis.SCAN_MODE_SPECS["split_dialogue_vision"]
    analysis.vision_model = "qwen3-vl:8b-instruct"

    def fake_transcribe(*_a, **_kw):
        events.append("transcribe")
        return [TimedWord(text="hello", start_ms=500, end_ms=900, aligned=True)]

    def fake_extract(_ff, _src, _start, _dur, out):
        frame_dir = Path(out[-1]).parent
        Image.new("RGB", (64, 36), (2, 2, 2)).save(frame_dir / "frame-001.jpg")
        Image.new("RGB", (64, 36), (120, 80, 40)).save(frame_dir / "frame-002.jpg")
        Image.new("RGB", (64, 36), (120, 80, 40)).save(frame_dir / "frame-003.jpg")
        Image.new("RGB", (64, 36), (20, 180, 220)).save(frame_dir / "frame-004.jpg")

    monkeypatch.setattr(analysis, "_transcribe_chunk", fake_transcribe)
    monkeypatch.setattr(family_local_analysis, "_extract", fake_extract)
    ckpt = tmp_path / "split-ckpt"
    words_out: list[TimedWord] = []
    findings = analysis.scan(
        Path("movie.mkv"),
        attempt,
        duration=8_000,
        audio_index=1,
        video_index=0,
        words_out=words_out,
        checkpoint_root=ckpt,
    )
    assert seen_models == ["qwen3-vl:8b-instruct"]
    assert events == ["transcribe", "dialogue", "scenes:2"]
    assert {f.category for f in findings} == {"sexual_dialogue", "sexual_scene"}
    assert len(words_out) == 1

    # Re-running resumes all 3 passes from checkpoints without re-calling ASR or VLM.
    events.clear()
    findings2 = analysis.scan(
        Path("movie.mkv"),
        attempt,
        duration=8_000,
        audio_index=1,
        video_index=0,
        checkpoint_root=ckpt,
    )
    assert events == []
    assert findings2 == findings


def test_local_vision_uses_custom_model_name(monkeypatch):
    seen_bodies: list[dict] = []

    class FakeResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def iter_content(self, _n):
            yield json.dumps({
                "done_reason": "stop",
                "message": {"content": '{"dialogue":[],"scenes":[]}'},
            }).encode()

    with LocalVision(
        base_url="http://127.0.0.1:11435", model="qwen3-vl:8b-instruct"
    ) as v:
        monkeypatch.setattr(
            v.session,
            "request",
            lambda _m, _u, json=None, **_kw: (seen_bodies.append(json), FakeResp())[1],
        )
        v.classify_dialogue_only(["test"])
    assert seen_bodies[0]["model"] == "qwen3-vl:8b-instruct"
    assert "images" not in seen_bodies[0]["messages"][1]
