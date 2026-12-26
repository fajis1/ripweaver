import json
import os

from typer.testing import CliRunner

from mkv_episode_matcher.media.family_cli import app
from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    Finding,
    load_record,
    write_record,
)
from mkv_episode_matcher.media.family_local_analysis import (
    TimedWord,
    merge_chunk_words,
    owned_chunk_words,
)
from mkv_episode_matcher.media.family_setup import tool_environment
from mkv_episode_matcher.media.family_words import (
    WordTimeline,
    refine_evidence_findings,
)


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


def _refine_fixture(aligned_flags):
    def build(words):
        return WordTimeline.model_validate({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": "a" * 64,
            "duration_ms": 60_000,
            "audio_stream_index": 1,
            "words": words,
        })

    raw = [
        {"text": "fixture", "start": 10.0, "end": 10.5},
        {"text": "other", "start": 11.0, "end": 11.5},
        {"text": "plain", "start": 12.0, "end": 12.25},
    ]
    refined = [
        {**row, "start": row["start"] + 0.125, "end": row["end"] - 0.125}
        if flag
        else row
        for row, flag in zip(raw, aligned_flags, strict=True)
    ]
    for row, flag in zip(refined, aligned_flags, strict=True):
        if flag:
            row["nyraTiming"] = {"start": row["start"], "end": row["end"]}
    evidence = FamilyEvidence(
        mode="family-filter-evidence",
        schema_version=1,
        source_sha256="a" * 64,
        duration_ms=60_000,
        audio_stream_index=1,
        completed_categories=(),
        findings=(
            Finding(
                finding_id="term-0-0-sexual_dialogue",
                category="sexual_dialogue",
                start_ms=9_500,
                end_ms=11_000,
                uncertain=True,
            ),
            Finding(
                finding_id="dialogue-0-0",
                category="sexual_dialogue",
                start_ms=10_900,
                end_ms=11_900,
                uncertain=True,
            ),
            Finding(
                finding_id="scene-0-0",
                category="sexual_scene",
                start_ms=20_000,
                end_ms=24_000,
                uncertain=True,
            ),
        ),
    )
    return evidence, build(raw), build(refined)


def test_refinement_tightens_bounds_without_clearing_uncertainty():
    evidence, original, refined = _refine_fixture([True, True, False])
    result = {
        row.finding_id: row
        for row in refine_evidence_findings(evidence, original, refined).findings
    }
    term = result["term-0-0-sexual_dialogue"]
    assert (term.start_ms, term.end_ms, term.uncertain) == (10_095, 10_405, False)
    context = result["dialogue-0-0"]
    assert (context.start_ms, context.end_ms, context.uncertain) == (
        10_625,
        11_875,
        True,
    )
    assert result["scene-0-0"] == evidence.findings[2]


def test_refinement_keeps_wide_uncertain_skip_when_nyra_misses():
    evidence, original, refined = _refine_fixture([False, False, False])
    assert refine_evidence_findings(evidence, original, refined) == evidence


def test_refine_timing_requires_confirmation_before_media_access(tmp_path):
    result = CliRunner().invoke(
        app,
        [
            "refine-timing",
            str(tmp_path / "words.json"),
            str(tmp_path / "evidence.json"),
            str(tmp_path / "movie.mkv"),
            "--words-out",
            str(tmp_path / "out.json"),
            "--family-timing-python",
            str(tmp_path / "python.exe"),
        ],
    )
    assert result.exit_code == 1
    assert "--confirm-read" in result.output
    assert not (tmp_path / "out.json").exists()
