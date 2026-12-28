"""RipWeaver commands for planning, revising, and rendering a Family edition."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    FamilyFilterError,
    FamilyRevision,
    Override,
    Span,
    effective_edits,
    finding_edits,
    load_record,
    write_record,
)

app = typer.Typer(no_args_is_help=True)
NewJSON = Annotated[
    Path, typer.Option("--out", help="A new private revision JSON file")
]


def _abort(error: Exception) -> None:
    message = (
        str(error) if isinstance(error, FamilyFilterError) else type(error).__name__
    )
    typer.echo(message, err=True)
    raise typer.Exit(code=1) from None


@app.command("install-timing")
def install_timing(
    runtime_dir: Annotated[
        Path | None, typer.Option(help="New isolated runtime directory")
    ] = None,
    confirm_install: Annotated[
        bool,
        typer.Option(
            "--confirm-install", help="Download optional packages and model weights"
        ),
    ] = False,
) -> None:
    """Set up CrisperWhisper and Nyra in their own Python environment."""
    from mkv_episode_matcher.media.family_setup import (
        default_runtime,
        install_timing_runtime,
    )

    if not confirm_install:
        _abort(
            FamilyFilterError(
                "Run with --confirm-install to download the optional timing tools"
            )
        )
        return
    try:
        python = install_timing_runtime(runtime_dir or default_runtime())
    except (FamilyFilterError, OSError) as exc:
        _abort(exc)
        return
    typer.echo(f"Timing runtime ready. Select it in RipWeaver Settings: {python}")


@app.command("install-separator")
def install_separator(
    backend: Annotated[
        str,
        typer.Option(
            "--backend",
            help="ONNX execution backend: cpu, directml, cuda, or coreml",
        ),
    ] = "cpu",
    runtime_dir: Annotated[
        Path | None, typer.Option(help="New isolated separator runtime directory")
    ] = None,
    model: Annotated[
        str,
        typer.Option(
            "--model",
            help="audio-separator model filename to prefetch",
        ),
    ] = "UVR-MDX-NET-Voc_FT.onnx",
    confirm_install: Annotated[
        bool,
        typer.Option(
            "--confirm-install",
            help="Download optional audio-separator packages and model weights",
        ),
    ] = False,
) -> None:
    """Set up isolated local vocal-stem separation (ONNX CPU/DirectML/CUDA/CoreML)."""
    from mkv_episode_matcher.media.family_setup import (
        default_separator_runtime,
        install_separator_runtime,
    )

    normalized = backend.strip().lower()
    if normalized not in ("auto", "cpu", "directml", "cuda", "coreml"):
        _abort(
            FamilyFilterError(
                "Choose auto, cpu, directml, cuda, or coreml for --backend"
            )
        )
        return
    if not confirm_install:
        _abort(
            FamilyFilterError(
                "Run with --confirm-install to download the optional audio separator tools"
            )
        )
        return
    try:
        python = install_separator_runtime(
            runtime_dir or default_separator_runtime(),
            backend=normalized,  # type: ignore[arg-type]
            model_filename=model,
        )
    except (FamilyFilterError, OSError) as exc:
        _abort(exc)
        return
    typer.echo(
        f"Audio separator runtime ({normalized}) ready. Select it in RipWeaver Settings: {python}"
    )


@app.command("plan")
def plan(
    evidence_file: Path,
    output: NewJSON,
    include_profanity: Annotated[bool, typer.Option("--include-profanity")] = False,
    words: Annotated[
        Path | None, typer.Option(help="Saved source-timeline word JSON")
    ] = None,
    word_policy: Annotated[
        Path | None, typer.Option(help="Saved phrase policy JSON")
    ] = None,
) -> None:
    """Create an initial edit revision from saved detector findings only."""
    try:
        evidence, _ = load_record(evidence_file, FamilyEvidence)
        if words is not None and word_policy is not None:
            from mkv_episode_matcher.media.family_words import (
                WordPolicy,
                WordTimeline,
                add_word_findings,
            )

            timeline, _ = load_record(words, WordTimeline)
            policy, _ = load_record(word_policy, WordPolicy)
            evidence = add_word_findings(evidence, timeline, policy)
        elif words is not None or word_policy is not None:
            raise FamilyFilterError("Pass --words and --word-policy together")
        revision = FamilyRevision(
            evidence=evidence, include_profanity=include_profanity
        )
        digest = write_record(output, revision)
    except (FamilyFilterError, ValidationError) as exc:
        _abort(exc)
        return
    typer.echo(digest)


@app.command("find-dialogue")
def find_dialogue(
    words_file: Path,
    policy_file: Path,
    output: Annotated[
        Path, typer.Option("--out", help="New dialogue-free candidate evidence JSON")
    ],
) -> None:
    """Find vocabulary hits from saved word timings without reading the MKV."""
    from mkv_episode_matcher.media.family_words import (
        WordPolicy,
        WordTimeline,
        add_word_findings,
    )

    try:
        timeline, _ = load_record(words_file, WordTimeline)
        policy, _ = load_record(policy_file, WordPolicy)
        base = FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256=timeline.source_sha256,
            duration_ms=timeline.duration_ms,
            audio_stream_index=timeline.audio_stream_index,
            completed_categories=(),
            findings=(),
        )
        evidence = add_word_findings(base, timeline, policy)
        write_record(output, evidence)
    except (FamilyFilterError, ValidationError) as exc:
        _abort(exc)
        return
    typer.echo(f"Saved {len(evidence.findings)} dialogue candidates for review.")


@app.command("refine-timing")
def refine_timing(
    words_file: Path,
    evidence_file: Path,
    source: Path,
    words_out: Annotated[
        Path, typer.Option("--words-out", help="New private refined word JSON")
    ],
    timing_python: Annotated[
        Path,
        typer.Option(
            "--family-timing-python", help="Isolated CrisperWhisper and Nyra Python"
        ),
    ],
    evidence_out: Annotated[
        Path | None,
        typer.Option("--evidence-out", help="New evidence JSON with tightened bounds"),
    ] = None,
    crisper_snapshot: Annotated[
        Path | None,
        typer.Option("--family-crisper-snapshot", help="Optional cached snapshot"),
    ] = None,
    ffmpeg_path: Annotated[Path | None, typer.Option("--ffmpeg-path")] = None,
    ffprobe_path: Annotated[Path | None, typer.Option("--ffprobe-path")] = None,
    padding_seconds: Annotated[
        int,
        typer.Option(
            "--padding-seconds",
            min=0,
            max=300,
            help="Seconds before and after each flagged span to align",
        ),
    ] = 60,
    confirm_read: Annotated[
        bool,
        typer.Option("--confirm-read", help="Authorize reading the exact MKV"),
    ] = False,
) -> None:
    """Run Nyra only around flagged dialogue to tighten its timing."""
    try:
        if not confirm_read:
            raise FamilyFilterError(
                "Review the exact inputs and repeat with --confirm-read"
            )
        from mkv_episode_matcher.media.family_setup import check_timing_runtime
        from mkv_episode_matcher.media.family_transcript import (
            refine_family_dialogue_timing,
        )
        from mkv_episode_matcher.media.ffprobe_runner import (
            FFprobeError,
            resolve_ffprobe_path,
        )
        from mkv_episode_matcher.media.transcript_batch import (
            TranscriptBatchError,
            resolve_ffmpeg_path,
        )

        try:
            ffmpeg = resolve_ffmpeg_path(ffmpeg_path)
            ffprobe = resolve_ffprobe_path(ffprobe_path)
        except (FFprobeError, TranscriptBatchError) as exc:
            raise FamilyFilterError(type(exc).__name__) from None
        check_timing_runtime(timing_python, crisper_snapshot)
        metrics = refine_family_dialogue_timing(
            words_file=words_file,
            evidence_file=evidence_file,
            source=source,
            words_out=words_out,
            evidence_out=evidence_out,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            timing_python=timing_python,
            snapshot=crisper_snapshot,
            padding_ms=padding_seconds * 1000,
            progress=lambda done, total: typer.echo(f"Aligned clip {done} of {total}"),
        )
    except (FamilyFilterError, ValidationError, OSError) as exc:
        _abort(exc)
        return
    typer.echo(json.dumps(metrics))


@app.command("review")
def review(revision_file: Path) -> None:
    """List the findings and effective edit intervals on the source timeline."""
    try:
        revision, digest = load_record(revision_file, FamilyRevision)
    except FamilyFilterError as exc:
        _abort(exc)
        return
    decisions = finding_edits(revision)
    rows = sorted(
        revision.evidence.findings, key=lambda row: (not row.uncertain, row.start_ms)
    )
    report = {
        "revision_sha256": digest,
        "incomplete_categories": revision.incomplete_categories,
        "findings": [
            {
                **row.model_dump(),
                "decision": decisions[row.finding_id].model_dump()
                if decisions[row.finding_id] is not None
                else "restore",
            }
            for row in rows
            if row.finding_id in decisions
        ],
        "effective_edits": [edit.model_dump() for edit in effective_edits(revision)],
    }
    typer.echo(json.dumps(report, indent=2))


@app.command("revise")
def revise(
    revision_file: Path,
    output: NewJSON,
    decision: Annotated[str, typer.Option(help="restore, mute, or skip")],
    finding_id: Annotated[str | None, typer.Option(help="Exact finding ID")] = None,
    start_ms: Annotated[
        int | None, typer.Option(help="Optional adjusted start")
    ] = None,
    end_ms: Annotated[int | None, typer.Option(help="Optional adjusted end")] = None,
) -> None:
    """Save a new revision for a finding or restore an entire interval."""
    try:
        previous, _ = load_record(revision_file, FamilyRevision)
        span = None
        if start_ms is not None or end_ms is not None:
            span = Span.model_validate({"start_ms": start_ms, "end_ms": end_ms})
        change = Override.model_validate({
            "finding_id": finding_id,
            "decision": decision,
            "span": span,
        })
        digest = write_record(output, previous.revise(change))
    except (FamilyFilterError, ValidationError) as exc:
        _abort(exc)
        return
    typer.echo(digest)


@app.command("render")
def render(
    revision_file: Path,
    source: Path,
    destination: Path,
    revision_sha256: Annotated[
        str, typer.Option(help="Digest from family-filter review")
    ],
    ffmpeg: Annotated[Path, typer.Option(help="Explicit FFmpeg executable")],
    ffprobe: Annotated[Path, typer.Option(help="Explicit FFprobe executable")],
    confirm_render: Annotated[
        bool,
        typer.Option(
            "--confirm-render", help="Authorize this media read and staging write"
        ),
    ] = False,
    cut_profile: Annotated[
        str, typer.Option(help="lossless (FFV1) or compatible (lossy H.264)")
    ] = "lossless",
    audio_mute_mode: Annotated[
        str,
        typer.Option(
            "--audio-mute-mode",
            help="full (silence all channels) or stem (vocal-stem mute)",
        ),
    ] = "full",
    surround_mode: Annotated[
        str,
        typer.Option(
            "--surround-mode",
            help="center-only (isolate FC on surround) or full-mix",
        ),
    ] = "center-only",
    audio_fade_ms: Annotated[int, typer.Option("--audio-fade-ms", min=10, max=50)] = 20,
    separator_url: Annotated[
        str | None,
        typer.Option(
            "--separator-url",
            help="Optional private LAN CT 101 RoFormer separator base URL",
        ),
    ] = None,
    timeout: Annotated[int, typer.Option(min=1, max=86_400)] = 21_600,
) -> None:
    """Render one approved edit revision to a new staged Family MKV."""
    from mkv_episode_matcher.media.family_audio_stem import (
        RemoteStemSeparator,
        StemAudioOptions,
        build_default_separator,
    )
    from mkv_episode_matcher.media.family_render import render_family_mkv

    try:
        if not confirm_render:
            raise FamilyFilterError(
                "Review and authorize the exact Family render first"
            )
        if cut_profile not in ("lossless", "compatible"):
            raise FamilyFilterError("Choose lossless or compatible for the cut profile")
        if audio_mute_mode not in ("full", "stem"):
            raise FamilyFilterError("Choose full or stem for --audio-mute-mode")
        if surround_mode not in ("center-only", "full-mix"):
            raise FamilyFilterError(
                "Choose center-only or full-mix for --surround-mode"
            )
        revision, digest = load_record(revision_file, FamilyRevision)
        if revision_sha256 != digest:
            raise FamilyFilterError("The exact Family revision digest did not match")
        stem_options: StemAudioOptions | None = None
        if audio_mute_mode == "stem":
            from types import SimpleNamespace

            sep = (
                RemoteStemSeparator(separator_url)
                if separator_url
                else build_default_separator(SimpleNamespace())
            )
            stem_options = StemAudioOptions(
                mode="stem",
                surround_mode=(
                    "center_only" if surround_mode == "center-only" else "full_mix"
                ),
                fade_ms=audio_fade_ms,
                separator=sep,
                fallback_to_full_mute=True,
            )
        render_family_mkv(
            source,
            destination,
            revision,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            profile=cut_profile,
            confirm_render=confirm_render,
            timeout=timeout,
            stem_options=stem_options,
        )
    except (FamilyFilterError, OSError) as exc:
        _abort(exc)
        return
    typer.echo("Family MKV passed stream and decode verification in staging.")
