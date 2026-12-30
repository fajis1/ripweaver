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
from pathlib import Path, PurePosixPath
from uuid import uuid4

from loguru import logger

from mkv_episode_matcher.core.config_manager import get_config_manager
from mkv_episode_matcher.core.environment import load_environment_settings
from mkv_episode_matcher.disc.orchestration_store import OrchestrationStore
from mkv_episode_matcher.media.family_advisory import (
    MovieAdvisory,
    extract_angelfin_reference,
    extract_angelfin_work_ids,
    lookup_movie_advisory_angelfin,
    lookup_movie_advisory_dtdd,
    lookup_movie_advisory_gemini,
    merge_advisories,
    merge_intervals,
    parse_angelfin_and_timestamp_hints,
    sanitize_title_for_advisory,
    slug_to_title_year,
)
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
from mkv_episode_matcher.media.family_vision_scout import build_vision_scout
from mkv_episode_matcher.media.family_words import WordTimeline, WordTiming
from mkv_episode_matcher.media.ffprobe_runner import inspect_mkv, resolve_ffprobe_path
from mkv_episode_matcher.media.organizer import strip_jellyfin_version_suffix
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
_HASH_CACHE_LOCK = threading.Lock()
_HASH_CHUNK_BYTES = 8 * 1024 * 1024
_HASH_CACHE_MAX_ENTRIES = 200
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PREHASH_MAX_CPU_PCT = 65.0


def _cpu_busy_pct() -> float:
    """Return current system CPU usage (0..100) using psutil or Windows GetSystemTimes."""
    try:
        import psutil

        return float(psutil.cpu_percent(interval=0.1))
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            import time

            class _FileTime(ctypes.Structure):
                _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

            def _sample() -> tuple[int, int, int]:
                idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
                ok = ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
                )
                if not ok:
                    raise OSError("GetSystemTimes failed")
                return (
                    (idle.high << 32) | idle.low,
                    (kernel.high << 32) | kernel.low,
                    (user.high << 32) | user.low,
                )

            i1, k1, u1 = _sample()
            time.sleep(0.1)
            i2, k2, u2 = _sample()
            total = (k2 - k1) + (u2 - u1)
            idle_delta = i2 - i1
            if total <= 0:
                return 0.0
            return max(0.0, min(100.0, (1.0 - idle_delta / total) * 100.0))
        except Exception:
            return 0.0
    return 0.0


def _load_hash_cache(cache_path: Path) -> dict[str, dict[str, object]]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_hash_cache(cache_path: Path, entries: dict[str, dict[str, object]]) -> None:
    if len(entries) > _HASH_CACHE_MAX_ENTRIES:
        ordered = sorted(
            entries.items(),
            key=lambda kv: str(kv[1].get("updated_at", "")),
            reverse=True,
        )[:_HASH_CACHE_MAX_ENTRIES]
        entries = dict(ordered)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temp = cache_path.with_suffix(".partial.json")
    temp.write_text(json.dumps(entries), encoding="utf-8")
    temp.replace(cache_path)


def _lookup_cached_hash(source: Path, cache_path: Path | None) -> str | None:
    if cache_path is None:
        return None
    try:
        resolved = str(source.resolve())
        stat = source.stat()
    except OSError:
        return None
    with _HASH_CACHE_LOCK:
        entry = _load_hash_cache(cache_path).get(resolved)
    if not isinstance(entry, dict):
        return None
    digest = entry.get("sha256")
    if (
        entry.get("size") == stat.st_size
        and entry.get("mtime_ns") == stat.st_mtime_ns
        and isinstance(digest, str)
        and _SHA256_RE.fullmatch(digest)
    ):
        return digest
    return None


def _hash_file_cached(
    source: Path,
    cache_path: Path | None,
    stop: threading.Event,
    *,
    throttle_check: Callable[[], bool] | None = None,
) -> str:
    """Return a size/mtime-validated SHA-256 digest, reusing cache when unchanged."""
    cached = _lookup_cached_hash(source, cache_path)
    if cached is not None:
        return cached
    resolved = str(source.resolve())
    before = source.stat()
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(_HASH_CHUNK_BYTES), b""):
            if stop.is_set():
                raise FamilyFilterError("Family analysis stopped")
            if throttle_check is not None:
                while throttle_check():
                    if stop.wait(0.5):
                        raise FamilyFilterError("Family analysis stopped")
            digest.update(block)
    hex_digest = digest.hexdigest()
    after = source.stat()
    if cache_path is not None and (before.st_size, before.st_mtime_ns) == (
        after.st_size,
        after.st_mtime_ns,
    ):
        with _HASH_CACHE_LOCK:
            entries = _load_hash_cache(cache_path)
            entries[resolved] = {
                "size": after.st_size,
                "mtime_ns": after.st_mtime_ns,
                "sha256": hex_digest,
                "updated_at": _utc_now_iso(),
            }
            try:
                _save_hash_cache(cache_path, entries)
            except OSError:
                pass
    return hex_digest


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


