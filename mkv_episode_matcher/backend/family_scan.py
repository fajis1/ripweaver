"""Local, bounded analysis handoff for verified movie features."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
from collections.abc import Iterable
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
from mkv_episode_matcher.media.ffprobe_runner import inspect_mkv, resolve_ffprobe_path
from mkv_episode_matcher.pipeline_queue import (
    PipelineArtifact,
    PipelineQueueError,
    PipelineQueueStore,
    QueuedPipelineItem,
    _validate_artifact,
)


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


def _verified_source(
    pipeline: PipelineQueueStore,
    item: QueuedPipelineItem,
    fingerprint: str,
    staging_root: Path,
) -> Path:
    identified = _read_artifact(item.artifact, "identify")
    rip = _read_artifact(pipeline.rip_artifact(item.media_id), "rip")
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


def _local_environment() -> dict[str, str]:
    allowed = {
        "systemroot",
        "windir",
        "path",
        "temp",
        "tmp",
        "tmpdir",
        "home",
        "userprofile",
        "localappdata",
        "appdata",
        "systemdrive",
        "programdata",
        "programfiles",
        "programfiles(x86)",
    }
    return {key: value for key, value in os.environ.items() if key.lower() in allowed}


def run_local_analyzer(
    executable: Path,
    source: Path,
    output_root: Path,
    ffprobe: Path,
    stop: threading.Event,
) -> None:
    """Run the owner-selected analyzer with a fixed, file-based protocol."""
    executable = executable.resolve(strict=True)
    if not executable.is_file() or (
        os.name == "nt" and executable.suffix.lower() != ".exe"
    ):
        raise FamilyFilterError("Configure a local Family analyzer executable")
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
    evidence_path = attempt / "evidence.json"
    duration = round(inspected.duration_seconds * 1000)
    command = [
        str(executable),
        "--source",
        str(source),
        "--evidence-out",
        str(evidence_path),
        "--source-sha256",
        digest.hexdigest(),
        "--duration-ms",
        str(duration),
        "--audio-stream-index",
        str(track.index),
    ]
    _run_analyzer_process(command, attempt, stop)
    current = source.stat()
    if evidence_path.is_symlink() or not evidence_path.is_file():
        raise FamilyFilterError("The analyzer did not produce a new evidence file")
    evidence, _ = load_record(evidence_path, FamilyEvidence)
    if (
        (stat.st_size, stat.st_mtime_ns) != (current.st_size, current.st_mtime_ns)
        or evidence.source_sha256 != digest.hexdigest()
        or evidence.duration_ms != duration
        or evidence.audio_stream_index != track.index
    ):
        raise FamilyFilterError("Results do not match the analyzed edition and track")
    revision = FamilyRevision(evidence=evidence)
    build_edits(revision)
    write_record(attempt / "family-revision.json", revision)


def _run_analyzer_process(
    command: list[str], attempt: Path, stop: threading.Event
) -> None:
    if stop.is_set():
        raise FamilyFilterError("Family analysis stopped")
    with subprocess.Popen(
        command,
        cwd=attempt,
        env=_local_environment(),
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
        if (
            not config.automatic_processing_enabled
            or not config.family_analyzer_path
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

    def _try_item(self, config, job_id: str, fingerprint: str, media_id: str) -> bool:
        try:
            item = self.pipeline.get(media_id)
        except PipelineQueueError:
            self.jobs.settle_family_scan(job_id, media_id, "skipped")
            return False
        if item.stage != "transcode" or item.state not in {"queued", "review_required"}:
            if item.stage == "organize" or item.state == "completed":
                self.jobs.settle_family_scan(job_id, media_id, "skipped")
            return False
        try:
            identified = _read_artifact(item.artifact, "identify")
        except (OSError, FamilyFilterError, PipelineQueueError, ValueError):
            self.jobs.settle_family_scan(job_id, media_id, "failed")
            return False
        if identified.get("family_main_feature") is not True:
            self.jobs.settle_family_scan(job_id, media_id, "skipped")
            return False
        if not self.jobs.claim_family_scan(
            job_id, media_id, default=config.automatic_family_scan
        ):
            return False
        try:
            source = _verified_source(
                self.pipeline, item, fingerprint, config.rip_output_root
            )
            root = (
                config.cache_dir.parent
                / "orchestration"
                / "family-scans"
                / job_id
                / media_id
            ).resolve()
            if root.is_relative_to(config.rip_output_root.resolve()):
                raise FamilyFilterError("Family evidence must be outside the media staging root")
            self.analyzer(
                config.family_analyzer_path,
                source,
                root,
                resolve_ffprobe_path(config.ffprobe_path),
                self.stop_event,
            )
        except Exception as exc:
            logger.warning("Family scan failed: {}", type(exc).__name__)
            self.jobs.settle_family_scan(job_id, media_id, "failed")
        else:
            self.jobs.settle_family_scan(job_id, media_id, "ready")
        return True

    def _run(self) -> None:
        while not self.stop_event.wait(2):
            try:
                self.process_one(get_config_manager().load())
            except Exception as exc:
                logger.warning(
                    "Family scan scheduler could not run: {}", type(exc).__name__
                )
