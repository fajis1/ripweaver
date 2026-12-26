import json
import os

from typer.testing import CliRunner

from mkv_episode_matcher.media.family_cli import app
from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    load_record,
    write_record,
)
from mkv_episode_matcher.media.family_local_analysis import (
    TimedWord,
    merge_chunk_words,
    owned_chunk_words,
)
from mkv_episode_matcher.media.family_setup import tool_environment
from mkv_episode_matcher.media.family_words import WordTimeline


def test_overlap_has_one_owner_and_prefers_nyra_at_the_seam():
    previous = [
        TimedWord("near", 119_930, 120_030, False),
        TimedWord("echo", 120_050, 120_250, False),
    ]
    current = [
        TimedWord("near", 119_950, 120_100, True),
        TimedWord("yes", 120_300, 120_420, True),
        TimedWord("yes", 120_400, 120_530, True),
    ]
    first = owned_chunk_words(previous, 0, 120_000)
    merge_chunk_words(first, owned_chunk_words(current, 120_000, 240_000))
    assert [(word.text, word.aligned) for word in first] == [
        ("near", True),
        ("yes", True),
        ("yes", True),
    ]


def test_timing_environment_keeps_a_nonpersonal_windows_cache_label(monkeypatch):
    monkeypatch.setenv("USERNAME", "fixture-user")
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-value")
    environment = tool_environment()
    assert "USERNAME" not in environment
    assert "GEMINI_API_KEY" not in environment
    if os.name == "nt":
        assert environment["LOGNAME"] == "ripweaver"


def test_saved_dialogue_scan_redacts_words_and_keeps_analysis_incomplete(tmp_path):
    path = tmp_path / "words.json"
    policy = tmp_path / "policy.json"
    evidence = tmp_path / "evidence.json"
    write_record(
        path,
        WordTimeline.model_validate({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "a" * 64,
            "duration_ms": 10_000,
            "audio_stream_index": 1,
            "words": [
                {
                    "text": "fixture",
                    "start": 2.0,
                    "end": 2.25,
                    "nyraTiming": {"start": 2.0, "end": 2.25},
                },
            ],
        }),
        compact=True,
    )
    policy.write_text(
        json.dumps({
            "mode": "family-filter-word-policy",
            "schema_version": 1,
            "rules": [{"phrase": "fixture", "category": "sexual_dialogue"}],
        }),
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        app, ["find-dialogue", str(path), str(policy), "--out", str(evidence)]
    )
    assert result.exit_code == 0
    assert "fixture" not in result.stdout
    assert "fixture" not in evidence.read_text(encoding="utf-8")
    report, _ = load_record(evidence, FamilyEvidence)
    assert report.completed_categories == ()
    assert [(r.start_ms, r.end_ms, r.uncertain) for r in report.findings] == [
        (1970, 2280, False)
    ]