def _contract_library_relative(item: QueuedPipelineItem) -> str | None:
    try:
        payload = json.loads(item.artifact.contract_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("library_relative")
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = raw.strip().replace("\\", "/")
    rel = PurePosixPath(normalized)
    if (
        rel.is_absolute()
        or ".." in rel.parts
        or rel.suffix.casefold() != ".mkv"
        or len(rel.parts) < 2
    ):
        return None
    return rel.as_posix()


def _display_label_for_item(item: QueuedPipelineItem) -> str:
    try:
        payload = json.loads(item.artifact.contract_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            title = payload.get("display_title")
            if isinstance(title, str) and title.strip():
                cleaned_title = strip_jellyfin_version_suffix(title.strip())
                return (cleaned_title or title.strip())[:120]
            rel = payload.get("library_relative")
            if isinstance(rel, str) and rel.strip():
                stem = Path(rel.replace("\\", "/")).stem
                cleaned_stem = strip_jellyfin_version_suffix(stem)
                return (cleaned_stem or stem)[:120]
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
    source: Path,
    output_root: Path,
    ffprobe: Path,
    stop: threading.Event,
    *,
    hash_cache_path: Path | None = None,
    active_hash_event: threading.Event | None = None,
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
    if active_hash_event is not None:
        active_hash_event.set()
    try:
        hex_digest = _hash_file_cached(source, hash_cache_path, stop)
    finally:
        if active_hash_event is not None:
            active_hash_event.clear()
    attempt = output_root / uuid4().hex
    attempt.mkdir(parents=True, exist_ok=False)
    return ScanInput(
        source,
        attempt,
        hex_digest,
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


def _maybe_lookup_angelfin(
    config,
    *,
    scene_hints: str | None,
    clean_title: str,
    release_year: int | None,
    imdb_id: str | None,
    tmdb_id: int | None,
    duration_ms: int | None,
    progress_callback: Callable[[str, float], None] | None,
) -> tuple[MovieAdvisory | None, str | None, int | None]:
    ref_filter_id, ref_slug = extract_angelfin_reference(scene_hints)
    stripped_hints = (scene_hints or "").strip()
    has_inline_json = stripped_hints.startswith(("{", "["))
    should_lookup = bool(ref_filter_id or ref_slug) or (
        bool(getattr(config, "family_angelfin_enabled", False))
        and not has_inline_json
        and bool(clean_title)
    )
    if not should_lookup:
        return None, imdb_id, tmdb_id
    query_title, query_year = (
        slug_to_title_year(ref_slug) if ref_slug else (clean_title, release_year)
    )
    if progress_callback is not None:
        progress_callback(
            "Looking up AngelFin community filter (title & year only)…",
            3.2,
        )
    try:
        af_adv, (af_imdb, af_tmdb) = lookup_movie_advisory_angelfin(
            query_title,
            query_year,
            filter_id=ref_filter_id,
            imdb_id=imdb_id,
            tmdb_id=tmdb_id,
            duration_ms=duration_ms,
        )
        return af_adv, imdb_id or af_imdb, tmdb_id or af_tmdb
    except Exception as exc:
        logger.warning("AngelFin lookup skipped safely: {}", type(exc).__name__)
        return None, imdb_id, tmdb_id


def _resolve_guided_advisory(
    config,
    *,
    effective_mode: str,
    scene_hints: str | None,
    display_title: str | None,
    duration_ms: int | None,
    progress_callback: Callable[[str, float], None] | None,
) -> tuple[tuple[str, ...], str | None, tuple[tuple[int, int], ...]]:
    direct_windows, manual_cues = parse_angelfin_and_timestamp_hints(
        scene_hints, duration_ms=duration_ms
    )
    if effective_mode != "guided_vision":
        return (), None, tuple(direct_windows)
    combined = MovieAdvisory(
        sex_nudity_severity="unknown",
        scene_cues=manual_cues,
        source=(
            "angelfin"
            if direct_windows and not manual_cues
            else (
                "combined"
                if direct_windows and manual_cues
                else ("manual_hints" if manual_cues else "none")
            )
        ),
    )
    clean_title, release_year = (
        sanitize_title_for_advisory(display_title) if display_title else ("", None)
    )
    imdb_id, tmdb_id = extract_angelfin_work_ids(scene_hints)
    af_adv, imdb_id, tmdb_id = _maybe_lookup_angelfin(
        config,
        scene_hints=scene_hints,
        clean_title=clean_title,
        release_year=release_year,
        imdb_id=imdb_id,
        tmdb_id=tmdb_id,
        duration_ms=duration_ms,
        progress_callback=progress_callback,
    )
    if af_adv is not None:
        combined = merge_advisories(combined, af_adv)
    if not clean_title and not (imdb_id or tmdb_id):
        merged_only = merge_intervals(
            list(direct_windows) + list(combined.direct_windows),
            max_end=duration_ms,
        )
        return combined.scene_cues, combined.sex_nudity_severity, tuple(merged_only)
    env = load_environment_settings()
    if (
        bool(getattr(config, "family_dtdd_enabled", False))
        and env.doesthedogdie_api_key
    ):
        if progress_callback is not None:
            progress_callback(
                "Checking DoesTheDogDie triggers (title & year only)…",
                3.5,
            )
        try:
            dtdd_adv = lookup_movie_advisory_dtdd(
                clean_title,
                release_year,
                api_key=env.doesthedogdie_api_key,
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                duration_ms=duration_ms,
            )
            combined = merge_advisories(combined, dtdd_adv)
        except Exception as exc:
            logger.warning(
                "DoesTheDogDie lookup skipped safely: {}", type(exc).__name__
            )
    gemini_key = env.gemini_primary_api_key or env.gemini_paid_api_key
    if (
        bool(getattr(config, "family_advisory_search_enabled", False))
        and gemini_key
        and clean_title
    ):
        if progress_callback is not None:
            progress_callback(
                "Looking up movie advisory cues (title & year only)…",
                4.0,
            )
        try:
            remote_adv = lookup_movie_advisory_gemini(
                clean_title,
                release_year,
                api_key=gemini_key,
                primary_model=str(getattr(config, "gemini_model", "gemini-2.5-flash")),
                fallback_models=tuple(getattr(config, "gemini_fallback_models", ())),
            )
            combined = merge_advisories(combined, remote_adv)
        except Exception as exc:
            logger.warning("Advisory lookup skipped safely: {}", type(exc).__name__)
    merged_windows = merge_intervals(
        list(direct_windows) + list(combined.direct_windows),
        max_end=duration_ms,
    )
    return combined.scene_cues, combined.sex_nudity_severity, tuple(merged_windows)


def run_builtin_analyzer(
    config,
    source: Path,
    output_root: Path,
    ffprobe: Path,
    stop: threading.Event,
    *,
    progress_callback: Callable[[str, float], None] | None = None,
    hash_cache_path: Path | None = None,
    active_hash_event: threading.Event | None = None,
    scan_mode: str | None = None,
    scene_hints: str | None = None,
    display_title: str | None = None,
) -> ScanInput:
    from shutil import which

    ffmpeg = config.ffmpeg_path or which("ffmpeg")
    if ffmpeg is None or not Path(ffmpeg).is_file():
        raise FamilyFilterError("Configure FFmpeg before the Family scan")
    if progress_callback is not None:
        progress_callback("Inspecting & hashing source MKV…", 2.0)
    scan = _prepare_input(
        source,
        output_root,
        ffprobe,
        stop,
        hash_cache_path=hash_cache_path,
        active_hash_event=active_hash_event,
    )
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
    effective_mode = (
        str(scan_mode or getattr(config, "family_scan_mode", "balanced") or "balanced")
        .strip()
        .lower()
    )
    remote_ollama = (
        getattr(config, "external_ollama_url", None) if external_enabled else None
    )
    vision_model = (
        getattr(config, "external_ollama_vision_model", None) or "qwen3-vl:8b-instruct"
        if remote_ollama
        else getattr(config, "family_vision_model", None) or "qwen3-vl:4b-instruct"
    )
    scene_cues, advisory_severity, direct_hint_windows = _resolve_guided_advisory(
        config,
        effective_mode=effective_mode,
        scene_hints=scene_hints,
        display_title=display_title,
        duration_ms=scan.duration_ms,
        progress_callback=progress_callback,
    )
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
        remote_ollama_url=remote_ollama,
        vision_model=str(vision_model),
        scan_mode=effective_mode,  # type: ignore[arg-type]
        coarse_step_seconds=int(getattr(config, "family_coarse_step_seconds", 12)),
        guided_window_pad_seconds=int(
            getattr(config, "family_guided_window_pad_seconds", 150)
        ),
        scene_cues=scene_cues,
        advisory_severity=advisory_severity,
        direct_hint_windows=direct_hint_windows,
        vision_scout=build_vision_scout(config),
        scout_step_seconds=int(getattr(config, "family_scout_step_seconds", 2)),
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
    completed_categories = (
        ("sexual_dialogue",)
        if effective_mode == "audio_only"
        else ("sexual_dialogue", "sexual_scene")
    )
    write_record(
        scan.evidence_path,
        FamilyEvidence(
            mode="family-filter-evidence",
            schema_version=1,
            source_sha256=scan.source_sha256,
            duration_ms=scan.duration_ms,
            audio_stream_index=scan.audio_index,
            completed_categories=completed_categories,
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
        self._active_hashing = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name="family-scan", daemon=True
        )
        self.prehash_thread = threading.Thread(
            target=self._run_prehash, name="family-prehash", daemon=True
        )

    def start(self) -> None:
        self.jobs.reconcile_family_scans()
        self.thread.start()
        self.prehash_thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=12)
        self.prehash_thread.join(timeout=12)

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

        hash_cache_path = (
            config.cache_dir.parent / "orchestration" / "family-hash-cache.json"
        )
        effective_mode, _ = self.jobs.resolve_family_scan_mode(
            job_id,
            item.media_id,
            default_mode=str(getattr(config, "family_scan_mode", "balanced")),
        )
        scan = run_builtin_analyzer(
            config,
            source,
            root,
            ffprobe,
            self.stop_event,
            progress_callback=_on_progress,
            hash_cache_path=hash_cache_path,
            active_hash_event=self._active_hashing,
            scan_mode=effective_mode,
            scene_hints=self.jobs.get_family_scene_hints(job_id, item.media_id),
            display_title=_display_label_for_item(item),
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
                library_relative=_contract_library_relative(item),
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
            vision_model = (
                getattr(config, "external_ollama_vision_model", None)
                or "qwen3-vl:8b-instruct"
                if remote_ollama
                else getattr(config, "family_vision_model", None)
                or "qwen3-vl:4b-instruct"
            )
            step = f"External/local vision model ({vision_model}) is unavailable"
            with LocalVision(base_url=remote_ollama, model=str(vision_model)) as vision:
                vision.check()
        except FamilyFilterError as exc:
            _set_worker_blocker(str(exc) or step)
            self.next_setup_check = monotonic() + 15
            return False
        _set_worker_blocker(None)
        return True

    def prehash_one(self, config) -> bool:
        """Pre-hash one queued Family movie in the background when CPU has headroom."""
        if (
            self.stop_event.is_set()
            or self.pipeline.is_paused()
            or not config.automatic_processing_enabled
            or not config.rip_output_root
            or self._active_hashing.is_set()
            or _cpu_busy_pct() >= PREHASH_MAX_CPU_PCT
        ):
            return False
        cache_path = (
            config.cache_dir.parent / "orchestration" / "family-hash-cache.json"
        )
        deletion_root = getattr(config, "deletion_staging_root", None)
        for _job_id, fingerprint, media_id in self.jobs.family_scan_candidates(
            default=config.automatic_family_scan
        ):
            if self.stop_event.is_set() or self._active_hashing.is_set():
                return False
            try:
                item = self.pipeline.get(media_id)
                if item.state == "discarded":
                    continue
                source = _verified_source(
                    self.pipeline,
                    item,
                    fingerprint,
                    config.rip_output_root,
                    deletion_staging_root=deletion_root,
                )
            except (OSError, FamilyFilterError, PipelineQueueError, ValueError):
                continue
            if _lookup_cached_hash(source, cache_path) is not None:
                continue
            try:
                _hash_file_cached(
                    source,
                    cache_path,
                    self.stop_event,
                    throttle_check=lambda: (
                        self._active_hashing.is_set()
                        or _cpu_busy_pct() >= PREHASH_MAX_CPU_PCT + 10.0
                    ),
                )
                return True
            except FamilyFilterError:
                return False
            except OSError:
                continue
        return False

    def _run_prehash(self) -> None:
        while not self.stop_event.wait(5):
            try:
                self.prehash_one(get_config_manager().load())
            except Exception as exc:
                logger.debug("Family pre-hash skipped safely: {}", type(exc).__name__)

    def _run(self) -> None:
        while not self.stop_event.wait(2):
            try:
                self.process_one(get_config_manager().load())
            except Exception as exc:
                logger.warning(
                    "Family scan scheduler could not run: {}", type(exc).__name__
                )
