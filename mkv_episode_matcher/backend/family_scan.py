"""Local, bounded analysis handoff for verified movie features."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from loguru import logger

from mkv_episode_matcher.core.config_manager import get_config_manager
from mkv_episode_matcher.disc.orchestration_store import OrchestrationStore
from mkv_episode_matcher.media.family_filter import (
    FamilyEvidence,
    FamilyFilterError,
    FamilyRevision,
    build_edits,
    load_record,
    write_record,
)
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    TimedWord,
    timing_command,
)
from mkv_episode_matcher.media.family_render import _probe, _tracks
from mkv_episode_matcher.media.family_setup import (
    check_timing_runtime,
    tool_environment,
)
from mkv_episode_matcher.media.family_vision import LocalVision
from mkv_episode_matcher.media.family_words import WordTimeline, WordTiming
from mkv_episode_matcher.media.ffprobe_runner import inspect_mkv, resolve_ffprobe_path
from mkv_episode_matcher.pipeline_queue import (
    PipelineArtifact,
    PipelineQueueError,
    PipelineQueueStore,
    QueuedPipelineItem,
    _validate_artifact,
)

_SCAN_PROGRESS_LOCK = threading.Lock()
_SCAN_PROGRESS: dict[tuple[str, str], dict[str, object]] = {}
_WORKER_BLOCKER: dict[str, str | None] = {"reason": None}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_family_scan_progress(job_id: str, media_id: str) -> dict[str, object] | None:
    with _SCAN_PROGRESS_LOCK:
        row = _SCAN_PROGRESS.get((job_id, media_id))
        return dict(row) if row is not None else None


def clear_family_scan_progress(job_id: str, media_id: str) -> None:
    with _SCAN_PROGRESS_LOCK:
        _SCAN_PROGRESS.pop((job_id, media_id), None)


def get_family_scan_worker_blocker() -> str | None:
    with _SCAN_PROGRESS_LOCK:
        return _WORKER_BLOCKER["reason"]


def _set_scan_progress(
    job_id: str,
    media_id: str,
    *,
    stage: str,
    progress_pct: float | None = None,
    error: str | None = None,
    started_at: str | None = None,
) -> None:
    now = _utc_now_iso()
    with _SCAN_PROGRESS_LOCK:
        prev = _SCAN_PROGRESS.get((job_id, media_id), {})
        _SCAN_PROGRESS[(job_id, media_id)] = {
            "stage": stage,
            "progress_pct": (
                round(min(100.0, max(0.0, float(progress_pct))), 1)
                if progress_pct is not None
                else prev.get("progress_pct", 0.0)
            ),
            "started_at": started_at or prev.get("started_at") or now,
            "updated_at": now,
            "error": error,
        }


def _set_worker_blocker(reason: str | None) -> None:
    with _SCAN_PROGRESS_LOCK:
        _WORKER_BLOCKER["reason"] = reason


def _build_word_timeline(scan: ScanInput, words: list[TimedWord]) -> WordTimeline:
    max_sec = scan.duration_ms / 1000.0
    cursor = 0.0
    built: list[WordTiming] = []
    for word in words:
        text = word.text.strip()[:512]
        if not text:
            continue
        start = max(cursor, min(max_sec, word.start_ms / 1000.0))
        end = max(start, min(max_sec, word.end_ms / 1000.0))
        cursor = start
        nyra = {"start": start, "end": end} if word.aligned and start < end else None
        built.append(WordTiming(text=text, start=start, end=end, nyraTiming=nyra))
        if len(built) >= 100_000:
            break
    return WordTimeline(
        mode="family-filter-words",
        schema_version=1,
        source_sha256=scan.source_sha256,
        duration_ms=scan.duration_ms,
        audio_stream_index=scan.audio_index,
        words=tuple(built),
    )


def _display_label_for_item(item: QueuedPipelineItem) -> str:
    try:
        payload = json.loads(item.artifact.contract_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            title = payload.get("display_title")
            if isinstance(title, str) and title.strip():
                return title.strip()[:120]
            rel = payload.get("library_relative")
            if isinstance(rel, str) and rel.strip():
                return Path(rel.replace("\\", "/")).stem[:120]
    except (OSError, ValueError):
        pass
    cleaned = re.sub(r"-[0-9a-f]{16}-title-\d+$", "", item.media_id)
    cleaned = re.sub(r"--disc-\d+$", "", cleaned)
    cleaned = re.sub(r"[-_]+", " ", cleaned).strip()
    return cleaned[:120] or item.media_id[:120]


def _read_artifact(artifact: PipelineArtifact, stage: str) -> dict:
    _validate_artifact(artifact, stage)
    payload = json.loads(artifact.contract_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise FamilyFilterError("Invalid Family source contract")
    return payload


def register_scan_handoff(
    jobs: OrchestrationStore,
    pipeline: PipelineQueueStore,
    job_id: str,
    items: Iterable[QueuedPipelineItem],
) -> None:
    inputs = []
    for item in items:
        try:
            rip = _read_artifact(pipeline.rip_artifact(item.media_id), "rip")
        except (OSError, FamilyFilterError, PipelineQueueError, ValueError) as exc:
            logger.warning(
                "Could not bind a verified title for Family analysis: {}",
                type(exc).__name__,
            )
            continue
        fingerprint = rip.get("disc_fingerprint")
        if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{16}", fingerprint):
            inputs.append((fingerprint, item.media_id))
    jobs.register_family_scan_inputs(job_id, tuple(inputs))


def _resolve_organized_source(
    pipeline: PipelineQueueStore,
    item: QueuedPipelineItem,
    fingerprint: str,
    staging_root: Path,
    deletion_staging_root: Path | None = None,
) -> Path:
    rip = _read_artifact(pipeline.rip_artifact(item.media_id), "rip")
    if (
        rip.get("mode") != "verified-rip-contract"
        or rip.get("disc_fingerprint") != fingerprint
        or rip.get("media_id") != item.media_id
    ):
        raise FamilyFilterError("The verified main feature binding changed")
    # Check 1: untouched original MKV still sitting in rip staging root.
    rip_raw = rip.get("source_path")
    rip_size = rip.get("source_size_bytes")
    if isinstance(rip_raw, str) and isinstance(rip_size, int):
        try:
            candidate = Path(rip_raw).resolve(strict=True)
            if (
                candidate.is_relative_to(staging_root.resolve(strict=True))
                and candidate.suffix.lower() == ".mkv"
                and candidate.is_file()
                and candidate.stat().st_size == rip_size
            ):
                return candidate
        except OSError:
            pass
    # Check 2: untouched original MKV archived into deletion staging root.
    organized = _read_artifact(item.artifact, item.artifact.stage)
    if organized.get("mode") != "organized-media-contract":
        raise FamilyFilterError("The retained original movie is unavailable")
    archived_raw = organized.get("archived_source_path")
    archived_size = organized.get("archived_source_size_bytes")
    if (
        deletion_staging_root is None
        or not isinstance(archived_raw, str)
        or not isinstance(archived_size, int)
    ):
        raise FamilyFilterError("The retained original movie is unavailable")
    source = Path(archived_raw).resolve(strict=True)
    if (
        not source.is_relative_to(deletion_staging_root.resolve(strict=True))
        or source.suffix.lower() != ".mkv"
        or not source.is_file()
        or source.stat().st_size != archived_size
    ):
        raise FamilyFilterError("The retained original MKV is unavailable or changed")
    return source


def _verified_source(
    pipeline: PipelineQueueStore,
    item: QueuedPipelineItem,
    fingerprint: str,
    staging_root: Path,
    *,
    deletion_staging_root: Path | None = None,
) -> Path:
    if item.stage == "organize" and item.state == "completed":
        return _resolve_organized_source(
            pipeline,
            item,
            fingerprint,
            staging_root,
            deletion_staging_root,
        )
    rip = _read_artifact(pipeline.rip_artifact(item.media_id), "rip")
    identified = _read_artifact(item.artifact, "identify")
    if (
        rip.get("mode") != "verified-rip-contract"
        or identified.get("mode") != "identified-episode-contract"
        or identified.get("family_main_feature") is not True
        or rip.get("disc_fingerprint") != fingerprint
        or rip.get("media_id") != item.media_id
        or identified.get("source_path") != rip.get("source_path")
    ):
        raise FamilyFilterError("The verified main feature binding changed")
    source = Path(rip["source_path"]).resolve(strict=True)
    if (
        not source.is_relative_to(staging_root.resolve(strict=True))
        or source.suffix.lower() != ".mkv"
        or not source.is_file()
        or source.stat().st_size != rip.get("source_size_bytes")
    ):
        raise FamilyFilterError("The original staged MKV is unavailable or changed")
    return source


@dataclass(frozen=True)
class ScanInput:
    source: Path
    attempt: Path
    source_sha256: str
    duration_ms: int
    audio_index: int
    size: int
    mtime_ns: int

    @property
    def evidence_path(self) -> Path:
        return self.attempt / "evidence.json"


def _prepare_input(
    source: Path, output_root: Path, ffprobe: Path, stop: threading.Event
) -> ScanInput:
    inspected = inspect_mkv(ffprobe, source).media
    tracks = [
        track
        for track in inspected.audio_streams
        if not track.is_commentary
        and not re.search(r"descript|visually impaired", track.title or "", re.I)
    ]
    defaults = [track for track in tracks if track.is_default]
    if len(defaults or tracks) != 1:
        raise FamilyFilterError("The original needs one unambiguous dialogue track")
    track = (defaults or tracks)[0]
    stat = source.stat()
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            if stop.is_set():
                raise FamilyFilterError("Family analysis stopped")
            digest.update(block)
    attempt = output_root / uuid4().hex
    attempt.mkdir(parents=True, exist_ok=False)
    return ScanInput(
        source,
        attempt,
        digest.hexdigest(),
        round(inspected.duration_seconds * 1000),
        track.index,
        stat.st_size,
        stat.st_mtime_ns,
    )


def run_local_analyzer(
    executable: Path,
    source: Path,
    output_root: Path,
    ffprobe: Path,
    stop: threading.Event,
) -> None:
    """Run an optional owner-selected custom analyzer."""
    executable = executable.resolve(strict=True)
    if not executable.is_file() or (
        os.name == "nt" and executable.suffix.lower() != ".exe"
    ):
        raise FamilyFilterError("Configure a local Family analyzer executable")
    scan = _prepare_input(source, output_root, ffprobe, stop)
    command = [
        str(executable),
        "--source",
        str(source),
        "--evidence-out",
        str(scan.evidence_path),
        "--source-sha256",
        scan.source_sha256,
        "--duration-ms",
        str(scan.duration_ms),
        "--audio-stream-index",
        str(scan.audio_index),
    ]
    _run_analyzer_process(command, scan.attempt, stop)
    _finish_analysis(scan)


def _resolve_fallback_timing_runtime(config) -> tuple[Path | None, Path | None]:
    """Return configured timing runtime or auto-detected local ReScript fallback."""
    py_raw = getattr(config, "family_timing_python", None)
    snap_raw = getattr(config, "family_crisper_snapshot", None)
    if py_raw:
        return Path(py_raw), Path(snap_raw) if snap_raw else None
    if not getattr(config, "external_ai_fallback_local", True):
        return None, None
    from mkv_episode_matcher.media.family_setup import detected_timing_tools

    for tool in detected_timing_tools():
        try:
            candidate_py = Path(tool["python"])
            candidate_snap = Path(tool["snapshot"]) if tool.get("snapshot") else None
            check_timing_runtime(candidate_py, candidate_snap)
            return candidate_py, candidate_snap
        except (FamilyFilterError, KeyError, OSError, TypeError):
            continue
    return None, None


def run_builtin_analyzer(
    config,
    source: Path,
    output_root: Path,
    ffprobe: Path,
    stop: threading.Event,
    *,
    progress_callback: Callable[[str, float], None] | None = None,
) -> ScanInput:
    from shutil import which

    ffmpeg = config.ffmpeg_path or which("ffmpeg")
    if ffmpeg is None or not Path(ffmpeg).is_file():
        raise FamilyFilterError("Configure FFmpeg before the Family scan")
    if progress_callback is not None:
        progress_callback("Inspecting & hashing source MKV…", 2.0)
    scan = _prepare_input(source, output_root, ffprobe, stop)
    probe = _probe(ffprobe, source)
    video, audio = _tracks(probe, scan.audio_index)
    language = str(audio.get("tags", {}).get("language", "und")).casefold()
    if language not in {"eng", "en", "und"} or audio.get("disposition", {}).get(
        "visual_impaired"
    ):
        raise FamilyFilterError(
            "The built-in Family scan requires an English dialogue track"
        )
    try:
        if any(
            float(row["start_time"]) != 0 for row in (probe["format"], video, audio)
        ):
            raise FamilyFilterError(
                "Family filtering requires a zero-start source timeline"
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise FamilyFilterError("Missing source timeline metadata") from exc
    external_enabled = bool(getattr(config, "external_ai_enabled", False))
    timing_python, snapshot = _resolve_fallback_timing_runtime(config)
    worker = LocalMovieAnalysis(
        ffmpeg=Path(ffmpeg).resolve(),
        timing_python=timing_python,
        snapshot=snapshot,
        environment=tool_environment(),
        stop=stop,
        remote_asr_url=(
            getattr(config, "external_asr_url", None) if external_enabled else None
        ),
        remote_asr_model=(
            getattr(config, "external_asr_family_model", None)
            or "crisperwhisper-2-small"
        ),
        remote_align_enabled=bool(getattr(config, "external_asr_align_enabled", True)),
        fallback_local=bool(getattr(config, "external_ai_fallback_local", True)),
        remote_ollama_url=(
            getattr(config, "external_ollama_url", None) if external_enabled else None
        ),
    )
    checkpoint_root = (
        output_root / f"checkpoints-{scan.source_sha256[:16]}-{scan.audio_index}"
    )
    collected_words: list[TimedWord] = []
    findings = worker.scan(
        source,
        scan.attempt,
        duration=scan.duration_ms,
        audio_index=scan.audio_index,
        video_index=video["index"],
        progress_callback=progress_callback,
        words_out=collected_words,
        checkpoint_root=checkpoint_root,
    )
    if progress_callback is not None:
        progress_callback("Saving word timeline & evidence…", 97.0)
    write_record(
        scan.attempt / "words.json",
        _build_word_timeline(scan, collected_words),
        compact=True,
    )
    write_record(
        scan.evidence_path,
        FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256=scan.source_sha256,
            duration_ms=scan.duration_ms,
            audio_stream_index=scan.audio_index,
            completed_categories=("sexual_dialogue", "sexual_scene"),
            findings=findings,
        ),
    )
    _finish_analysis(scan)
    import shutil

    shutil.rmtree(checkpoint_root, ignore_errors=True)
    return scan


def _finish_analysis(scan: ScanInput) -> None:
    current = scan.source.stat()
    evidence_path = scan.evidence_path
    if evidence_path.is_symlink() or not evidence_path.is_file():
        raise FamilyFilterError("The analyzer did not produce a new evidence file")
    evidence, _ = load_record(evidence_path, FamilyEvidence)
    if (
        (scan.size, scan.mtime_ns) != (current.st_size, current.st_mtime_ns)
        or evidence.source_sha256 != scan.source_sha256
        or evidence.duration_ms != scan.duration_ms
        or evidence.audio_stream_index != scan.audio_index
    ):
        raise FamilyFilterError("Results do not match the analyzed edition and track")
    revision = FamilyRevision(evidence=evidence)
    build_edits(revision)
    write_record(scan.attempt / "family-revision.json", revision)


def _run_analyzer_process(
    command: list[str], attempt: Path, stop: threading.Event
) -> None:
    if stop.is_set():
        raise FamilyFilterError("Family analysis stopped")
    with subprocess.Popen(
        command,
        cwd=attempt,
        env=tool_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as child:
        for _ in range(21_600):
            if child.poll() is not None:
                break
            if stop.wait(1):
                break
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
            raise FamilyFilterError("Family analyzer stopped or timed out")
        if child.returncode != 0:
            raise FamilyFilterError("Family analyzer failed")


class FamilyScanWorker:
    def __init__(
        self,
        jobs: OrchestrationStore,
        pipeline: PipelineQueueStore,
        *,
        analyzer=run_local_analyzer,
    ):
        self.jobs = jobs
        self.pipeline = pipeline
        self.analyzer = analyzer
        self.next_setup_check = 0.0
        self.timing_setup: tuple[Path, Path | None] | None = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name="family-scan", daemon=True
        )

    def start(self) -> None:
        self.jobs.reconcile_family_scans()
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=12)

    def process_one(self, config) -> bool:
        has_remote_asr = bool(
            getattr(config, "external_ai_enabled", False)
            and getattr(config, "external_asr_url", None)
        )
        if (
            not config.automatic_processing_enabled
            or not (
                config.family_analyzer_path
                or getattr(config, "family_timing_python", None)
                or has_remote_asr
            )
            or not config.rip_output_root
            or self.pipeline.is_paused()
            or self.stop_event.is_set()
        ):
            return False
        for job_id, fingerprint, media_id in self.jobs.family_scan_candidates(
            default=config.automatic_family_scan
        ):
            if self._try_item(config, job_id, fingerprint, media_id):
                return True
        return False

    def _try_item(self, config, job_id: str, fingerprint: str, media_id: str) -> bool:  # noqa: C901
        try:
            item = self.pipeline.get(media_id)
        except PipelineQueueError:
            self.jobs.settle_family_scan(job_id, media_id, "skipped")
            return False
        if item.state == "discarded":
            self.jobs.settle_family_scan(job_id, media_id, "skipped")
            return False
        is_retained_archive = False
        if item.stage == "organize" and item.state == "completed":
            try:
                _resolve_organized_source(
                    self.pipeline,
                    item,
                    fingerprint,
                    config.rip_output_root,
                    getattr(config, "deletion_staging_root", None),
                )
                is_retained_archive = True
            except (OSError, FamilyFilterError, PipelineQueueError, ValueError):
                self.jobs.settle_family_scan(job_id, media_id, "skipped")
                return False
        elif item.stage != "transcode" or item.state not in {
            "queued",
            "review_required",
        }:
            return False
        if not is_retained_archive:
            try:
                identified = _read_artifact(item.artifact, "identify")
            except (OSError, FamilyFilterError, PipelineQueueError, ValueError):
                self.jobs.settle_family_scan(job_id, media_id, "failed")
                return False
            if identified.get("family_main_feature") is not True:
                self.jobs.settle_family_scan(job_id, media_id, "skipped")
                return False
        if not config.family_analyzer_path and not self._builtin_available(config):
            return False
        if not self.jobs.claim_family_scan(
            job_id, media_id, default=config.automatic_family_scan
        ):
            return False
        started_at = _utc_now_iso()
        _set_scan_progress(
            job_id,
            media_id,
            stage="Starting Family scan…",
            progress_pct=0.0,
            error=None,
            started_at=started_at,
        )
        try:
            self._scan_item(config, item, job_id, fingerprint)
        except Exception as exc:
            error_label = (
                str(exc) if isinstance(exc, FamilyFilterError) else type(exc).__name__
            )
            logger.warning(
                "Family scan failed: {} ({})", type(exc).__name__, error_label
            )
            _set_scan_progress(
                job_id,
                media_id,
                stage="Failed",
                error=error_label,
                started_at=started_at,
            )
            self.jobs.settle_family_scan(job_id, media_id, "failed")
        else:
            _set_scan_progress(
                job_id,
                media_id,
                stage="Ready for review",
                progress_pct=100.0,
                error=None,
                started_at=started_at,
            )
            self.jobs.settle_family_scan(job_id, media_id, "ready")
        return True

    def _scan_item(
        self, config, item: QueuedPipelineItem, job_id: str, fingerprint: str
    ) -> None:
        source = _verified_source(
            self.pipeline,
            item,
            fingerprint,
            config.rip_output_root,
            deletion_staging_root=getattr(config, "deletion_staging_root", None),
        )
        root = (
            config.cache_dir.parent
            / "orchestration"
            / "family-scans"
            / job_id
            / item.media_id
        ).resolve()
        if root.is_relative_to(config.rip_output_root.resolve()):
            raise FamilyFilterError(
                "Family evidence must be outside the media staging root"
            )
        ffprobe = resolve_ffprobe_path(config.ffprobe_path)
        if config.family_analyzer_path:
            self.analyzer(
                config.family_analyzer_path, source, root, ffprobe, self.stop_event
            )
            return

        def _on_progress(stage: str, pct: float) -> None:
            _set_scan_progress(job_id, item.media_id, stage=stage, progress_pct=pct)

        scan = run_builtin_analyzer(
            config,
            source,
            root,
            ffprobe,
            self.stop_event,
            progress_callback=_on_progress,
        )
        self._register_review_session(item, fingerprint, source, scan, ffprobe)

    @staticmethod
    def _register_review_session(
        item: QueuedPipelineItem,
        fingerprint: str,
        source: Path,
        scan: ScanInput,
        ffprobe: Path,
    ) -> None:
        words_path = scan.attempt / "words.json"
        if not words_path.is_file() or not scan.evidence_path.is_file():
            return
        try:
            from mkv_episode_matcher.backend.family_review_store import (
                FamilyReviewStore,
            )

            review_store = FamilyReviewStore()
            title_match = re.search(r"-title-(\d+)$", item.media_id)
            title_index = int(title_match.group(1)) if title_match else None
            if review_store.find_session_for_binding(
                disc_fingerprint=fingerprint,
                title_index=title_index,
                source_path=source,
            ):
                return
            review_store.open_local_session(
                label=_display_label_for_item(item),
                words_path=words_path,
                evidence_path=scan.evidence_path,
                source_path=source,
                ffprobe=ffprobe,
                disc_fingerprint=fingerprint,
                title_index=title_index,
            )
        except Exception as exc:
            logger.warning(
                "Could not auto-register Family review session: {}",
                type(exc).__name__,
            )

    def _builtin_available(self, config) -> bool:
        from time import monotonic

        if monotonic() < self.next_setup_check:
            return False
        step = "Family timing runtime is not configured"
        try:
            external_enabled = bool(getattr(config, "external_ai_enabled", False))
            remote_asr = (
                getattr(config, "external_asr_url", None) if external_enabled else None
            )
            remote_ollama = (
                getattr(config, "external_ollama_url", None)
                if external_enabled
                else None
            )
            if remote_asr:
                step = "External ASR server is unreachable"
                from mkv_episode_matcher.core.external_ai import (
                    probe_external_asr_server,
                )

                probe = probe_external_asr_server(remote_asr)
                if not probe.get("reachable"):
                    raise FamilyFilterError(step)
            else:
                timing_command(
                    config.family_timing_python, config.family_crisper_snapshot
                )
                identity = config.family_timing_python, config.family_crisper_snapshot
                if identity != self.timing_setup:
                    check_timing_runtime(*identity)
                    self.timing_setup = identity
            step = "External/local vision server (Ollama) is unavailable"
            with LocalVision(base_url=remote_ollama) as vision:
                vision.check()
        except FamilyFilterError as exc:
            _set_worker_blocker(str(exc) or step)
            self.next_setup_check = monotonic() + 15
            return False
        _set_worker_blocker(None)
        return True

    def _run(self) -> None:
        while not self.stop_event.wait(2):
            try:
                self.process_one(get_config_manager().load())
            except Exception as exc:
                logger.warning(
                    "Family scan scheduler could not run: {}", type(exc).__name__
                )
