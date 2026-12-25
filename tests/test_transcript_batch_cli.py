import json
from unittest.mock import Mock, patch

from typer.testing import CliRunner

from mkv_episode_matcher.cli import app
from mkv_episode_matcher.media.transcript_batch import (
    CollectedFile,
    CollectedWindow,
    TranscriptBatchResult,
)


def _inputs(tmp_path):
    media = tmp_path / "episode.mkv"
    media.touch()
    probe = tmp_path / "probe.json"
    probe.write_text(
        json.dumps({
            "format": {
                "duration": 1800,
                "size": 1000,
                "format_name": "matroska",
            },
            "streams": [
                {
                    "index": 2,
                    "codec_type": "audio",
                    "codec_name": "ac3",
                    "channels": 6,
                    "channel_layout": "5.1",
                    "tags": {"language": "eng"},
                    "disposition": {"default": 1},
                }
            ],
        }),
        encoding="utf-8",
    )
    return media, probe


@patch("mkv_episode_matcher.core.providers.asr.get_asr_provider")
def test_cli_stops_before_media_or_model_without_confirmation(mock_asr, tmp_path):
    media, probe = _inputs(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "collect-transcripts",
            str(media),
            "--media-id",
            "disc-01-title-000",
            "--probe-report",
            str(probe),
        ],
    )

    assert result.exit_code == 2
    assert "stopped before media access" in result.stdout
    mock_asr.assert_not_called()


@patch("mkv_episode_matcher.media.transcript_batch.resolve_ffmpeg_path")
@patch("mkv_episode_matcher.core.providers.asr.get_asr_provider")
@patch("mkv_episode_matcher.media.transcript_batch.collect_transcript_batch")
def test_confirmed_cli_writes_private_and_safe_reports(
    mock_collect,
    mock_asr,
    mock_resolve,
    tmp_path,
):
    media, probe = _inputs(tmp_path)
    executable = tmp_path / "ffmpeg.exe"
    executable.touch()
    private = tmp_path / "private.json"
    metrics = tmp_path / "metrics.json"
    mock_resolve.return_value = executable
    mock_asr.return_value = Mock()
    mock_collect.return_value = TranscriptBatchResult(
        "saved-transcript-evidence",
        "small",
        "cpu",
        (
            CollectedFile(
                "disc-01-title-000",
                1800,
                2,
                "collected",
                (
                    CollectedWindow(
                        300,
                        "Private dragon dialogue.",
                        3,
                        -30,
                        -5,
                    ),
                ),
                (2,),
            ),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "collect-transcripts",
            str(media),
            "--media-id",
            "disc-01-title-000",
            "--probe-report",
            str(probe),
            "--report-out",
            str(private),
            "--metrics-out",
            str(metrics),
            "--sampling-mode",
            "intro",
            "--intro-start",
            "120",
            "--preferred-audio-stream",
            "2",
            "--confirm-read",
        ],
    )

    assert result.exit_code == 0
    assert "one CPU ASR model" in result.stdout
    assert "Private dragon dialogue" in private.read_text(encoding="utf-8")
    assert "dragon" not in metrics.read_text(encoding="utf-8")
    mock_collect.assert_called_once()
    assert mock_collect.call_args.kwargs["sampling_mode"] == "intro"
    assert mock_collect.call_args.kwargs["intro_start_seconds"] == 120
    assert mock_collect.call_args.kwargs["preferred_stream_index"] == 2


@patch("mkv_episode_matcher.media.family_transcript.collect_full_family_transcript")
@patch("mkv_episode_matcher.media.family_setup.check_timing_runtime")
@patch("mkv_episode_matcher.core.providers.asr.get_asr_provider")
def test_family_full_routes_only_after_explicit_confirmation(
    mock_asr, check, collect, tmp_path
):
    media, probe = _inputs(tmp_path)
    tools = {name: tmp_path / f"{name}.exe" for name in ("python", "ffmpeg", "ffprobe")}
    for tool in tools.values():
        tool.touch()
    args = [
        "collect-transcripts",
        str(media),
        "--media-id",
        "feature-01",
        "--probe-report",
        str(probe),
        "--sampling-mode",
        "family-full",
        "--family-timing-python",
        str(tools["python"]),
        "--ffmpeg-path",
        str(tools["ffmpeg"]),
        "--ffprobe-path",
        str(tools["ffprobe"]),
        "--report-out",
        str(tmp_path / "private.json"),
        "--metrics-out",
        str(tmp_path / "metrics.json"),
    ]
    rejected = CliRunner().invoke(app, args)
    assert rejected.exit_code == 2
    check.assert_not_called()
    collect.assert_not_called()

    collect.return_value = {"word_count": 42}
    accepted = CliRunner().invoke(app, [*args, "--confirm-read"])
    assert accepted.exit_code == 0, accepted.stdout
    check.assert_called_once_with(tools["python"], None)
    collect.assert_called_once()
    assert collect.call_args.kwargs["source"] == media
    assert "word_count" in accepted.stdout
    mock_asr.assert_not_called()
