"""Private session registry, immutable revisions, and FFmpeg clip previews."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import shutil
import subprocess
import threading
from array import array
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from mkv_episode_matcher.core.config_manager import get_config_manager
from mkv_episode_matcher.disc.family_plan_catalogue import (
    FamilyPlanError,
    build_family_plan_payload,
    extract_disc_binding_from_source_path,
    revision_from_family_plan,
)
from mkv_episode_matcher.media.family_filter import (
    MAX_JSON_BYTES,
    Category,
    Edit,
    FamilyEvidence,
    FamilyFilterError,
    FamilyRevision,
    Finding,
    Override,
    SkipTransition,
    Span,
    effective_edits,
    finding_edits,
    load_record,
    write_record,
)
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    TimedWord,
)
from mkv_episode_matcher.media.family_render import (
    RenderPipelineMode,
    _probe,
    build_transition_skip_graph,
    render_family_mkv,
    render_family_with_profile,
    resolve_skip_junctions,
)
from mkv_episode_matcher.media.family_setup import tool_environment
from mkv_episode_matcher.media.family_words import WordTimeline, WordTiming
from mkv_episode_matcher.media.handbrake import (
    HandBrakeProfile,
    _bitrate_for_profile,
    _bitrate_for_source_height,
    _quality_for_profile,
    _quality_for_source_height,
)
from mkv_episode_matcher.media.organizer import (
    OrganizationPlanError,
    sanitize_media_component,
    strip_jellyfin_version_suffix,
)

MAX_PREVIEW_MS = 45_000
_SESSION_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_RENDER_LOCK = threading.Lock()
_RENDER_JOBS: dict[str, dict] = {}
_TRANSCRIBE_LOCK = threading.Lock()
_TRANSCRIBE_JOBS: dict[str, dict] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_root() -> Path:
    return get_config_manager().config_path.parent / "orchestration"


def _fmt_sec(ms: int) -> str:
    return f"{ms / 1000:.3f}"


def _finding_modality(category: Category) -> Literal["video", "audio"]:
    return "video" if category == "sexual_scene" else "audio"


def _resolution_tier(height: int | None) -> str:
    if height is None:
        return "general"
    if height <= 576:
        return "480p"
    if height <= 720:
        return "720p"
    if height <= 1080:
        return "1080p"
    return "2160p"


def _default_handbrake_profile_id(config, tier: str, profile_ids: list[str]) -> str:
    candidates: list[str | None] = []
    if tier != "general":
        candidates.append(getattr(config, f"default_handbrake_profile_{tier}", None))
    candidates.extend([getattr(config, "default_handbrake_profile", None), "balanced"])
    for candidate in candidates:
        if candidate and candidate in profile_ids:
            return candidate
    return profile_ids[0]


def _effective_quality(profile: HandBrakeProfile, height: int | None) -> float:
    if profile.resolution_policy == "source":
        return _quality_for_source_height(profile, height)
    return _quality_for_profile(profile)


def _effective_bitrate(profile: HandBrakeProfile, height: int | None) -> int:
    if profile.resolution_policy == "source":
        return _bitrate_for_source_height(profile, height)
    return _bitrate_for_profile(profile)


def _probe_video_shape(ffprobe: Path | None, source_raw: str | None) -> tuple:
    if ffprobe is None or not source_raw or not Path(source_raw).is_file():
        return None, None
    try:
        payload = _probe(ffprobe, Path(source_raw))
        video = next(
            row
            for row in payload["streams"]
            if row.get("codec_type") == "video"
            and not row.get("disposition", {}).get("attached_pic")
        )
        return int(video["height"]), video.get("field_order")
    except (FamilyFilterError, KeyError, StopIteration, TypeError, ValueError):
        return None, None


_PAREN_YEAR_RE = re.compile(r"\(((?:18[89]\d|19\d{2}|20\d{2}))\)")
_TRAILING_PAREN_YEAR_RE = re.compile(r"\s*\(((?:18[89]\d|19\d{2}|20\d{2}))\)\s*$")
_TRAILING_BARE_YEAR_RE = re.compile(r"(?:^|\s)((?:19\d{2}|20[0-3]\d))$")
_TRAILING_DIMENSION_RE = re.compile(
    r"(?i)(?:\s*-\s*|\s+)(?:widescreen\s+)?(?:\d{3,4}x\d{3,4}|x\d{3,4}|\d{3,4}[pi])$"
)
_TRAILING_PART_RE = re.compile(r"(?i)\s+-\s+(?:pt|part|cd|disc)\s*\d+$")
_PROVIDER_TAG_RE = re.compile(r"\s*(?:\[[^\]]+\]|\{[^}]+\})\s*$")
_EPISODE_IN_TEXT_RE = re.compile(r"(?i)(?<![A-Z0-9])(S(\d{2})E(\d{2,3}))(?!\d)")
_EPISODE_CODE = re.compile(r"^S\d{2}E\d{2,3}$")


def _safe_library_relative(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    rel = PurePosixPath(raw.strip().replace("\\", "/"))
    if (
        rel.is_absolute()
        or ".." in rel.parts
        or rel.suffix.casefold() != ".mkv"
        or len(rel.parts) < 2
    ):
        return None
    return rel.as_posix()


def _clean_movie_base(raw: str, *, strip_pilot: bool) -> str:
    cleaned = raw.strip()
    if strip_pilot:
        cleaned = re.sub(r"\s*\(copy\)\s*$", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bpilot\b", "", cleaned, flags=re.IGNORECASE)
    while cleaned:
        updated = strip_jellyfin_version_suffix(cleaned)
        for pattern in (_PROVIDER_TAG_RE, _TRAILING_DIMENSION_RE, _TRAILING_PART_RE):
            candidate = pattern.sub("", updated).strip()
            if candidate:
                updated = candidate
        updated = re.sub(r"\(\s*\)", "", updated)
        updated = re.sub(r"\s+", " ", updated).strip(" -_")
        if not updated or updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _folder_match_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _parse_existing_movie_folder_name(name: str) -> tuple[str, str]:
    cleaned = name.strip()
    while cleaned:
        stripped = _PROVIDER_TAG_RE.sub("", cleaned).strip()
        if not stripped or stripped == cleaned:
            break
        cleaned = stripped
    year = ""
    match = _TRAILING_PAREN_YEAR_RE.search(cleaned)
    if match:
        prefix = cleaned[: match.start()].strip(" -_")
        if prefix:
            year = match.group(1)
            cleaned = prefix
    return cleaned, year


def _pick_movie_folder_candidate(
    candidates: list[tuple[str, str, str]], title: str, year: str
) -> tuple[str, str, str] | None:
    if not candidates:
        return None
    if year:
        year_matches = [item for item in candidates if item[2] == year]
        if len(year_matches) == 1:
            return year_matches[0]
        if len(year_matches) > 1:
            expected_name = f"{title} ({year})".casefold()
            exact = [
                item for item in year_matches if item[0].casefold() == expected_name
            ]
            return exact[0] if len(exact) == 1 else None
        return None
    yearless = [item for item in candidates if item[2] == ""]
    if yearless:
        exact = [item for item in yearless if item[0].casefold() == title.casefold()]
        if len(exact) == 1:
            return exact[0]
        return yearless[0] if len(yearless) == 1 else None
    return candidates[0] if len(candidates) == 1 else None


def _find_existing_movie_folder(
    movie_root: Path, title: str, year: str
) -> tuple[str, str, str] | None:
    target_key = _folder_match_key(title)
    if not movie_root.is_dir() or not target_key:
        return None
    try:
        entries = list(movie_root.iterdir())
    except OSError:
        return None
    candidates: list[tuple[str, str, str]] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        dir_title, dir_year = _parse_existing_movie_folder_name(entry.name)
        if _folder_match_key(dir_title) == target_key:
            candidates.append((entry.name, dir_title, dir_year))
    return _pick_movie_folder_candidate(candidates, title, year)


def _find_existing_tv_folder(tv_root: Path, title: str) -> str | None:
    if not tv_root.is_dir():
        return None
    target_key = _folder_match_key(title)
    if not target_key:
        return None
    matches: list[str] = []
    try:
        entries = list(tv_root.iterdir())
    except OSError:
        return None
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
        except OSError:
            continue
        if entry.name.casefold() == title.casefold():
            return entry.name
        dir_title, _ = _parse_existing_movie_folder_name(entry.name)
        if _folder_match_key(dir_title) == target_key:
            matches.append(entry.name)
    return matches[0] if len(matches) == 1 else None


def _suggest_jellyfin_fields(label: str, resolution_tier: str) -> tuple[str, str, str]:
    cleaned = _clean_movie_base(label, strip_pilot=True)
    year = ""
    paren_matches = list(_PAREN_YEAR_RE.finditer(cleaned))
    for match in reversed(paren_matches):
        candidate = (cleaned[: match.start()] + " " + cleaned[match.end() :]).strip()
        candidate = re.sub(r"\(\s*\)", "", candidate)
        candidate = re.sub(r"\s+", " ", candidate).strip(" -_")
        if candidate:
            year = match.group(1)
            cleaned = candidate
            break
    if not year:
        bare_match = _TRAILING_BARE_YEAR_RE.search(cleaned)
        if bare_match:
            candidate = cleaned[: bare_match.start()].strip(" -_")
            if candidate:
                year = bare_match.group(1)
                cleaned = candidate
    cleaned = strip_jellyfin_version_suffix(cleaned)
    title = re.sub(r"\s+", " ", cleaned).strip(" -_") or label.strip()
    edition = f"Family {resolution_tier}" if resolution_tier != "general" else "Family"
    return title, year, edition


def _resolve_movie_rel_parts(
    root_resolved: Path, title: str, year: str | None, clean_edition: str
) -> tuple[str, ...]:
    clean_year = (year or "").strip()
    if clean_year and not re.fullmatch(r"(?:18[89]\d|19\d{2}|20\d{2})", clean_year):
        raise FamilyFilterError("Year must be a 4-digit value (for example 2007)")
    cleaned_input = _clean_movie_base(title, strip_pilot=False) or title.strip()
    trailing_year = _TRAILING_PAREN_YEAR_RE.search(cleaned_input)
    if trailing_year:
        prefix = cleaned_input[: trailing_year.start()].strip(" -_")
        if prefix and not clean_year:
            clean_year = trailing_year.group(1)
            cleaned_input = prefix
        elif prefix and trailing_year.group(1) == clean_year:
            cleaned_input = prefix
    try:
        clean_title = sanitize_media_component(cleaned_input)
    except OrganizationPlanError as exc:
        raise FamilyFilterError(str(exc)) from None
    matched_movie = _find_existing_movie_folder(root_resolved, clean_title, clean_year)
    folder = (
        matched_movie[0]
        if matched_movie is not None
        else f"{clean_title} ({clean_year})"
        if clean_year
        else clean_title
    )
    return (folder, f"{folder} - {clean_edition}.mkv")


def _resolve_tv_rel_parts(
    root_resolved: Path,
    title: str,
    season: int | None,
    episode_id: str | None,
    clean_edition: str,
) -> tuple[str, ...]:
    cleaned_input = strip_jellyfin_version_suffix(title.strip()) or title.strip()
    try:
        clean_title = sanitize_media_component(cleaned_input)
    except OrganizationPlanError as exc:
        raise FamilyFilterError(str(exc)) from None
    if season is None or not 1 <= season <= 99:
        raise FamilyFilterError("Season number must be between 1 and 99")
    ep_upper = (episode_id or "").strip().upper()
    if not _EPISODE_CODE.fullmatch(ep_upper):
        raise FamilyFilterError("Episode ID must look like S01E01")
    series_folder = _find_existing_tv_folder(root_resolved, clean_title) or clean_title
    return (
        series_folder,
        f"Season {season:02d}",
        f"{series_folder} - {ep_upper} - {clean_edition}.mkv",
    )


def _resolve_jellyfin_destination(
    *,
    config,
    media_kind: Literal["movie", "tv"],
    title: str,
    year: str | None,
    edition: str | None,
    season: int | None = None,
    episode_id: str | None = None,
) -> tuple[Path, Path, str]:
    root = config.jellyfin_tv_root if media_kind == "tv" else config.jellyfin_movie_root
    if root is None or not Path(root).is_dir():
        raise FamilyFilterError(
            f"Configured Jellyfin {media_kind} library folder is unavailable"
        )
    root_resolved = Path(root).resolve(strict=True)
    try:
        clean_edition = sanitize_media_component((edition or "").strip() or "Family")
    except OrganizationPlanError as exc:
        raise FamilyFilterError(str(exc)) from None
    rel_parts = (
        _resolve_movie_rel_parts(root_resolved, title, year, clean_edition)
        if media_kind == "movie"
        else _resolve_tv_rel_parts(
            root_resolved, title, season, episode_id, clean_edition
        )
    )
    target = (root_resolved / Path(*rel_parts)).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise FamilyFilterError("Jellyfin destination escapes library root") from exc
    if target.exists() or target.is_symlink():
        raise FamilyFilterError(
            "That Family edition already exists in Jellyfin; change the edition label or use a custom staging path"
        )
    return target, root_resolved, f"{root_resolved.name}/" + "/".join(rel_parts)


def _pick_render_staging_dir(entry: dict, source: Path, jellyfin_root: Path) -> Path:
    parent_up = source.parent.parent
    same_drive = parent_up.drive.casefold() == jellyfin_root.drive.casefold()
    outside_jf = jellyfin_root not in (parent_up, *parent_up.parents)
    if parent_up.is_dir() and same_drive and outside_jf:
        return parent_up / ".family-render-staging" / f"job-{uuid4().hex[:10]}"
    return Path(entry["revisions_dir"]) / f"render-staging-{uuid4().hex[:10]}"


def _move_verified_to_jellyfin(staged: Path, final_target: Path) -> None:
    if final_target.exists() or final_target.is_symlink():
        raise FamilyFilterError(
            "Destination already exists in Jellyfin; verified render kept in staging"
        )
    final_target.parent.mkdir(parents=True, exist_ok=True)
    try:
        staged.replace(final_target)
    except OSError:
        partial = final_target.with_suffix(".partial.mkv")
        if partial.exists() or partial.is_symlink():
            raise FamilyFilterError(
                "A partial file already exists in Jellyfin; verified render kept in staging"
            ) from None
        expected_size = staged.stat().st_size
        shutil.copy2(staged, partial)
        if partial.stat().st_size != expected_size:
            partial.unlink(missing_ok=True)
            raise FamilyFilterError(
                "Copy size mismatch moving to Jellyfin; verified render kept in staging"
            ) from None
        partial.replace(final_target)
        staged.unlink()
    shutil.rmtree(staged.parent, ignore_errors=True)


def _load_metadata_map(path: Path | None) -> dict[str, dict]:
    if path is None or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rows = payload.get("surviving_edits") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    mapping: dict[str, dict] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("finding_id"), str):
            mapping[row["finding_id"]] = {
                "tier": row.get("tier") if isinstance(row.get("tier"), str) else None,
                "action": row.get("action")
                if row.get("action") in ("mute", "skip")
                else None,
                "g_first": row.get("g_first")
                if isinstance(row.get("g_first"), int)
                else None,
                "g_last": row.get("g_last")
                if isinstance(row.get("g_last"), int)
                else None,
            }
    return mapping


def _compute_peaks(raw: bytes, bins: int) -> list[float]:
    samples = array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    total = len(samples)
    if total == 0:
        return []
    return [
        round(
            min(
                1.0,
                max(
                    abs(value)
                    for value in samples[
                        (index * total) // bins : max(
                            (index * total) // bins + 1, ((index + 1) * total) // bins
                        )
                    ]
                )
                / 32768.0,
            ),
            3,
        )
        for index in range(bins)
    ]


def _validate_render_target(destination_path: Path, source: Path) -> Path:
    destination = destination_path.expanduser()
    if not destination.parent.exists() or not destination.parent.is_dir():
        raise FamilyFilterError(
            "Choose an output path inside an existing staging directory"
        )
    parent = destination.parent.resolve(strict=True)
    target = parent / destination.name
    if target.suffix.lower() != ".mkv" or parent == source.parent:
        raise FamilyFilterError(
            "Output must be a new .mkv file in a separate folder from the source"
        )
    if any(
        path.exists() or path.is_symlink()
        for path in (target, target.with_suffix(".family-work"))
    ):
        raise FamilyFilterError("Output file or partial directory already exists")
    return target


def _subtract_ranges(
    start_ms: int, end_ms: int, cuts: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    kept: list[tuple[int, int]] = []
    cursor = start_ms
    for cut_start, cut_end in sorted(cuts):
        if cut_end <= cursor:
            continue
        if cut_start >= end_ms:
            break
        if cut_start > cursor:
            kept.append((cursor, cut_start))
        cursor = max(cursor, cut_end)
    if cursor < end_ms:
        kept.append((cursor, end_ms))
    return kept


def _clip_relative_mutes_ms(
    edits: tuple[Edit, ...], start_ms: int, end_ms: int
) -> list[tuple[int, int]]:
    duration_ms = end_ms - start_ms
    mutes_ms: list[tuple[int, int]] = []
    for edit in edits:
        if edit.action == "skip" or edit.end_ms <= start_ms or edit.start_ms >= end_ms:
            continue
        rel_s = max(0, edit.start_ms - start_ms)
        rel_e = min(duration_ms, edit.end_ms - start_ms)
        if rel_e > rel_s:
            mutes_ms.append((rel_s, rel_e))
    return mutes_ms


def _probe_audio_layout(
    ffprobe: Path | None, source: Path, audio_index: int
) -> str | None:
    if ffprobe is None:
        return None
    from mkv_episode_matcher.media.family_audio_stem import sanitize_channel_layout

    try:
        probed = _probe(ffprobe, source)
        for stream in probed.get("streams", []):
            if int(stream.get("index", -1)) == audio_index:
                return sanitize_channel_layout(stream.get("channel_layout"))
    except (FamilyFilterError, OSError, ValueError, KeyError):
        return None
    return None


def _require_source_mkv(entry: dict) -> Path:
    source_raw = entry.get("source_path")
    if not source_raw:
        raise FamilyFilterError("Attach a source MKV path to enable clip previews")
    source = Path(source_raw)
    if not source.is_file():
        raise FamilyFilterError("The attached source MKV is unavailable")
    return source


def _preview_no_skip_args(
    common: list[str],
    destination: Path,
    audio_index: int,
    audio_filters: list[str],
    replacement_audio_wav: Path | None,
) -> list[str]:
    encode = [
        "-vf",
        "scale='min(960,iw)':-2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(destination),
    ]
    if replacement_audio_wav is not None:
        return [*common, "-map", "0:V:0", "-map", "1:a:0", *encode]
    af = ",".join(audio_filters) if audio_filters else "anull"
    return [*common, "-map", "0:V:0", "-map", f"0:{audio_index}", "-af", af, *encode]


def _preview_hard_cut_graph(kept: list[tuple[int, int]]) -> list[str]:
    graph: list[str] = []
    v_parts: list[str] = []
    a_parts: list[str] = []
    count = len(kept)
    if count > 1:
        v_labels = "".join(f"[vs{i}]" for i in range(count))
        a_labels = "".join(f"[as{i}]" for i in range(count))
        graph.append(f"[vbase]split={count}{v_labels}")
        graph.append(f"[abase]asplit={count}{a_labels}")
    for index, (seg_s, seg_e) in enumerate(kept):
        vin = f"[vs{index}]" if count > 1 else "[vbase]"
        ain = f"[as{index}]" if count > 1 else "[abase]"
        vout = f"[vo{index}]"
        aout = f"[ao{index}]"
        graph.append(
            f"{vin}trim=start={seg_s / 1000:.3f}:end={seg_e / 1000:.3f},"
            f"setpts=PTS-STARTPTS{vout}"
        )
        graph.append(
            f"{ain}atrim=start={seg_s / 1000:.3f}:end={seg_e / 1000:.3f},"
            f"asetpts=PTS-STARTPTS{aout}"
        )
        v_parts.append(vout)
        a_parts.append(aout)
    concat_in = "".join(f"{v}{a}" for v, a in zip(v_parts, a_parts, strict=True))
    graph.append(f"{concat_in}concat=n={count}:v=1:a=1[vout][aout]")
    return graph


def _preview_ffmpeg_args(
    source: Path,
    destination: Path,
    *,
    start_ms: int,
    end_ms: int,
    audio_index: int,
    edits: tuple[Edit, ...],
    mode: Literal["original", "edited"],
    replacement_audio_wav: Path | None = None,
    default_transition: SkipTransition = "cut",
    default_transition_ms: int = 500,
) -> list[str]:
    duration_ms = end_ms - start_ms
    common = [
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-ss",
        _fmt_sec(start_ms),
        "-t",
        _fmt_sec(duration_ms),
        "-i",
        str(source),
    ]
    if replacement_audio_wav is not None:
        common.extend(["-i", str(replacement_audio_wav)])
    common.extend(["-sn", "-dn"])
    if mode == "original":
        return _preview_no_skip_args(common, destination, audio_index, [], None)

    mutes: list[tuple[int, int]] = []
    skips: list[tuple[int, int]] = []
    rel_skip_edits: list[Edit] = []
    for edit in edits:
        if edit.end_ms <= start_ms or edit.start_ms >= end_ms:
            continue
        rel_s = max(0, edit.start_ms - start_ms)
        rel_e = min(duration_ms, edit.end_ms - start_ms)
        if rel_e <= rel_s:
            continue
        if edit.action == "skip":
            skips.append((rel_s, rel_e))
            rel_skip_edits.append(
                Edit(
                    start_ms=rel_s,
                    end_ms=rel_e,
                    action="skip",
                    transition=edit.transition,
                    transition_ms=edit.transition_ms,
                )
            )
        else:
            mutes.append((rel_s, rel_e))

    audio_filters = [
        f"volume=0:enable='between(t,{s / 1000:.3f},{e / 1000:.3f})'" for s, e in mutes
    ]
    kept = _subtract_ranges(0, duration_ms, skips)
    if not kept:
        return [
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=640x360:d=0.5:r=24",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=0.5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(destination),
        ]
    if not skips:
        return _preview_no_skip_args(
            common, destination, audio_index, audio_filters, replacement_audio_wav
        )

    # Mute on the full clip timeline first, then trim/concat kept intervals so
    # both mutes and skips align with the clip-relative presentation clock.
    audio_in_chain = (
        "[1:a:0]anull[abase]"
        if replacement_audio_wav is not None
        else f"[0:{audio_index}]{','.join(audio_filters) if audio_filters else 'anull'}[abase]"
    )
    graph: list[str] = [
        "[0:V:0]scale='min(960,iw)':-2[vbase]",
        audio_in_chain,
    ]
    kept_spans = [Span(start_ms=s, end_ms=e) for s, e in kept]
    junctions = resolve_skip_junctions(
        kept_spans,
        rel_skip_edits,
        default_transition=default_transition,
        default_transition_ms=default_transition_ms,
    )
    if any(j.mode != "cut" for j in junctions):
        graph.extend(
            build_transition_skip_graph(
                video_in="[vbase]",
                audio_in="[abase]",
                video_out="[vout]",
                audio_out="[aout]",
                kept=kept_spans,
                junctions=junctions,
                sample_rate=None,
            )
        )
    else:
        graph.extend(_preview_hard_cut_graph(kept))
    return [
        *common,
        "-filter_complex",
        ";".join(graph),
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(destination),
    ]


_SCAN_SKIP_DIRS = frozenset({
    "chunks",
    "node_modules",
    ".git",
    "__pycache__",
    "family-preview-cache",
    "family-review-revisions",
})
_SCAN_TEST_DIR = re.compile(r"(^|-)tests?(-|$)", re.IGNORECASE)
_SCAN_MARKERS = (
    "family-filter-words",
    "family-filter-evidence",
    "family-full-transcript-metrics",
    "surviving_edits",
)
_REQUIRED_CATEGORIES = ("sexual_dialogue", "sexual_scene", "profanity")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")


def _skip_scan_dir(name: str) -> bool:
    return (
        name in _SCAN_SKIP_DIRS
        or name.startswith(("pytest-", "test_"))
        or bool(_SCAN_TEST_DIR.search(name))
    )


def _iter_scan_json_files(root: Path, max_depth: int = 3) -> list[Path]:
    results: list[Path] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            children = sorted(current.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if child.is_symlink():
                    continue
                if child.is_dir():
                    if depth < max_depth and not _skip_scan_dir(child.name):
                        stack.append((child, depth + 1))
                elif (
                    child.suffix.lower() == ".json"
                    and not child.name.startswith("chunk-")
                    and child.stat().st_size <= MAX_JSON_BYTES
                ):
                    results.append(child)
            except OSError:
                continue
    return results


def _format_media_label(raw: str) -> str:
    cleaned = re.sub(r"[-_\s]+", " ", raw).strip()
    label = " ".join(
        word if word.isdigit() else word.capitalize() for word in cleaned.split()
    )
    return label[:120] or "Family scan"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _count_aligned(words: list) -> int:
    return sum(
        isinstance(word, dict) and isinstance(word.get("nyraTiming"), dict)
        for word in words
    )


def _count_aligned_file(path: Path | None) -> int:
    if path is None or not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    words = data.get("words") if isinstance(data, dict) else None
    return _count_aligned(words) if isinstance(words, list) else 0


def _read_scan_payload(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not any(marker in text for marker in _SCAN_MARKERS):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _scan_binding(data: dict) -> tuple[str, int, int] | None:
    sha = data.get("source_sha256")
    duration = data.get("duration_ms")
    track = data.get("audio_stream_index")
    if (
        isinstance(sha, str)
        and _SHA256.fullmatch(sha)
        and isinstance(duration, int)
        and isinstance(track, int)
    ):
        return (sha, duration, track)
    return None


def _words_record(path: Path, data: dict, mtime: float) -> dict | None:
    binding = _scan_binding(data)
    words = data.get("words")
    if binding is None or not isinstance(words, list):
        return None
    return {
        "path": path,
        "binding": binding,
        "word_count": len(words),
        "aligned_count": _count_aligned(words),
        "mtime": mtime,
    }


def _evidence_record(path: Path, data: dict, mtime: float) -> dict | None:
    binding = _scan_binding(data)
    findings = data.get("findings")
    if binding is None or not isinstance(findings, list):
        return None
    pairs = [
        (row["finding_id"], row["category"])
        for row in findings
        if isinstance(row, dict)
        and isinstance(row.get("finding_id"), str)
        and isinstance(row.get("category"), str)
    ]
    completed = tuple(
        cat for cat in (data.get("completed_categories") or ()) if isinstance(cat, str)
    )
    stem = path.stem.casefold()
    return {
        "path": path,
        "binding": binding,
        "completed": completed,
        "pairs": pairs,
        "cat_key": frozenset(completed) or frozenset(cat for _, cat in pairs),
        "is_candidate": "candidate" in stem,
        "is_refined": "refined" in stem,
        "mtime": mtime,
    }


def _classify_scan_files(paths: list[Path]) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {
        "words": [],
        "evidence": [],
        "metadata": [],
        "metrics": [],
    }
    for path in paths:
        data = _read_scan_payload(path)
        if data is None:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        mode = data.get("mode")
        record: dict | None = None
        kind = ""
        if mode == "family-filter-words":
            kind, record = "words", _words_record(path, data, mtime)
        elif mode == "family-filter-evidence":
            kind, record = "evidence", _evidence_record(path, data, mtime)
        elif mode == "family-full-transcript-metrics" and isinstance(
            data.get("media_id"), str
        ):
            kind = "metrics"
            record = {
                "dir": path.parent.resolve(),
                "media_id": data["media_id"],
                "duration_ms": data.get("duration_ms"),
                "audio_stream_index": data.get("audio_stream_index"),
            }
        elif isinstance(data.get("surviving_edits"), list):
            kind = "metadata"
            record = {
                "path": path,
                "ids": {
                    row["finding_id"]
                    for row in data["surviving_edits"]
                    if isinstance(row, dict) and isinstance(row.get("finding_id"), str)
                },
                "mtime": mtime,
            }
        if record is not None:
            found[kind].append(record)
    return found


def _evidence_rank(item: dict) -> tuple:
    return (not item["is_candidate"], item["is_refined"], item["mtime"])


def _select_evidence(items: list[dict]) -> list[dict]:
    best: dict[frozenset, dict] = {}
    for item in items:
        current = best.get(item["cat_key"])
        if current is None or _evidence_rank(item) > _evidence_rank(current):
            best[item["cat_key"]] = item
    picked = list(best.values())
    kept = [
        item
        for item in picked
        if not any(
            item["cat_key"] < other["cat_key"] and other["mtime"] >= item["mtime"]
            for other in picked
        )
    ]
    kept.sort(key=lambda item: (item["cat_key"] == {"sexual_scene"}, item["path"].name))
    return kept


def _pick_metadata(items: list[dict], ids: set[str]) -> Path | None:
    scored = [(len(ids & item["ids"]), item["mtime"], item["path"]) for item in items]
    scored = [row for row in scored if row[0] > 0]
    return max(scored)[2] if scored else None


def _fresh_pairs(
    item: dict, done: set[str], ids: set[str]
) -> tuple[list[str], list[tuple[str, str]]]:
    new_cats = [cat for cat in item["completed"] if cat not in done]
    pairs = [
        (fid, cat) for fid, cat in item["pairs"] if cat in new_cats and fid not in ids
    ]
    return new_cats, pairs


def _flag_summary(pairs: list[tuple[str, str]]) -> list[str]:
    video = sum(cat == "sexual_scene" for _, cat in pairs)
    audio = len(pairs) - video
    lines: list[str] = []
    if video:
        lines.append(f"+{_plural(video, 'video flag')}")
    if audio:
        lines.append(f"+{_plural(audio, 'audio flag')}")
    return lines


def _validate_source_mkv(
    candidate_path: Path, expected_duration_ms: int, ffprobe: Path | None
) -> Path:
    candidate = candidate_path.resolve(strict=True)
    if (
        not candidate.is_file()
        or candidate.suffix.casefold() != ".mkv"
        or candidate.stat().st_size <= 0
    ):
        raise FamilyFilterError("Source preview must be an existing MKV file")
    if ffprobe is not None:
        payload = _probe(ffprobe, candidate)
        duration = round(float(payload["format"]["duration"]) * 1000)
        if abs(duration - expected_duration_ms) > 500:
            raise FamilyFilterError(
                "Source MKV duration differs from the saved evidence"
            )
    return candidate


def _merge_evidence_files(
    primary: FamilyEvidence, extra_paths: list[Path]
) -> FamilyEvidence:
    binding = ("source_sha256", "duration_ms", "audio_stream_index")
    findings = list(primary.findings)
    ids = {row.finding_id for row in findings}
    completed = list(primary.completed_categories)
    for extra_path in extra_paths:
        incoming, _ = load_record(extra_path.resolve(strict=True), FamilyEvidence)
        if any(getattr(incoming, key) != getattr(primary, key) for key in binding):
            raise FamilyFilterError(
                "Evidence files must match the same source and track"
            )
        for row in incoming.findings:
            if row.finding_id not in ids:
                ids.add(row.finding_id)
                findings.append(row)
        completed.extend(
            cat for cat in incoming.completed_categories if cat not in completed
        )
    return FamilyEvidence(
        mode=primary.mode,
        schema_version=primary.schema_version,
        source_sha256=primary.source_sha256,
        duration_ms=primary.duration_ms,
        audio_stream_index=primary.audio_stream_index,
        completed_categories=tuple(completed),
        findings=tuple(findings),
    )


class FamilyReviewStore:
    def __init__(
        self, root: Path | None = None, scan_roots: list[Path] | None = None
    ) -> None:
        self.root = root or _default_root()
        self._explicit_scan_roots = list(scan_roots) if scan_roots is not None else None
        self.registry_path = self.root / "family-review-sessions.json"
        self.revisions_root = self.root / "family-review-revisions"
        self.preview_cache = self.root / "family-preview-cache"

    def _load_registry(self) -> dict[str, dict]:
        if not self.registry_path.is_file():
            return {}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_registry(self, registry: dict[str, dict]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.registry_path.with_suffix(".partial.json")
        temp.write_text(json.dumps(registry, indent=2), encoding="utf-8")
        temp.replace(self.registry_path)

    def _entry(self, session_id: str) -> dict:
        if not _SESSION_ID.fullmatch(session_id):
            raise FamilyFilterError("Invalid Family review session ID")
        registry = self._load_registry()
        entry = registry.get(session_id)
        if not isinstance(entry, dict):
            raise KeyError(session_id)
        return entry

    def _revision_path(self, entry: dict, version: int | None = None) -> Path:
        num = entry["current_version"] if version is None else version
        return Path(entry["revisions_dir"]) / f"revision-v{num}.json"

    def _load_revision(
        self, entry: dict, version: int | None = None
    ) -> tuple[FamilyRevision, str]:
        return load_record(self._revision_path(entry, version), FamilyRevision)

    def _summary(self, entry: dict) -> dict:
        revision, digest = self._load_revision(entry)
        edits = effective_edits(revision)
        decisions = finding_edits(revision)
        word_count = 0
        words_path = Path(entry["words_path"]) if entry.get("words_path") else None
        if words_path is not None and words_path.is_file():
            try:
                timeline, _ = load_record(words_path, WordTimeline)
                word_count = len(timeline.words)
            except FamilyFilterError:
                word_count = 0
        source_path = Path(entry["source_path"]) if entry.get("source_path") else None
        binding = extract_disc_binding_from_source_path(source_path)
        disc_fp = entry.get("disc_fingerprint") or (
            binding.disc_fingerprint if binding else None
        )
        content_hash = entry.get("content_hash") or (
            binding.content_hash if binding else None
        )
        title_index = entry.get("title_index")
        if title_index is None and binding is not None:
            title_index = binding.title_index
        history = entry.get("history")
        can_undo = (
            len(history) > 1
            if isinstance(history, list)
            else entry["current_version"] > 1
        )
        return {
            "session_id": entry["session_id"],
            "label": entry["label"],
            "duration_ms": revision.evidence.duration_ms,
            "word_count": word_count,
            "finding_count": len(revision.evidence.findings),
            "uncertain_count": sum(f.uncertain for f in revision.evidence.findings),
            "effective_edit_count": len(edits),
            "mute_count": sum(e.action == "mute" for e in edits),
            "skip_count": sum(e.action == "skip" for e in edits),
            "restored_count": sum(v is None for v in decisions.values()),
            "total_removed_ms": sum(
                e.end_ms - e.start_ms for e in edits if e.action == "skip"
            ),
            "total_muted_ms": sum(
                e.end_ms - e.start_ms for e in edits if e.action == "mute"
            ),
            "include_profanity": revision.include_profanity,
            "incomplete_categories": list(revision.incomplete_categories),
            "revision_version": entry["current_version"],
            "max_version": entry.get("max_version", entry["current_version"]),
            "revision_sha256": digest,
            "can_undo": can_undo,
            "has_source_preview": bool(source_path and source_path.is_file()),
            "disc_fingerprint": disc_fp,
            "content_hash": content_hash,
            "title_index": title_index,
            "completed_at": entry.get("completed_at"),
            "completed_revision_sha256": entry.get("completed_revision_sha256"),
            "completed_destination": entry.get("completed_destination"),
            "archived": (
                bool(entry["archived"])
                if "archived" in entry
                else bool(entry.get("completed_at"))
            ),
        }

    def mark_session_completed(
        self,
        session_id: str,
        *,
        revision_sha256: str,
        destination_relative: str | None = None,
        completed_at: str | None = None,
    ) -> dict:
        entry = self._entry(session_id)
        entry["completed_at"] = completed_at or _utc_now()
        entry["completed_revision_sha256"] = revision_sha256
        entry["completed_destination"] = destination_relative
        entry["archived"] = True
        registry = self._load_registry()
        registry[session_id] = entry
        self._save_registry(registry)
        return self._summary(entry)

    def set_session_archived(self, session_id: str, archived: bool) -> dict:
        entry = self._entry(session_id)
        entry["archived"] = bool(archived)
        if not archived:
            entry["unarchived_manually"] = True
        registry = self._load_registry()
        registry[session_id] = entry
        self._save_registry(registry)
        return self._summary(entry)

    @staticmethod
    def _entry_is_archived(entry: dict) -> bool:
        return (
            bool(entry["archived"])
            if "archived" in entry
            else bool(entry.get("completed_at"))
        )

    @staticmethod
    def _entry_matches_binding(
        entry: dict,
        *,
        disc_fingerprint: str | None,
        title_index: int | None,
        resolved_source: Path | None,
    ) -> bool:
        entry_source = entry.get("source_path")
        if resolved_source is not None and entry_source:
            try:
                if Path(entry_source).resolve() == resolved_source:
                    return True
            except OSError:
                pass
        if not disc_fingerprint:
            return False
        binding = extract_disc_binding_from_source_path(
            Path(entry_source) if entry_source else None
        )
        entry_fp = entry.get("disc_fingerprint") or (
            binding.disc_fingerprint if binding else None
        )
        entry_title = entry.get("title_index")
        if entry_title is None and binding is not None:
            entry_title = binding.title_index
        return entry_fp == disc_fingerprint and (
            title_index is None or entry_title == title_index
        )

    def find_session_for_binding(
        self,
        *,
        disc_fingerprint: str | None = None,
        title_index: int | None = None,
        source_path: Path | None = None,
    ) -> str | None:
        registry = self._load_registry()
        resolved_source = None
        if source_path is not None:
            try:
                resolved_source = source_path.resolve()
            except OSError:
                resolved_source = None
        matches = [
            entry
            for entry in registry.values()
            if isinstance(entry, dict)
            and self._entry_matches_binding(
                entry,
                disc_fingerprint=disc_fingerprint,
                title_index=title_index,
                resolved_source=resolved_source,
            )
        ]
        if not matches:
            return None
        matches.sort(
            key=lambda row: (
                not self._entry_is_archived(row),
                row.get("created_at") or "",
            ),
            reverse=True,
        )
        return str(matches[0]["session_id"])

    def list_sessions(self) -> list[dict]:
        registry = self._load_registry()
        results: list[dict] = []
        for entry in registry.values():
            try:
                results.append(self._summary(entry))
            except (FamilyFilterError, OSError, KeyError):
                continue
        results.sort(key=lambda row: row["label"].casefold())
        return results

    def open_local_session(
        self,
        *,
        label: str,
        words_path: Path,
        evidence_path: Path,
        metadata_path: Path | None = None,
        source_path: Path | None = None,
        ffprobe: Path | None = None,
        extra_evidence_paths: list[Path] | None = None,
        disc_fingerprint: str | None = None,
        content_hash: str | None = None,
        title_index: int | None = None,
        library_relative: str | None = None,
    ) -> dict:
        clean_label = label.strip()[:120]
        if not clean_label:
            raise FamilyFilterError("Enter a label for the review session")
        words_resolved = words_path.resolve(strict=True)
        evidence_resolved = evidence_path.resolve(strict=True)
        timeline, _ = load_record(words_resolved, WordTimeline)
        evidence, _ = load_record(evidence_resolved, FamilyEvidence)
        binding = ("source_sha256", "duration_ms", "audio_stream_index")
        if any(getattr(timeline, key) != getattr(evidence, key) for key in binding):
            raise FamilyFilterError(
                "Word timeline and evidence must match the same source and track"
            )
        if extra_evidence_paths:
            evidence = _merge_evidence_files(evidence, extra_evidence_paths)
        meta_resolved: Path | None = None
        if metadata_path is not None:
            candidate = metadata_path.resolve(strict=True)
            if not candidate.is_file():
                raise FamilyFilterError("Metadata file does not exist")
            meta_resolved = candidate
        source_resolved: Path | None = None
        if source_path is not None:
            source_resolved = _validate_source_mkv(
                source_path, evidence.duration_ms, ffprobe
            )

        session_id = f"fam-{uuid4().hex[:12]}"
        revisions_dir = self.revisions_root / session_id
        revisions_dir.mkdir(parents=True, exist_ok=False)
        initial = FamilyRevision(evidence=evidence, include_profanity=False)
        write_record(revisions_dir / "revision-v1.json", initial)
        entry = {
            "session_id": session_id,
            "label": clean_label,
            "words_path": str(words_resolved),
            "evidence_path": str(evidence_resolved),
            "metadata_path": str(meta_resolved) if meta_resolved else None,
            "source_path": str(source_resolved) if source_resolved else None,
            "revisions_dir": str(revisions_dir),
            "current_version": 1,
            "max_version": 1,
            "history": [1],
            "created_at": _utc_now(),
        }
        self._attach_optional_session_binding(
            entry,
            disc_fingerprint=disc_fingerprint,
            content_hash=content_hash,
            title_index=title_index,
            library_relative=library_relative,
        )
        registry = self._load_registry()
        registry[session_id] = entry
        self._save_registry(registry)
        return self._summary(entry)

    @staticmethod
    def _attach_optional_session_binding(
        entry: dict,
        *,
        disc_fingerprint: str | None = None,
        content_hash: str | None = None,
        title_index: int | None = None,
        library_relative: str | None = None,
    ) -> None:
        if disc_fingerprint:
            entry["disc_fingerprint"] = disc_fingerprint.strip().lower()
        if content_hash:
            entry["content_hash"] = content_hash.strip().upper()
        if title_index is not None:
            entry["title_index"] = int(title_index)
        safe_rel = _safe_library_relative(library_relative)
        if safe_rel is not None:
            entry["library_relative"] = safe_rel

    def _default_scan_roots(self, registry: dict[str, dict]) -> list[Path]:
        candidates = [
            Path.cwd() / ".mkv-preflight",
            Path(__file__).resolve().parents[2] / ".mkv-preflight",
            self.root / "family-scans",
            self.root.parent / "family-scans",
        ]
        for entry in registry.values():
            for key in ("words_path", "evidence_path"):
                raw = entry.get(key)
                if raw:
                    candidates.append(Path(raw).parent)
        revisions = self.revisions_root.resolve()
        roots: list[Path] = []
        seen: set[Path] = set()
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if (
                resolved in seen
                or not resolved.is_dir()
                or resolved == revisions
                or revisions in resolved.parents
            ):
                continue
            seen.add(resolved)
            roots.append(resolved)
        return roots

    def _load_registered(
        self, registry: dict[str, dict]
    ) -> list[tuple[dict, FamilyRevision]]:
        registered: list[tuple[dict, FamilyRevision]] = []
        for entry in registry.values():
            try:
                revision, _ = self._load_revision(entry)
            except (FamilyFilterError, OSError, KeyError):
                continue
            registered.append((entry, revision))
        return registered

    @staticmethod
    def _update_summary(
        entry: dict, revision: FamilyRevision, bundle: dict
    ) -> list[str]:
        summary: list[str] = []
        done = set(revision.evidence.completed_categories)
        ids = {row.finding_id for row in revision.evidence.findings}
        for item in bundle["evidence"]:
            new_cats, pairs = _fresh_pairs(item, done, ids)
            if not new_cats:
                continue
            lines = _flag_summary(pairs)
            summary.extend(lines or [f"New category: {', '.join(new_cats)}"])
            done.update(new_cats)
            ids.update(fid for fid, _ in pairs)
        words_raw = entry.get("words_path")
        existing_aligned = _count_aligned_file(Path(words_raw) if words_raw else None)
        delta = bundle["words"]["aligned_count"] - existing_aligned
        if delta > 0:
            summary.append(f"+{delta} Nyra-aligned words")
        source_raw = entry.get("source_path")
        if bundle["source_path"] and not (source_raw and Path(source_raw).is_file()):
            summary.append("Attach video preview")
        meta_raw = entry.get("metadata_path")
        if bundle["metadata_path"] and not (meta_raw and Path(meta_raw).is_file()):
            summary.append("Attach tier metadata")
        return summary

    def _bundle_for_binding(
        self,
        binding: tuple[str, int, int],
        words: list[dict],
        evidence_items: list[dict],
        found: dict[str, list[dict]],
        registered: list[tuple[dict, FamilyRevision]],
    ) -> dict:
        best_words = max(
            words, key=lambda w: (w["aligned_count"], w["word_count"], w["mtime"])
        )
        evidence = _select_evidence(evidence_items)
        completed: list[str] = []
        ids: set[str] = set()
        counts = {"video": 0, "audio": 0}
        for item in evidence:
            completed.extend(c for c in item["completed"] if c not in completed)
            for fid, cat in item["pairs"]:
                if fid not in ids:
                    ids.add(fid)
                    counts["video" if cat == "sexual_scene" else "audio"] += 1
        matches = [
            (entry, revision)
            for entry, revision in registered
            if (
                revision.evidence.source_sha256,
                revision.evidence.duration_ms,
                revision.evidence.audio_stream_index,
            )
            == binding
        ]
        existing = max(
            matches, key=lambda pair: pair[0].get("current_version", 1), default=None
        )
        source_path = next(
            (
                Path(entry["source_path"])
                for entry, _ in matches
                if entry.get("source_path") and Path(entry["source_path"]).is_file()
            ),
            None,
        )
        folder = best_words["path"].parent
        metrics = next(
            (
                row
                for row in found["metrics"]
                if row["dir"] == folder.resolve()
                and row["duration_ms"] == binding[1]
                and row["audio_stream_index"] == binding[2]
            ),
            None,
        )
        if metrics is not None:
            label = _format_media_label(metrics["media_id"])
        elif existing is not None:
            label = existing[0]["label"]
        else:
            label = _format_media_label(
                folder.parent.name
                if folder.name.startswith("dialogue")
                else folder.name
            )
        bundle = {
            "bundle_id": hashlib.sha256(
                f"{binding[0]}:{binding[1]}:{binding[2]}".encode()
            ).hexdigest()[:16],
            "label": label,
            "duration_ms": binding[1],
            "word_count": best_words["word_count"],
            "aligned_word_count": best_words["aligned_count"],
            "audio_finding_count": counts["audio"],
            "video_finding_count": counts["video"],
            "completed_categories": completed,
            "missing_categories": [
                c for c in _REQUIRED_CATEGORIES if c not in completed
            ],
            "words": best_words,
            "words_path": best_words["path"],
            "evidence": evidence,
            "evidence_paths": [item["path"] for item in evidence],
            "metadata_path": _pick_metadata(found["metadata"], ids),
            "source_path": source_path,
            "existing_session_id": existing[0]["session_id"] if existing else None,
            "existing_session_archived": (
                (
                    bool(existing[0]["archived"])
                    if "archived" in existing[0]
                    else bool(existing[0].get("completed_at"))
                )
                if existing
                else False
            ),
            "existing_session_completed_at": (
                existing[0].get("completed_at") if existing else None
            ),
        }
        bundle["has_metadata"] = bundle["metadata_path"] is not None
        bundle["has_source_mkv"] = source_path is not None
        bundle["update_summary"] = (
            self._update_summary(existing[0], existing[1], bundle) if existing else []
        )
        bundle["has_updates_for_existing"] = bool(bundle["update_summary"])
        return bundle

    def _discover_bundles_internal(self) -> list[dict]:
        registry = self._load_registry()
        roots = (
            self._explicit_scan_roots
            if self._explicit_scan_roots is not None
            else self._default_scan_roots(registry)
        )
        paths: list[Path] = []
        seen: set[Path] = set()
        for root in roots:
            if not root.is_dir():
                continue
            for path in _iter_scan_json_files(root):
                key = path.resolve()
                if key not in seen:
                    seen.add(key)
                    paths.append(path)
        found = _classify_scan_files(paths)
        words_by: dict[tuple, list[dict]] = {}
        for item in found["words"]:
            words_by.setdefault(item["binding"], []).append(item)
        evidence_by: dict[tuple, list[dict]] = {}
        for item in found["evidence"]:
            evidence_by.setdefault(item["binding"], []).append(item)
        registered = self._load_registered(registry)
        bundles = [
            self._bundle_for_binding(
                binding, words, evidence_by[binding], found, registered
            )
            for binding, words in words_by.items()
            if binding in evidence_by
        ]
        bundles.sort(key=lambda row: row["label"].casefold())
        return bundles

    def discover_local_scans(self) -> list[dict]:
        public_keys = (
            "bundle_id",
            "label",
            "duration_ms",
            "word_count",
            "aligned_word_count",
            "audio_finding_count",
            "video_finding_count",
            "completed_categories",
            "missing_categories",
            "has_metadata",
            "has_source_mkv",
            "existing_session_id",
            "existing_session_archived",
            "existing_session_completed_at",
            "has_updates_for_existing",
            "update_summary",
        )
        return [
            {key: bundle[key] for key in public_keys}
            for bundle in self._discover_bundles_internal()
        ]

    def _sync_discovered(
        self,
        entry: dict,
        bundle: dict,
        source_path: Path | None,
        ffprobe: Path | None,
    ) -> dict:
        revision, _ = self._load_revision(entry)
        applied: list[str] = []
        words_raw = entry.get("words_path")
        words_now = Path(words_raw) if words_raw else None
        existing_aligned = _count_aligned_file(words_now)
        missing_words = words_now is None or not words_now.is_file()
        if missing_words or bundle["words"]["aligned_count"] > existing_aligned:
            delta = bundle["words"]["aligned_count"] - existing_aligned
            entry["words_path"] = str(bundle["words_path"])
            applied.append(
                f"+{delta} Nyra-aligned words" if delta > 0 else "Linked words"
            )
        meta_raw = entry.get("metadata_path")
        if bundle["metadata_path"] and not (meta_raw and Path(meta_raw).is_file()):
            entry["metadata_path"] = str(bundle["metadata_path"])
            applied.append("Attached tier metadata")
        source_raw = entry.get("source_path")
        source_valid = bool(source_raw and Path(source_raw).is_file())
        candidate = source_path or (None if source_valid else bundle["source_path"])
        if candidate is not None:
            entry["source_path"] = str(
                _validate_source_mkv(candidate, revision.evidence.duration_ms, ffprobe)
            )
            applied.append("Linked video preview")
        ids = {row.finding_id for row in revision.evidence.findings}
        completed = list(revision.evidence.completed_categories)
        extra: list[Finding] = []
        for item in bundle["evidence"]:
            new_cats, pairs = _fresh_pairs(item, set(completed), ids)
            if not new_cats:
                continue
            wanted = {fid for fid, _ in pairs}
            incoming, _ = load_record(item["path"], FamilyEvidence)
            added = [row for row in incoming.findings if row.finding_id in wanted]
            extra.extend(added)
            ids.update(row.finding_id for row in added)
            completed.extend(new_cats)
            applied.extend(
                _flag_summary([(row.finding_id, row.category) for row in added])
                or [f"New category: {', '.join(new_cats)}"]
            )
        if len(completed) != len(revision.evidence.completed_categories):
            base = revision.evidence
            merged = FamilyEvidence(
                mode=base.mode,
                schema_version=base.schema_version,
                source_sha256=base.source_sha256,
                duration_ms=base.duration_ms,
                audio_stream_index=base.audio_stream_index,
                completed_categories=tuple(completed),
                findings=(*base.findings, *extra),
            )
            detail = self._commit_revision(
                entry,
                FamilyRevision(
                    evidence=merged,
                    include_profanity=revision.include_profanity,
                    overrides=revision.overrides,
                ),
            )
        else:
            if applied:
                registry = self._load_registry()
                registry[entry["session_id"]] = entry
                self._save_registry(registry)
            detail = self.get_session_detail(entry["session_id"])
        detail["synced_updates"] = applied
        return detail

    def open_discovered_scan(
        self,
        bundle_id: str,
        *,
        mode: Literal["auto", "sync", "fresh"] = "auto",
        label: str | None = None,
        source_path: Path | None = None,
        ffprobe: Path | None = None,
    ) -> dict:
        bundle = next(
            (
                b
                for b in self._discover_bundles_internal()
                if b["bundle_id"] == bundle_id
            ),
            None,
        )
        if bundle is None:
            raise FamilyFilterError("Scan bundle not found; click Refresh to rescan")
        existing_id = bundle["existing_session_id"]
        if mode in ("auto", "sync") and existing_id:
            return self._sync_discovered(
                self._entry(existing_id), bundle, source_path, ffprobe
            )
        base_label = (label or bundle["label"]).strip()
        if existing_id and not label:
            base_label = f"{base_label} (copy)"
        summary = self.open_local_session(
            label=base_label[:120],
            words_path=bundle["words_path"],
            evidence_path=bundle["evidence_paths"][0],
            extra_evidence_paths=bundle["evidence_paths"][1:],
            metadata_path=bundle["metadata_path"],
            source_path=source_path or bundle["source_path"],
            ffprobe=ffprobe,
        )
        detail = self.get_session_detail(summary["session_id"])
        detail["synced_updates"] = ["Opened complete local scan"]
        return detail

    def get_session_detail(self, session_id: str) -> dict:
        entry = self._entry(session_id)
        revision, _ = self._load_revision(entry)
        decisions = finding_edits(revision)
        override_map = {
            row.finding_id: row for row in revision.overrides if row.finding_id
        }
        metadata = _load_metadata_map(
            Path(entry["metadata_path"]) if entry.get("metadata_path") else None
        )
        words_out: list[dict] = []
        words_path = Path(entry["words_path"]) if entry.get("words_path") else None
        if words_path is not None and words_path.is_file():
            timeline, _ = load_record(words_path, WordTimeline)
            words_out = [
                {
                    "index": index,
                    "text": word.text,
                    "start_ms": round(word.start * 1000),
                    "end_ms": round(word.end * 1000),
                    "aligned": word.aligned,
                }
                for index, word in enumerate(timeline.words)
            ]
        findings_out: list[dict] = []
        available_tiers: set[str] = set()
        for row in revision.evidence.findings:
            meta = metadata.get(row.finding_id, {})
            tier = meta.get("tier")
            if tier:
                available_tiers.add(tier)
            enabled = revision.category_enabled(row.category)
            resolved = decisions.get(row.finding_id)
            override = override_map.get(row.finding_id)
            if not enabled:
                decision = "disabled"
                eff_start, eff_end, eff_action = row.start_ms, row.end_ms, None
            elif resolved is None:
                decision = "restore"
                eff_start, eff_end, eff_action = row.start_ms, row.end_ms, None
            else:
                decision = resolved.action
                eff_start, eff_end, eff_action = (
                    resolved.start_ms,
                    resolved.end_ms,
                    resolved.action,
                )
            flagged_words = [
                str(w["text"]).strip()
                for w in words_out
                if str(w["text"]).strip()
                and w["end_ms"] > eff_start
                and w["start_ms"] < eff_end
            ]
            findings_out.append({
                "finding_id": row.finding_id,
                "category": row.category,
                "modality": _finding_modality(row.category),
                "tier": tier,
                "recommended_action": meta.get("action")
                or (
                    "skip"
                    if row.uncertain or row.category == "sexual_scene"
                    else "mute"
                ),
                "start_ms": row.start_ms,
                "end_ms": row.end_ms,
                "uncertain": row.uncertain,
                "decision": decision,
                "effective_start_ms": eff_start,
                "effective_end_ms": eff_end,
                "effective_action": eff_action,
                "replacement_text": (
                    resolved.replacement_text
                    if (resolved is not None and eff_action == "mute")
                    else None
                ),
                "voice_ref_spans": (
                    [
                        {"start_ms": s.start_ms, "end_ms": s.end_ms}
                        for s in resolved.voice_ref_spans
                    ]
                    if (
                        resolved is not None
                        and eff_action == "mute"
                        and resolved.replacement_text
                    )
                    else []
                ),
                "transition": (
                    resolved.transition
                    if (resolved is not None and eff_action == "skip")
                    else None
                ),
                "transition_ms": (
                    resolved.transition_ms
                    if (resolved is not None and eff_action == "skip")
                    else None
                ),
                "flagged_text": " ".join(flagged_words)[:120] or None,
                "overridden": override is not None,
                "manual": row.finding_id.startswith("manual-"),
            })
        summary = self._summary(entry)
        summary["available_tiers"] = sorted(available_tiers)
        try:
            cfg = get_config_manager().load()
            summary["default_skip_transition"] = str(
                getattr(cfg, "family_skip_transition", "cut")
            )
            summary["default_skip_transition_ms"] = int(
                getattr(cfg, "family_skip_transition_ms", 500)
            )
            summary["surround_mute_mode"] = str(
                getattr(cfg, "family_surround_mute_mode", "front_lcr")
            )
        except Exception:
            summary["default_skip_transition"] = "cut"
            summary["default_skip_transition_ms"] = 500
            summary["surround_mute_mode"] = "front_lcr"
        return {
            "session": summary,
            "words": words_out,
            "findings": findings_out,
            "effective_edits": [
                {
                    "start_ms": e.start_ms,
                    "end_ms": e.end_ms,
                    "action": e.action,
                    "replacement_text": e.replacement_text,
                    "voice_ref_spans": [
                        {"start_ms": s.start_ms, "end_ms": s.end_ms}
                        for s in e.voice_ref_spans
                    ],
                    "transition": e.transition,
                    "transition_ms": e.transition_ms,
                }
                for e in effective_edits(revision)
            ],
        }

    def _commit_revision(self, entry: dict, revision: FamilyRevision) -> dict:
        next_version = entry["current_version"] + 1
        revisions_dir = Path(entry["revisions_dir"])
        target = revisions_dir / f"revision-v{next_version}.json"
        while target.exists():
            next_version += 1
            target = revisions_dir / f"revision-v{next_version}.json"
        write_record(target, revision)
        history = entry.get("history")
        if not isinstance(history, list) or not history:
            history = list(range(1, entry["current_version"] + 1))
        entry["history"] = [*history, next_version]
        entry["current_version"] = next_version
        entry["max_version"] = max(entry.get("max_version", next_version), next_version)
        registry = self._load_registry()
        registry[entry["session_id"]] = entry
        self._save_registry(registry)
        return self.get_session_detail(entry["session_id"])

    def _absorb_encompassed_findings(
        self,
        previous: FamilyRevision,
        updated: FamilyRevision,
        *,
        keep_finding_id: str,
        target_action: Literal["mute", "skip"],
        start_ms: int,
        end_ms: int,
    ) -> tuple[FamilyRevision, list[str]]:
        prev_decisions = finding_edits(previous)
        swallowed_ids: list[str] = []
        for row in previous.evidence.findings:
            if row.finding_id == keep_finding_id:
                continue
            if not previous.category_enabled(row.category):
                continue
            resolved = prev_decisions.get(row.finding_id)
            if resolved is not None:
                r_start, r_end, r_action = (
                    resolved.start_ms,
                    resolved.end_ms,
                    resolved.action,
                )
            else:
                r_start, r_end, r_action = row.start_ms, row.end_ms, None
            if r_start < start_ms or r_end > end_ms:
                continue
            if target_action == "mute" and r_action == "skip":
                continue
            swallowed_ids.append(row.finding_id)
        if not swallowed_ids:
            return updated, []
        swallowed_set = set(swallowed_ids)
        evidence = FamilyEvidence(
            mode=updated.evidence.mode,
            schema_version=updated.evidence.schema_version,
            source_sha256=updated.evidence.source_sha256,
            duration_ms=updated.evidence.duration_ms,
            audio_stream_index=updated.evidence.audio_stream_index,
            completed_categories=updated.evidence.completed_categories,
            findings=tuple(
                row
                for row in updated.evidence.findings
                if row.finding_id not in swallowed_set
            ),
        )
        kept_overrides = tuple(
            ov
            for ov in updated.overrides
            if ov.finding_id is None or ov.finding_id not in swallowed_set
        )
        return (
            FamilyRevision(
                evidence=evidence,
                include_profanity=updated.include_profanity,
                overrides=kept_overrides,
            ),
            sorted(swallowed_ids),
        )

    @staticmethod
    def _parse_voice_ref_spans(raw: object) -> tuple[Span, ...]:
        if not raw or not isinstance(raw, list | tuple):
            return ()
        spans: list[Span] = []
        for item in raw[:20]:
            if isinstance(item, Span):
                spans.append(item)
            elif isinstance(item, dict) and "start_ms" in item and "end_ms" in item:
                spans.append(
                    Span(start_ms=int(item["start_ms"]), end_ms=int(item["end_ms"]))
                )
        spans.sort(key=lambda s: (s.start_ms, s.end_ms))
        return tuple(spans)

    def _apply_override_action(
        self, revision: FamilyRevision, action: dict
    ) -> tuple[FamilyRevision, list[str]]:
        decision = action.get("decision")
        finding_id = action.get("finding_id")
        span = (
            Span(start_ms=action["start_ms"], end_ms=action["end_ms"])
            if action.get("start_ms") is not None or action.get("end_ms") is not None
            else None
        )
        rep_raw = action.get("replacement_text")
        rep_text = str(rep_raw) if (decision == "mute" and rep_raw) else None
        voice_refs = (
            self._parse_voice_ref_spans(action.get("voice_ref_spans"))
            if (decision == "mute" and rep_text is not None)
            else ()
        )
        tr_raw = action.get("transition") if decision == "skip" else None
        tr_val = tr_raw if tr_raw in ("cut", "dip_to_black", "dissolve") else None
        tr_ms_raw = action.get("transition_ms") if decision == "skip" else None
        tr_ms_val = (
            int(tr_ms_raw) if (tr_ms_raw is not None and tr_val != "cut") else None
        )
        updated = revision.revise(
            Override(
                decision=decision,
                finding_id=finding_id,
                span=span,
                replacement_text=rep_text,
                voice_ref_spans=voice_refs,
                transition=tr_val,
                transition_ms=tr_ms_val,
            )
        )
        if (
            action.get("absorb_encompassed", True)
            and span is not None
            and isinstance(finding_id, str)
            and decision in ("mute", "skip")
        ):
            return self._absorb_encompassed_findings(
                revision,
                updated,
                keep_finding_id=finding_id,
                target_action=decision,
                start_ms=span.start_ms,
                end_ms=span.end_ms,
            )
        return updated, []

    def _build_next_revision(
        self, entry: dict, revision: FamilyRevision, action: dict
    ) -> tuple[FamilyRevision | None, list[str]]:
        op = action.get("op")
        if op == "override":
            return self._apply_override_action(revision, action)
        if op == "restore_range":
            span = Span(start_ms=action["start_ms"], end_ms=action["end_ms"])
            return (
                revision.revise(
                    Override(decision="restore", finding_id=None, span=span)
                ),
                [],
            )
        if op == "add_manual":
            updated, finding_id = self._add_manual_finding(revision, action)
            edit_action = action.get("action")
            if action.get("absorb_encompassed", True) and edit_action in (
                "mute",
                "skip",
            ):
                return self._absorb_encompassed_findings(
                    revision,
                    updated,
                    keep_finding_id=finding_id,
                    target_action=edit_action,
                    start_ms=int(action["start_ms"]),
                    end_ms=int(action["end_ms"]),
                )
            return updated, []
        if op == "batch_override":
            return self._batch_override(revision, action), []
        if op == "group_findings":
            return self._group_findings(revision, action)
        if op == "batch_add_manual":
            return self._batch_add_manual(revision, action), []
        if op == "set_profanity":
            return self._set_profanity(revision, bool(action["include_profanity"])), []
        if op == "toggle_tier":
            return (
                self._toggle_tier(
                    entry, revision, str(action["tier"]), bool(action["enabled"])
                ),
                [],
            )
        raise FamilyFilterError("Unsupported Family review operation")

    def _batch_override(
        self, revision: FamilyRevision, action: dict
    ) -> FamilyRevision | None:
        decision = action.get("decision")
        raw_ids = action.get("finding_ids")
        if decision not in ("restore", "mute", "skip") or not isinstance(raw_ids, list):
            raise FamilyFilterError("Select one or more findings and a valid decision")
        enabled_ids = {
            row.finding_id
            for row in revision.evidence.findings
            if revision.category_enabled(row.category)
        }
        target_ids = sorted({
            str(fid) for fid in raw_ids if isinstance(fid, str) and fid in enabled_ids
        })
        if not target_ids:
            return None
        overrides = list(revision.overrides)
        for fid in target_ids:
            overrides.append(Override(decision=decision, finding_id=fid, span=None))
        return FamilyRevision(
            evidence=revision.evidence,
            include_profanity=revision.include_profanity,
            overrides=tuple(overrides),
        )

    def _group_findings(
        self, revision: FamilyRevision, action: dict
    ) -> tuple[FamilyRevision | None, list[str]]:
        edit_action = action.get("action")
        raw_ids = action.get("finding_ids")
        if edit_action not in ("mute", "skip") or not isinstance(raw_ids, list):
            raise FamilyFilterError("Select one or more findings to group")
        decisions = finding_edits(revision)
        selected_rows = [
            row
            for row in revision.evidence.findings
            if row.finding_id in set(raw_ids)
            and revision.category_enabled(row.category)
        ]
        if not selected_rows:
            return None, []
        selected_ids = {row.finding_id for row in selected_rows}
        starts: list[int] = []
        ends: list[int] = []
        for row in selected_rows:
            resolved = decisions.get(row.finding_id)
            starts.append(resolved.start_ms if resolved is not None else row.start_ms)
            ends.append(resolved.end_ms if resolved is not None else row.end_ms)
        group_start = min(starts)
        group_end = max(ends)
        raw_s, raw_e = action.get("start_ms"), action.get("end_ms")
        if (
            isinstance(raw_s, int)
            and isinstance(raw_e, int)
            and 0 <= raw_s < raw_e <= revision.evidence.duration_ms
        ):
            group_start, group_end = raw_s, raw_e
        if group_end <= group_start:
            raise FamilyFilterError("Grouped interval must have positive length")
        if edit_action == "skip" and any(
            r.category == "sexual_scene" for r in selected_rows
        ):
            category: Category = "sexual_scene"
        elif all(r.category == "profanity" for r in selected_rows):
            category = "profanity"
        else:
            category = "sexual_dialogue"
        new_id = f"manual-{group_start}-{uuid4().hex[:6]}"
        new_finding = Finding(
            finding_id=new_id,
            category=category,
            start_ms=group_start,
            end_ms=group_end,
            uncertain=False,
        )
        kept_findings = tuple(
            row
            for row in revision.evidence.findings
            if row.finding_id not in selected_ids
        )
        evidence = FamilyEvidence(
            mode=revision.evidence.mode,
            schema_version=revision.evidence.schema_version,
            source_sha256=revision.evidence.source_sha256,
            duration_ms=revision.evidence.duration_ms,
            audio_stream_index=revision.evidence.audio_stream_index,
            completed_categories=revision.evidence.completed_categories,
            findings=(*kept_findings, new_finding),
        )
        kept_overrides = [
            ov
            for ov in revision.overrides
            if ov.finding_id is None or ov.finding_id not in selected_ids
        ]
        default_action = "skip" if category == "sexual_scene" else "mute"
        if edit_action != default_action:
            kept_overrides.append(
                Override(decision=edit_action, finding_id=new_id, span=None)
            )
        return (
            FamilyRevision(
                evidence=evidence,
                include_profanity=revision.include_profanity or category == "profanity",
                overrides=tuple(kept_overrides),
            ),
            sorted(selected_ids),
        )

    def _add_manual_finding(
        self, revision: FamilyRevision, action: dict
    ) -> tuple[FamilyRevision, str]:
        category: Category = action["category"]
        edit_action = action["action"]
        start_ms = int(action["start_ms"])
        end_ms = int(action["end_ms"])
        uncertain = bool(action.get("uncertain", False))
        finding_id = f"manual-{start_ms}-{uuid4().hex[:6]}"
        new_finding = Finding(
            finding_id=finding_id,
            category=category,
            start_ms=start_ms,
            end_ms=end_ms,
            uncertain=uncertain,
        )
        evidence = FamilyEvidence(
            mode=revision.evidence.mode,
            schema_version=revision.evidence.schema_version,
            source_sha256=revision.evidence.source_sha256,
            duration_ms=revision.evidence.duration_ms,
            audio_stream_index=revision.evidence.audio_stream_index,
            completed_categories=revision.evidence.completed_categories,
            findings=(*revision.evidence.findings, new_finding),
        )
        include_profanity = revision.include_profanity or category == "profanity"
        overrides = list(revision.overrides)
        rep_raw = action.get("replacement_text")
        rep_text = str(rep_raw) if (edit_action == "mute" and rep_raw) else None
        voice_refs = (
            self._parse_voice_ref_spans(action.get("voice_ref_spans"))
            if (edit_action == "mute" and rep_text is not None)
            else ()
        )
        tr_raw = action.get("transition") if edit_action == "skip" else None
        tr_val = tr_raw if tr_raw in ("cut", "dip_to_black", "dissolve") else None
        tr_ms_raw = action.get("transition_ms") if edit_action == "skip" else None
        tr_ms_val = (
            int(tr_ms_raw) if (tr_ms_raw is not None and tr_val != "cut") else None
        )
        default_action = "skip" if uncertain or category == "sexual_scene" else "mute"
        if (
            edit_action != default_action
            or rep_text is not None
            or tr_val is not None
            or tr_ms_val is not None
        ):
            overrides.append(
                Override(
                    decision=edit_action,
                    finding_id=finding_id,
                    span=None,
                    replacement_text=rep_text,
                    voice_ref_spans=voice_refs,
                    transition=tr_val,
                    transition_ms=tr_ms_val,
                )
            )
        return (
            FamilyRevision(
                evidence=evidence,
                include_profanity=include_profanity,
                overrides=tuple(overrides),
            ),
            finding_id,
        )

    @staticmethod
    def _parse_batch_manual_entry(
        raw: object,
        *,
        duration: int,
        existing: tuple[Edit, ...],
        existing_exact: set[tuple[int, int, str]],
        seen_new: set[tuple[int, int, str]],
    ) -> tuple[Finding, Override | None] | None:
        if not isinstance(raw, dict):
            return None
        start_ms = int(raw["start_ms"])
        end_ms = int(raw["end_ms"])
        if not 0 <= start_ms < end_ms <= duration:
            raise FamilyFilterError("Batch edit span falls outside the movie")
        edit_action = raw.get("action", "mute")
        if edit_action not in ("mute", "skip"):
            raise FamilyFilterError("Batch edit action must be mute or skip")
        category: Category = raw.get("category", "profanity")
        if category not in ("profanity", "sexual_dialogue", "sexual_scene"):
            raise FamilyFilterError("Invalid batch edit category")
        key = (start_ms, end_ms, edit_action)
        if key in existing_exact or key in seen_new:
            return None
        already_covered = any(
            (e.action == "skip" and e.start_ms <= start_ms and e.end_ms >= end_ms)
            or (
                edit_action == "mute"
                and e.action == "mute"
                and e.start_ms <= start_ms
                and e.end_ms >= end_ms
                and not raw.get("replacement_text")
            )
            for e in existing
        )
        if already_covered:
            return None
        seen_new.add(key)
        finding_id = f"manual-{start_ms}-{uuid4().hex[:6]}"
        finding = Finding(
            finding_id=finding_id,
            category=category,
            start_ms=start_ms,
            end_ms=end_ms,
            uncertain=False,
        )
        rep_raw = raw.get("replacement_text")
        rep_text = str(rep_raw) if (edit_action == "mute" and rep_raw) else None
        default_action = "skip" if category == "sexual_scene" else "mute"
        override = (
            Override(
                decision=edit_action,
                finding_id=finding_id,
                span=None,
                replacement_text=rep_text,
            )
            if (edit_action != default_action or rep_text is not None)
            else None
        )
        return finding, override

    def _batch_add_manual(
        self, revision: FamilyRevision, action: dict
    ) -> FamilyRevision | None:
        raw_items = action.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise FamilyFilterError("Provide one or more spans to add")
        if len(raw_items) > 500:
            raise FamilyFilterError("Too many batch edits (max 500)")
        existing = effective_edits(revision)
        existing_exact = {(e.start_ms, e.end_ms, e.action) for e in existing}
        new_findings: list[Finding] = []
        new_overrides: list[Override] = []
        include_profanity = revision.include_profanity
        seen_new: set[tuple[int, int, str]] = set()
        for raw in raw_items:
            parsed = self._parse_batch_manual_entry(
                raw,
                duration=revision.evidence.duration_ms,
                existing=existing,
                existing_exact=existing_exact,
                seen_new=seen_new,
            )
            if parsed is None:
                continue
            finding, override = parsed
            new_findings.append(finding)
            if finding.category == "profanity":
                include_profanity = True
            if override is not None:
                new_overrides.append(override)
        if not new_findings:
            return None
        evidence = FamilyEvidence(
            mode=revision.evidence.mode,
            schema_version=revision.evidence.schema_version,
            source_sha256=revision.evidence.source_sha256,
            duration_ms=revision.evidence.duration_ms,
            audio_stream_index=revision.evidence.audio_stream_index,
            completed_categories=revision.evidence.completed_categories,
            findings=(*revision.evidence.findings, *new_findings),
        )
        return FamilyRevision(
            evidence=evidence,
            include_profanity=include_profanity,
            overrides=(*revision.overrides, *new_overrides),
        )

    @staticmethod
    def _build_word_timeline_from_words(
        words: list[TimedWord], revision: FamilyRevision
    ) -> WordTimeline:
        dur_sec = revision.evidence.duration_ms / 1000.0
        prev_start = 0.0
        timed_items: list[WordTiming] = []
        for word in sorted(words, key=lambda w: (w.start_ms, w.end_ms)):
            text = str(word.text).strip()
            if not text:
                continue
            w_start = max(prev_start, min(dur_sec, word.start_ms / 1000.0))
            w_end = max(w_start, min(dur_sec, word.end_ms / 1000.0))
            prev_start = w_start
            nyra = (
                {"start": w_start, "end": w_end}
                if word.aligned and w_start < w_end
                else None
            )
            timed_items.append(
                WordTiming(
                    text=text[:512],
                    start=w_start,
                    end=w_end,
                    nyraTiming=nyra,
                )
            )
        return WordTimeline(
            mode="family-filter-words",
            schema_version=1,
            source_sha256=revision.evidence.source_sha256,
            duration_ms=revision.evidence.duration_ms,
            audio_stream_index=revision.evidence.audio_stream_index,
            words=tuple(timed_items),
        )

    def get_transcribe_status(self, session_id: str) -> dict:
        self._entry(session_id)
        with _TRANSCRIBE_LOCK:
            job = _TRANSCRIBE_JOBS.get(session_id)
            if job is None:
                return {
                    "status": "idle",
                    "progress_pct": None,
                    "stage": None,
                    "error": None,
                    "word_count": None,
                }
            return dict(job)

    def start_session_audio_transcript(
        self,
        session_id: str,
        *,
        ffmpeg: Path,
        timing_python: Path | None = None,
        snapshot: Path | None = None,
        remote_asr_url: str | None = None,
        remote_asr_model: str = "crisperwhisper-2-small",
        remote_align_enabled: bool = True,
        fallback_local: bool = True,
        transcriber=None,
    ) -> dict:
        entry = self._entry(session_id)
        source_raw = entry.get("source_path")
        if not source_raw or not Path(source_raw).is_file():
            raise FamilyFilterError(
                "Attach an existing source MKV path to generate a transcript"
            )
        source = Path(source_raw)
        revision, _ = self._load_revision(entry)
        with _TRANSCRIBE_LOCK:
            current = _TRANSCRIBE_JOBS.get(session_id)
            if current and current.get("status") == "running":
                return dict(current)
            now = _utc_now()
            job = {
                "status": "running",
                "stage": "Starting fast audio transcription...",
                "progress_pct": 0.0,
                "error": None,
                "word_count": None,
                "started_at": now,
                "updated_at": now,
            }
            _TRANSCRIBE_JOBS[session_id] = job
            initial = dict(job)

        def _progress(done: int, total: int) -> None:
            pct = round(min(98.0, max(0.0, (done / max(1, total)) * 96.0)), 1)
            with _TRANSCRIBE_LOCK:
                if _TRANSCRIBE_JOBS.get(session_id) is job:
                    job["stage"] = "Transcribing audio track (skipping video scan)..."
                    job["progress_pct"] = pct
                    job["updated_at"] = _utc_now()

        def _worker() -> None:
            error_msg: str | None = None
            word_count: int | None = None
            final_status = "completed"
            try:
                revisions_dir = Path(entry["revisions_dir"])
                revisions_dir.mkdir(parents=True, exist_ok=True)
                attempt_dir = revisions_dir / f"audio-tx-{uuid4().hex[:8]}"
                attempt_dir.mkdir(parents=True, exist_ok=True)
                try:
                    if transcriber is not None:
                        words = transcriber(
                            source,
                            attempt_dir,
                            duration=revision.evidence.duration_ms,
                            audio_index=revision.evidence.audio_stream_index,
                            progress=_progress,
                        )
                    else:
                        analyzer = LocalMovieAnalysis(
                            ffmpeg=ffmpeg,
                            timing_python=timing_python,
                            snapshot=snapshot,
                            environment=tool_environment(),
                            stop=threading.Event(),
                            remote_asr_url=remote_asr_url,
                            remote_asr_model=remote_asr_model,
                            remote_align_enabled=remote_align_enabled,
                            fallback_local=fallback_local,
                        )
                        words = analyzer.transcribe(
                            source,
                            attempt_dir,
                            duration=revision.evidence.duration_ms,
                            audio_index=revision.evidence.audio_stream_index,
                            progress=_progress,
                        )
                finally:
                    shutil.rmtree(attempt_dir, ignore_errors=True)
                timeline = self._build_word_timeline_from_words(words, revision)
                words_target = revisions_dir / f"words-audio-{uuid4().hex[:6]}.json"
                write_record(words_target, timeline, compact=True)
                registry = self._load_registry()
                current_entry = registry.get(session_id)
                if current_entry is not None:
                    current_entry["words_path"] = str(words_target)
                    registry[session_id] = current_entry
                    self._save_registry(registry)
                word_count = len(timeline.words)
            except Exception as exc:
                final_status = "failed"
                error_msg = (
                    str(exc)
                    if isinstance(exc, FamilyFilterError)
                    else type(exc).__name__
                )
            with _TRANSCRIBE_LOCK:
                _TRANSCRIBE_JOBS[session_id] = {
                    **job,
                    "status": final_status,
                    "stage": (
                        f"Transcript ready ({word_count:,} words)"
                        if final_status == "completed" and word_count is not None
                        else "Transcript ready"
                        if final_status == "completed"
                        else "Transcription failed"
                    ),
                    "progress_pct": 100.0
                    if final_status == "completed"
                    else job["progress_pct"],
                    "word_count": word_count,
                    "error": error_msg,
                    "updated_at": _utc_now(),
                }

        threading.Thread(target=_worker, daemon=True).start()
        return initial

    def _set_profanity(self, revision: FamilyRevision, include: bool) -> FamilyRevision:
        enabled_ids = {
            row.finding_id
            for row in revision.evidence.findings
            if row.category != "profanity" or include
        }
        kept_overrides = tuple(
            ov
            for ov in revision.overrides
            if ov.finding_id is None or ov.finding_id in enabled_ids
        )
        return FamilyRevision(
            evidence=revision.evidence,
            include_profanity=include,
            overrides=kept_overrides,
        )

    def _toggle_tier(
        self,
        entry: dict,
        revision: FamilyRevision,
        tier: str,
        enabled: bool,
    ) -> FamilyRevision | None:
        metadata = _load_metadata_map(
            Path(entry["metadata_path"]) if entry.get("metadata_path") else None
        )
        target_ids = {
            row.finding_id
            for row in revision.evidence.findings
            if metadata.get(row.finding_id, {}).get("tier") == tier
            and revision.category_enabled(row.category)
        }
        if not target_ids:
            return None
        overrides = list(revision.overrides)
        for fid in sorted(target_ids):
            overrides.append(
                Override(
                    decision="restore"
                    if not enabled
                    else metadata[fid]["action"] or "mute",
                    finding_id=fid,
                    span=None,
                )
            )
        return FamilyRevision(
            evidence=revision.evidence,
            include_profanity=revision.include_profanity,
            overrides=tuple(overrides),
        )

    def revise_session(self, session_id: str, action: dict) -> dict:
        entry = self._entry(session_id)
        if action.get("op") == "undo":
            history = entry.get("history")
            if not isinstance(history, list) or not history:
                history = list(range(1, entry["current_version"] + 1))
            if len(history) > 1:
                history = history[:-1]
                entry["history"] = history
                entry["current_version"] = history[-1]
                registry = self._load_registry()
                registry[session_id] = entry
                self._save_registry(registry)
            detail = self.get_session_detail(session_id)
            detail["swallowed_count"] = 0
            detail["swallowed_ids"] = []
            return detail

        revision, _ = self._load_revision(entry)
        updated, swallowed_ids = self._build_next_revision(entry, revision, action)
        if updated is None:
            detail = self.get_session_detail(session_id)
            detail["swallowed_count"] = 0
            detail["swallowed_ids"] = []
            return detail
        detail = self._commit_revision(entry, updated)
        detail["swallowed_count"] = len(swallowed_ids)
        detail["swallowed_ids"] = swallowed_ids
        return detail

    def _load_or_separate_preview_stems(
        self,
        *,
        stem_dir: Path,
        source: Path,
        start_ms: int,
        duration_ms: int,
        audio_index: int,
        ffmpeg: Path,
        ffprobe: Path | None,
        stem_options,
    ):
        import numpy as np
        import soundfile as sf

        from mkv_episode_matcher.media.family_audio_stem import (
            _channel_groups_for_slice,
            resample_and_fit,
            resolve_layout_spec,
        )

        orig_wav = stem_dir / "orig.wav"
        voc_wav = stem_dir / "vocals.wav"
        inst_wav = stem_dir / "inst.wav"
        if all(
            p.is_file() and p.stat().st_size > 0 for p in (orig_wav, voc_wav, inst_wav)
        ):
            orig, sr = sf.read(orig_wav, dtype="float32", always_2d=True)
            voc, _ = sf.read(voc_wav, dtype="float32", always_2d=True)
            inst, _ = sf.read(inst_wav, dtype="float32", always_2d=True)
            return orig, voc, inst, int(sr)

        stem_dir.mkdir(parents=True, exist_ok=True)
        tmp_orig = stem_dir / f"orig-{uuid4().hex[:6]}.partial.wav"
        extract_cmd = [
            str(ffmpeg),
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-ss",
            _fmt_sec(start_ms),
            "-t",
            _fmt_sec(duration_ms),
            "-i",
            str(source),
            "-map",
            f"0:{audio_index}",
            "-vn",
            "-sn",
            "-dn",
            "-c:a",
            "pcm_f32le",
            str(tmp_orig),
        ]
        proc = subprocess.run(
            extract_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not tmp_orig.is_file():
            tmp_orig.unlink(missing_ok=True)
            return None
        orig, sr_raw = sf.read(tmp_orig, dtype="float32", always_2d=True)
        sr = int(sr_raw)
        channel_layout = _probe_audio_layout(ffprobe, source, audio_index)
        layout = resolve_layout_spec(orig.shape[1], channel_layout)
        groups = _channel_groups_for_slice(layout, stem_options.surround_mode)
        separated = stem_options.separator.separate_batch([
            (orig[:, list(g)], sr) for g in groups
        ])
        if len(separated) != len(groups):
            tmp_orig.unlink(missing_ok=True)
            return None
        voc = np.zeros_like(orig, dtype=np.float32)
        inst = orig.copy().astype(np.float32, copy=True)
        for (v_raw, i_raw, stem_sr), group in zip(separated, groups, strict=True):
            voc[:, list(group)] = resample_and_fit(
                v_raw, stem_sr, sr, orig.shape[0], target_channels=len(group)
            )
            inst[:, list(group)] = resample_and_fit(
                i_raw, stem_sr, sr, orig.shape[0], target_channels=len(group)
            )
        tmp_voc = stem_dir / f"voc-{uuid4().hex[:6]}.partial.wav"
        tmp_inst = stem_dir / f"inst-{uuid4().hex[:6]}.partial.wav"
        sf.write(tmp_voc, voc, sr, format="WAV", subtype="FLOAT")
        sf.write(tmp_inst, inst, sr, format="WAV", subtype="FLOAT")
        tmp_orig.replace(orig_wav)
        tmp_voc.replace(voc_wav)
        tmp_inst.replace(inst_wav)
        return orig, voc, inst, sr

    @staticmethod
    def _preview_stem_bounds(
        start_ms: int,
        end_ms: int,
        stem_options,
        *,
        movie_duration_ms: int | None = None,
        pad_ms: int = 6000,
    ) -> tuple[int, int]:
        specs = (
            getattr(stem_options.word_replacer, "specs", ())
            if stem_options is not None and stem_options.word_replacer is not None
            else ()
        )
        overlapping = [s for s in specs if s.end_ms > start_ms and s.start_ms < end_ms]
        if not overlapping:
            return start_ms, end_ms
        cap = movie_duration_ms if movie_duration_ms is not None else end_ms + 35_000
        pad_start = max(0, start_ms - pad_ms)
        pad_end = min(cap, end_ms + pad_ms)
        for spec in overlapping:
            for r_start, r_end in getattr(spec, "voice_ref_spans", ()):
                lo = max(0, max(spec.start_ms - 35_000, r_start - 500))
                hi = min(cap, min(spec.end_ms + 35_000, r_end + 500))
                pad_start = min(pad_start, lo)
                pad_end = max(pad_end, hi)
        return pad_start, max(pad_start + 1, pad_end)

    def _build_stem_preview_audio(
        self,
        *,
        session_id: str,
        source: Path,
        start_ms: int,
        end_ms: int,
        audio_index: int,
        edits: tuple[Edit, ...],
        ffmpeg: Path,
        ffprobe: Path | None,
        stem_options,
        movie_duration_ms: int | None = None,
    ) -> Path | None:
        if stem_options is None or stem_options.separator is None:
            return None
        mutes_ms = _clip_relative_mutes_ms(edits, start_ms, end_ms)
        if not mutes_ms:
            return None
        pad_start_ms, pad_end_ms = self._preview_stem_bounds(
            start_ms, end_ms, stem_options, movie_duration_ms=movie_duration_ms
        )
        pad_duration_ms = pad_end_ms - pad_start_ms
        try:
            import numpy as np
            import soundfile as sf

            from mkv_episode_matcher.core.external_ai import ExternalAIError
            from mkv_episode_matcher.media.family_audio_stem import (
                apply_ramped_vocal_mute,
            )

            sep_tag = (
                getattr(stem_options.separator, "model_filename", None)
                or getattr(stem_options.separator, "model", None)
                or getattr(stem_options.separator, "model_name", None)
                or type(stem_options.separator).__name__
            )
            window_key = hashlib.sha256(
                f"{session_id}:{pad_start_ms}:{pad_end_ms}:{audio_index}:"
                f"{stem_options.surround_mode}:{sep_tag}".encode()
            ).hexdigest()[:24]
            loaded = self._load_or_separate_preview_stems(
                stem_dir=self.preview_cache / "stems" / window_key,
                source=source,
                start_ms=pad_start_ms,
                duration_ms=pad_duration_ms,
                audio_index=audio_index,
                ffmpeg=ffmpeg,
                ffprobe=ffprobe,
                stem_options=stem_options,
            )
            if loaded is None:
                return None
            orig, voc, inst, sr = loaded
            shift_ms = start_ms - pad_start_ms
            offset_samples = max(0, round(shift_ms * sr / 1000))
            clip_len = max(1, round((end_ms - start_ms) * sr / 1000))
            mutes_samples = [
                (
                    max(0, round((shift_ms + s_ms) * sr / 1000)),
                    min(orig.shape[0], round((shift_ms + e_ms) * sr / 1000)),
                )
                for s_ms, e_ms in mutes_ms
            ]
            if stem_options.word_replacer is not None and hasattr(
                stem_options.word_replacer, "clear_outcomes"
            ):
                stem_options.word_replacer.clear_outcomes()
            mixed = apply_ramped_vocal_mute(
                voc,
                inst,
                orig,
                mutes_samples,
                sr,
                fade_ms=stem_options.fade_ms,
                boundary_fade_ms=0,
                word_replacer=stem_options.word_replacer,
                window_start_sample=round(pad_start_ms * sr / 1000),
            )
            trimmed = mixed[offset_samples : offset_samples + clip_len]
            if trimmed.shape[0] < clip_len:
                pad_rows = clip_len - trimmed.shape[0]
                trimmed = np.pad(trimmed, ((0, pad_rows), (0, 0)), mode="constant")
            self.preview_cache.mkdir(parents=True, exist_ok=True)
            out_wav = self.preview_cache / f"preview-audio-{uuid4().hex[:8]}.wav"
            sf.write(out_wav, trimmed, sr, format="WAV", subtype="FLOAT")
            return out_wav
        except (
            FamilyFilterError,
            ExternalAIError,
            OSError,
            ValueError,
            RuntimeError,
            subprocess.SubprocessError,
        ):
            return None

    def _preview_cache_keys(
        self,
        session_id: str,
        *,
        digest: str,
        start_ms: int,
        end_ms: int,
        mode: Literal["original", "edited"],
        edits: tuple[Edit, ...],
        stem_options,
        default_transition: SkipTransition = "cut",
        default_transition_ms: int = 500,
    ) -> tuple[str, str, bool, bool]:
        has_mute = bool(_clip_relative_mutes_ms(edits, start_ms, end_ms))
        want_stem = (
            mode == "edited"
            and has_mute
            and stem_options is not None
            and stem_options.separator is not None
        )
        tr_sig = (
            f"{default_transition}:{default_transition_ms}|"
            + "|".join(
                f"{e.start_ms}-{e.end_ms}:{e.transition or ''}:{e.transition_ms or ''}"
                for e in edits
                if e.action == "skip" and e.end_ms > start_ms and e.start_ms < end_ms
            )
            if mode == "edited"
            else ""
        )
        full_key = hashlib.sha256(
            f"{session_id}:{digest}:{start_ms}:{end_ms}:{mode}:full:{tr_sig}".encode()
        ).hexdigest()[:24]
        replacer_specs = (
            getattr(stem_options.word_replacer, "specs", ())
            if want_stem and stem_options.word_replacer is not None
            else ()
        )
        rep_sig = "|".join(
            f"{s.start_ms}-{s.end_ms}:{s.replacement_text}:"
            f"{','.join(f'{a}-{b}' for a, b in getattr(s, 'voice_ref_spans', ()))}"
            for s in replacer_specs
        )
        stem_key = (
            hashlib.sha256(
                f"{session_id}:{digest}:{start_ms}:{end_ms}:{mode}:stem:"
                f"{stem_options.surround_mode}:{stem_options.fade_ms}:{rep_sig}:{tr_sig}".encode()
            ).hexdigest()[:24]
            if want_stem
            else full_key
        )
        return full_key, stem_key, has_mute, want_stem

    @staticmethod
    def _build_preview_meta(
        *,
        mode: Literal["original", "edited"],
        has_mute: bool,
        used_stem: bool,
        stem_options,
    ) -> dict[str, object]:
        if mode == "original":
            return {"audio_mode": "original", "detail": "Original source audio"}
        if used_stem:
            outcomes = (
                tuple(getattr(stem_options.word_replacer, "last_outcomes", ()))
                if stem_options is not None and stem_options.word_replacer is not None
                else ()
            )
            if any(o.get("used_replacement") is True for o in outcomes):
                detail = "; ".join(
                    str(o.get("reason") or "") for o in outcomes if o.get("reason")
                )
                return {
                    "audio_mode": "word_replace",
                    "detail": detail[:240] or "F5-TTS word replacement applied",
                    "outcomes": list(outcomes),
                }
            if outcomes:
                detail = "; ".join(
                    str(o.get("reason") or "") for o in outcomes if o.get("reason")
                )
                return {
                    "audio_mode": "stem_mute_fallback",
                    "detail": detail[:240] or "Fell back to vocal-stem mute",
                    "outcomes": list(outcomes),
                }
            surround_mode = (
                str(getattr(stem_options, "surround_mode", "front_lcr"))
                if stem_options is not None
                else "front_lcr"
            )
            if surround_mode == "center_only":
                mode_detail = "Vocal-stem mute (Center only — switch to Front L+C+R if voice bleeds)"
            elif surround_mode == "full_mix":
                mode_detail = "Vocal-stem mute (All non-LFE, music & SFX kept)"
            else:
                mode_detail = "Vocal-stem mute (Front L+C+R, music & SFX kept)"
            return {
                "audio_mode": "stem_mute",
                "detail": mode_detail,
                "outcomes": [],
            }
        if has_mute:
            return {
                "audio_mode": "full_mute",
                "detail": "Full-track mute (stem separator unavailable or off)",
                "outcomes": [],
            }
        return {
            "audio_mode": "edited",
            "detail": "Edited clip (no mute in window)",
            "outcomes": [],
        }

    @staticmethod
    def _write_preview_meta(cached_mp4: Path, meta: dict[str, object]) -> None:
        meta_path = cached_mp4.with_suffix(".meta.json")
        partial = meta_path.with_name(f"{meta_path.stem}-{uuid4().hex[:6]}.partial")
        try:
            partial.write_text(json.dumps(meta), encoding="utf-8")
            partial.replace(meta_path)
        except OSError:
            partial.unlink(missing_ok=True)

    @staticmethod
    def _read_preview_meta(cached_mp4: Path) -> dict[str, object] | None:
        meta_path = cached_mp4.with_suffix(".meta.json")
        if not meta_path.is_file():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def get_preview_meta(
        self,
        session_id: str,
        *,
        start_ms: int,
        end_ms: int,
        mode: Literal["original", "edited"],
        stem_options=None,
        default_transition: SkipTransition = "cut",
        default_transition_ms: int = 500,
    ) -> dict[str, object]:
        entry = self._entry(session_id)
        revision, digest = self._load_revision(entry)
        duration = revision.evidence.duration_ms
        if not 0 <= start_ms < end_ms <= duration or end_ms - start_ms > MAX_PREVIEW_MS:
            raise FamilyFilterError("Preview clip must be between 1ms and 45 seconds")
        if mode == "original":
            return {"audio_mode": "original", "detail": "Original source audio"}
        edits = effective_edits(revision)
        full_key, stem_key, _has_mute, want_stem = self._preview_cache_keys(
            session_id,
            digest=digest,
            start_ms=start_ms,
            end_ms=end_ms,
            mode=mode,
            edits=edits,
            stem_options=stem_options,
            default_transition=default_transition,
            default_transition_ms=default_transition_ms,
        )
        candidates = (
            (stem_key, full_key) if want_stem and stem_key != full_key else (full_key,)
        )
        for key in candidates:
            mp4 = self.preview_cache / f"{key}.mp4"
            meta = self._read_preview_meta(mp4)
            if meta is not None:
                return meta
        for key in candidates:
            mp4 = self.preview_cache / f"{key}.mp4"
            if mp4.is_file() and mp4.stat().st_size > 0:
                return {"audio_mode": "cached", "detail": "Cached edited preview"}
        return {"audio_mode": "pending", "detail": "Preview not rendered yet"}

    def render_preview_clip(
        self,
        session_id: str,
        *,
        start_ms: int,
        end_ms: int,
        mode: Literal["original", "edited"],
        ffmpeg: Path,
        ffprobe: Path | None = None,
        stem_options=None,
        default_transition: SkipTransition = "cut",
        default_transition_ms: int = 500,
    ) -> Path:
        entry = self._entry(session_id)
        source = _require_source_mkv(entry)
        revision, digest = self._load_revision(entry)
        duration = revision.evidence.duration_ms
        if not 0 <= start_ms < end_ms <= duration or end_ms - start_ms > MAX_PREVIEW_MS:
            raise FamilyFilterError("Preview clip must be between 1ms and 45 seconds")
        edits = effective_edits(revision)
        full_key, stem_key, has_mute, want_stem = self._preview_cache_keys(
            session_id,
            digest=digest,
            start_ms=start_ms,
            end_ms=end_ms,
            mode=mode,
            edits=edits,
            stem_options=stem_options,
            default_transition=default_transition,
            default_transition_ms=default_transition_ms,
        )
        self.preview_cache.mkdir(parents=True, exist_ok=True)
        early = self.preview_cache / f"{stem_key if want_stem else full_key}.mp4"
        if early.is_file() and early.stat().st_size > 0:
            return early

        audio_wav = (
            self._build_stem_preview_audio(
                session_id=session_id,
                source=source,
                start_ms=start_ms,
                end_ms=end_ms,
                audio_index=revision.evidence.audio_stream_index,
                edits=edits,
                ffmpeg=ffmpeg,
                ffprobe=ffprobe,
                stem_options=stem_options,
                movie_duration_ms=duration,
            )
            if want_stem
            else None
        )
        cached = self.preview_cache / f"{stem_key if audio_wav else full_key}.mp4"
        if cached.is_file() and cached.stat().st_size > 0:
            if audio_wav is not None:
                audio_wav.unlink(missing_ok=True)
            return cached
        self._encode_preview_mp4(
            cached=cached,
            source=source,
            start_ms=start_ms,
            end_ms=end_ms,
            audio_index=revision.evidence.audio_stream_index,
            edits=edits,
            mode=mode,
            ffmpeg=ffmpeg,
            audio_wav=audio_wav,
            default_transition=default_transition,
            default_transition_ms=default_transition_ms,
        )
        self._write_preview_meta(
            cached,
            self._build_preview_meta(
                mode=mode,
                has_mute=has_mute,
                used_stem=audio_wav is not None,
                stem_options=stem_options,
            ),
        )
        return cached

    def _encode_preview_mp4(
        self,
        *,
        cached: Path,
        source: Path,
        start_ms: int,
        end_ms: int,
        audio_index: int,
        edits: tuple[Edit, ...],
        mode: Literal["original", "edited"],
        ffmpeg: Path,
        audio_wav: Path | None,
        default_transition: SkipTransition = "cut",
        default_transition_ms: int = 500,
    ) -> None:
        partial = cached.with_name(f"{cached.stem}-{uuid4().hex[:6]}.partial.mp4")
        command = [
            str(ffmpeg),
            *_preview_ffmpeg_args(
                source,
                partial,
                start_ms=start_ms,
                end_ms=end_ms,
                audio_index=audio_index,
                edits=edits,
                mode=mode,
                replacement_audio_wav=audio_wav,
                default_transition=default_transition,
                default_transition_ms=default_transition_ms,
            ),
        ]
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            partial.unlink(missing_ok=True)
            raise FamilyFilterError("Could not render clip preview") from exc
        finally:
            if audio_wav is not None:
                audio_wav.unlink(missing_ok=True)
        if result.returncode != 0 or not partial.is_file():
            partial.unlink(missing_ok=True)
            raise FamilyFilterError("FFmpeg failed to render the clip preview")
        partial.replace(cached)

    def render_waveform(
        self,
        session_id: str,
        *,
        start_ms: int,
        end_ms: int,
        bins: int,
        ffmpeg: Path,
    ) -> dict:
        entry = self._entry(session_id)
        revision, _ = self._load_revision(entry)
        duration = revision.evidence.duration_ms
        if not 0 <= start_ms < end_ms <= duration or end_ms - start_ms > 60_000:
            raise FamilyFilterError(
                "Waveform window must be between 1ms and 60 seconds"
            )
        if not 40 <= bins <= 800:
            raise FamilyFilterError("Waveform bins must be between 40 and 800")
        source_raw = entry.get("source_path")
        if not source_raw:
            return {"start_ms": start_ms, "end_ms": end_ms, "peaks": []}
        source = Path(source_raw)
        if not source.is_file():
            return {"start_ms": start_ms, "end_ms": end_ms, "peaks": []}
        cache_key = hashlib.sha256(
            f"{session_id}:{start_ms}:{end_ms}:{bins}".encode()
        ).hexdigest()[:24]
        self.preview_cache.mkdir(parents=True, exist_ok=True)
        cached = self.preview_cache / f"wave-{cache_key}.json"
        if cached.is_file() and cached.stat().st_size > 0:
            try:
                return json.loads(cached.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        command = [
            str(ffmpeg),
            "-v",
            "error",
            "-nostdin",
            "-ss",
            _fmt_sec(start_ms),
            "-t",
            _fmt_sec(end_ms - start_ms),
            "-i",
            str(source),
            "-map",
            f"0:{revision.evidence.audio_stream_index}",
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "s16le",
            "pipe:1",
        ]
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FamilyFilterError("Could not compute audio waveform") from exc
        if result.returncode != 0 or not result.stdout:
            raise FamilyFilterError("FFmpeg failed to compute audio waveform")
        payload = {
            "start_ms": start_ms,
            "end_ms": end_ms,
            "peaks": _compute_peaks(result.stdout, bins),
        }
        temp = self.preview_cache / f"wave-{cache_key}-{uuid4().hex[:6]}.partial.json"
        temp.write_text(json.dumps(payload), encoding="utf-8")
        temp.replace(cached)
        return payload

    def render_audio_snippet(
        self,
        session_id: str,
        *,
        start_ms: int,
        end_ms: int,
        ffmpeg: Path,
    ) -> Path:
        entry = self._entry(session_id)
        source = _require_source_mkv(entry)
        revision, _ = self._load_revision(entry)
        duration = revision.evidence.duration_ms
        if not 0 <= start_ms < end_ms <= duration or end_ms - start_ms > 15_000:
            raise FamilyFilterError("Audio snippet must be between 1ms and 15 seconds")
        snippet_dir = self.preview_cache / "snippets"
        snippet_dir.mkdir(parents=True, exist_ok=True)
        cache_key = hashlib.sha256(
            f"{session_id}:{start_ms}:{end_ms}:{revision.evidence.audio_stream_index}".encode()
        ).hexdigest()[:24]
        cached = snippet_dir / f"snip-{cache_key}.wav"
        if cached.is_file() and cached.stat().st_size > 0:
            return cached
        partial = snippet_dir / f"snip-{cache_key}-{uuid4().hex[:6]}.partial.wav"
        command = [
            str(ffmpeg),
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-ss",
            _fmt_sec(start_ms),
            "-t",
            _fmt_sec(end_ms - start_ms),
            "-i",
            str(source),
            "-map",
            f"0:{revision.evidence.audio_stream_index}",
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            "24000",
            "-c:a",
            "pcm_s16le",
            str(partial),
        ]
        try:
            proc = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            partial.unlink(missing_ok=True)
            raise FamilyFilterError("Could not extract audio snippet") from exc
        if proc.returncode != 0 or not partial.is_file() or partial.stat().st_size == 0:
            partial.unlink(missing_ok=True)
            raise FamilyFilterError("FFmpeg failed to extract audio snippet")
        partial.replace(cached)
        return cached

    def align_window(
        self,
        session_id: str,
        *,
        start_ms: int,
        end_ms: int,
        padding_ms: int = 60_000,
        ffmpeg: Path,
        timing_python: Path | None = None,
        snapshot: Path | None = None,
        remote_asr_url: str | None = None,
        remote_align_enabled: bool = True,
        fallback_local: bool = True,
    ) -> dict:
        entry = self._entry(session_id)
        source_raw = entry.get("source_path")
        words_raw = entry.get("words_path")
        if not source_raw or not Path(source_raw).is_file():
            raise FamilyFilterError(
                "Attach an existing source MKV path to run Nyra alignment"
            )
        if not words_raw or not Path(words_raw).is_file():
            raise FamilyFilterError("The word timeline file is unavailable")
        if not 0 <= padding_ms <= 120_000:
            raise FamilyFilterError("Alignment padding must be between 0 and 120s")
        timeline, _ = load_record(Path(words_raw), WordTimeline)
        if not 0 <= start_ms < end_ms <= timeline.duration_ms:
            raise FamilyFilterError("Alignment range falls outside the movie")
        words = [
            TimedWord(
                row.text,
                round(row.start * 1000),
                round(row.end * 1000),
                row.aligned,
            )
            for row in timeline.words
        ]
        before_aligned = sum(word.aligned for word in words)
        worker = LocalMovieAnalysis(
            ffmpeg=ffmpeg,
            timing_python=timing_python,
            snapshot=snapshot,
            environment=tool_environment(),
            stop=threading.Event(),
            remote_asr_url=remote_asr_url,
            remote_align_enabled=remote_align_enabled,
            fallback_local=fallback_local,
        )
        revisions_dir = Path(entry["revisions_dir"])
        revisions_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="family-ui-align-", dir=revisions_dir) as tmp:
            refined_words = worker.align_spans(
                Path(source_raw),
                Path(tmp),
                duration=timeline.duration_ms,
                audio_index=timeline.audio_stream_index,
                words=words,
                spans=[(start_ms, end_ms)],
                padding_ms=padding_ms,
            )
        after_aligned = sum(word.aligned for word in refined_words)
        updated_rows = []
        for word in refined_words:
            s_sec, e_sec = word.start_ms / 1000, word.end_ms / 1000
            item: dict = {"text": word.text, "start": s_sec, "end": e_sec}
            if word.aligned:
                item["nyraTiming"] = {"start": s_sec, "end": e_sec}
            updated_rows.append(item)
        refined = WordTimeline.model_validate({
            "mode": "family-filter-words",
            "schema_version": 1,
            "source_sha256": timeline.source_sha256,
            "duration_ms": timeline.duration_ms,
            "audio_stream_index": timeline.audio_stream_index,
            "words": updated_rows,
        })
        next_num = 1
        words_out = revisions_dir / f"words-v{next_num}.json"
        while words_out.exists():
            next_num += 1
            words_out = revisions_dir / f"words-v{next_num}.json"
        write_record(words_out, refined, compact=True)
        entry["words_path"] = str(words_out)
        registry = self._load_registry()
        registry[session_id] = entry
        self._save_registry(registry)
        detail = self.get_session_detail(session_id)
        detail["aligned_added"] = after_aligned - before_aligned
        detail["aligned_total"] = after_aligned
        return detail

    def merge_evidence(self, session_id: str, *, evidence_path: Path) -> dict:
        entry = self._entry(session_id)
        incoming, _ = load_record(evidence_path.resolve(strict=True), FamilyEvidence)
        revision, _ = self._load_revision(entry)
        base = revision.evidence
        binding = ("source_sha256", "duration_ms", "audio_stream_index")
        if any(getattr(incoming, key) != getattr(base, key) for key in binding):
            raise FamilyFilterError(
                "Visual evidence must match the exact same source MKV and track"
            )
        existing_ids = {row.finding_id for row in base.findings}
        new_findings = [
            row for row in incoming.findings if row.finding_id not in existing_ids
        ]
        if len(base.findings) + len(new_findings) > 5000:
            raise FamilyFilterError("Merged findings exceed the 5000-finding limit")
        completed = list(base.completed_categories)
        for cat in incoming.completed_categories:
            if cat not in completed:
                completed.append(cat)
        merged_evidence = FamilyEvidence(
            mode=base.mode,
            schema_version=base.schema_version,
            source_sha256=base.source_sha256,
            duration_ms=base.duration_ms,
            audio_stream_index=base.audio_stream_index,
            completed_categories=tuple(completed),
            findings=(*base.findings, *new_findings),
        )
        updated = FamilyRevision(
            evidence=merged_evidence,
            include_profanity=revision.include_profanity,
            overrides=revision.overrides,
        )
        detail = self._commit_revision(entry, updated)
        detail["added_findings"] = len(new_findings)
        return detail

    def build_family_plan(
        self,
        session_id: str,
        *,
        disc_fingerprint: str | None = None,
        content_hash: str | None = None,
        title_index: int | None = None,
        media_title: str | None = None,
        media_year: int | None = None,
        catalogue_store=None,
    ) -> dict[str, object]:
        entry = self._entry(session_id)
        revision, digest = self._load_revision(entry)
        source_path = Path(entry["source_path"]) if entry.get("source_path") else None
        binding = extract_disc_binding_from_source_path(
            source_path, catalogue_store=catalogue_store
        )
        resolved_fp = (
            (disc_fingerprint or "").strip().lower()
            or entry.get("disc_fingerprint")
            or (binding.disc_fingerprint if binding else None)
        )
        if not resolved_fp:
            raise FamilyPlanError(
                "Enter a 16-hex disc fingerprint or attach a rip-staged MKV first"
            )
        resolved_hash = (
            (content_hash or "").strip().upper()
            or entry.get("content_hash")
            or (binding.content_hash if binding else None)
        )
        resolved_title_idx = (
            title_index
            if isinstance(title_index, int)
            else entry.get("title_index")
            if isinstance(entry.get("title_index"), int)
            else (binding.title_index if binding else None)
        )
        sug_title, sug_year, _ = _suggest_jellyfin_fields(entry["label"], "general")
        resolved_title = (
            (media_title or "").strip()
            or (binding.release_name if binding and binding.release_name else None)
            or sug_title
        )
        resolved_year = media_year
        if resolved_year is None and sug_year.isdigit():
            parsed_year = int(sug_year)
            if 1880 <= parsed_year <= 2100:
                resolved_year = parsed_year
        metadata = _load_metadata_map(
            Path(entry["metadata_path"]) if entry.get("metadata_path") else None
        )
        return build_family_plan_payload(
            revision,
            revision_sha256=digest,
            disc_fingerprint=resolved_fp,
            content_hash=resolved_hash,
            title_index=resolved_title_idx,
            source_file=binding.source_file if binding else None,
            segment_map=binding.segment_map if binding else (),
            media_type=binding.media_type if binding else None,
            media_title=resolved_title,
            media_year=resolved_year,
            metadata_map=metadata,
        )

    def apply_family_plan_to_session(
        self, session_id: str, plan: dict[str, object]
    ) -> dict:
        entry = self._entry(session_id)
        revision, _ = self._load_revision(entry)
        updated = revision_from_family_plan(
            plan,
            source_sha256=revision.evidence.source_sha256,
            duration_ms=revision.evidence.duration_ms,
            audio_stream_index=revision.evidence.audio_stream_index,
        )
        if not entry.get("disc_fingerprint") and isinstance(
            plan.get("disc_fingerprint"), str
        ):
            entry["disc_fingerprint"] = plan["disc_fingerprint"].strip().lower()
        if not entry.get("content_hash") and isinstance(plan.get("content_hash"), str):
            entry["content_hash"] = plan["content_hash"].strip().upper()
        if entry.get("title_index") is None and isinstance(
            plan.get("title_index"), int
        ):
            entry["title_index"] = plan["title_index"]
        return self._commit_revision(entry, updated)

    def open_session_from_family_plan(
        self,
        *,
        label: str,
        source_path: Path,
        plan: dict[str, object],
        ffprobe: Path,
        disc_fingerprint: str | None = None,
        content_hash: str | None = None,
        title_index: int | None = None,
        catalogue_store=None,
        library_relative: str | None = None,
    ) -> dict:
        clean_label = label.strip()[:120]
        if not clean_label:
            raise FamilyFilterError("Enter a label for the review session")
        source_resolved = source_path.resolve(strict=True)
        if not source_resolved.is_file() or source_resolved.suffix.lower() != ".mkv":
            raise FamilyFilterError("Select an existing local MKV file")
        probe_payload = _probe(ffprobe, source_resolved)
        fmt_duration = probe_payload.get("format", {}).get("duration")
        if fmt_duration is None:
            raise FamilyFilterError("Could not read duration from the source MKV")
        duration_ms = round(float(fmt_duration) * 1000)
        audio_streams = [
            row
            for row in probe_payload.get("streams", [])
            if row.get("codec_type") == "audio"
        ]
        non_commentary = [
            row
            for row in audio_streams
            if not row.get("disposition", {}).get("comment")
            and not re.search(
                r"descript|visually impaired|commentary",
                str(row.get("tags", {}).get("title", "")),
                re.I,
            )
        ]
        defaults = [
            row
            for row in (non_commentary or audio_streams)
            if row.get("disposition", {}).get("default")
        ]
        chosen_streams = defaults or non_commentary or audio_streams
        if not chosen_streams:
            raise FamilyFilterError("Source MKV has no audio stream")
        audio_index = int(chosen_streams[0]["index"])
        hasher = hashlib.sha256()
        with source_resolved.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(block)
        source_sha256 = hasher.hexdigest()
        revision = revision_from_family_plan(
            plan,
            source_sha256=source_sha256,
            duration_ms=duration_ms,
            audio_stream_index=audio_index,
        )
        binding = extract_disc_binding_from_source_path(
            source_resolved, catalogue_store=catalogue_store
        )
        session_id = f"fam-{uuid4().hex[:12]}"
        revisions_dir = self.revisions_root / session_id
        revisions_dir.mkdir(parents=True, exist_ok=False)
        write_record(revisions_dir / "revision-v1.json", revision)
        entry = {
            "session_id": session_id,
            "label": clean_label,
            "words_path": None,
            "evidence_path": None,
            "metadata_path": None,
            "source_path": str(source_resolved),
            "revisions_dir": str(revisions_dir),
            "current_version": 1,
            "max_version": 1,
            "history": [1],
            "created_at": _utc_now(),
            "disc_fingerprint": (
                (disc_fingerprint or "").strip().lower()
                or (
                    str(plan["disc_fingerprint"]).strip().lower()
                    if isinstance(plan.get("disc_fingerprint"), str)
                    else None
                )
                or (binding.disc_fingerprint if binding else None)
            ),
            "content_hash": (
                (content_hash or "").strip().upper()
                or (
                    str(plan["content_hash"]).strip().upper()
                    if isinstance(plan.get("content_hash"), str)
                    else None
                )
                or (binding.content_hash if binding else None)
            ),
            "title_index": (
                title_index
                if isinstance(title_index, int)
                else plan.get("title_index")
                if isinstance(plan.get("title_index"), int)
                else (binding.title_index if binding else None)
            ),
        }
        safe_rel = _safe_library_relative(library_relative)
        if safe_rel is not None:
            entry["library_relative"] = safe_rel
        registry = self._load_registry()
        registry[session_id] = entry
        self._save_registry(registry)
        return self.get_session_detail(session_id)

    def _lookup_render_history(
        self, entry: dict, pipeline_store
    ) -> dict[str, str | int | None] | None:
        if pipeline_store is None:
            return None
        source_raw = entry.get("source_path")
        binding = extract_disc_binding_from_source_path(
            Path(source_raw) if source_raw else None
        )
        disc_fp = entry.get("disc_fingerprint") or (
            binding.disc_fingerprint if binding else None
        )
        title_idx = entry.get("title_index")
        if title_idx is None and binding is not None:
            title_idx = binding.title_index
        if not disc_fp or title_idx is None:
            return None
        try:
            history_map = pipeline_store.catalogue_title_history(str(disc_fp).lower())
        except Exception:
            return None
        row = history_map.get(int(title_idx))
        return row if isinstance(row, dict) else None

    def _resolve_render_suggestions(
        self,
        entry: dict,
        *,
        tier: str,
        movie_root: Path | None,
        movie_ok: bool,
        tv_root: Path | None,
        tv_ok: bool,
        pipeline_store=None,
    ) -> tuple[Literal["movie", "tv"], str, str, int | None, str | None, str | None]:
        history = self._lookup_render_history(entry, pipeline_store)
        rel_str = _safe_library_relative(entry.get("library_relative")) or (
            _safe_library_relative(history.get("library_relative")) if history else None
        )
        rel_parts = PurePosixPath(rel_str).parts if rel_str else ()

        hist_ep = history.get("episode_id") if history else None
        ep_match = (
            _EPISODE_IN_TEXT_RE.fullmatch(hist_ep.strip())
            if isinstance(hist_ep, str)
            else None
        )
        if ep_match is None and len(rel_parts) >= 3:
            if re.fullmatch(r"(?i)season\s+\d{1,2}", rel_parts[1]):
                ep_match = _EPISODE_IN_TEXT_RE.search(rel_parts[-1])

        if ep_match is not None and (
            (history and isinstance(history.get("series_name"), str))
            or len(rel_parts) >= 3
        ):
            raw_series = (
                str(history["series_name"]).strip()
                if history
                and isinstance(history.get("series_name"), str)
                and str(history["series_name"]).strip()
                else rel_parts[0]
            )
            cleaned_series = strip_jellyfin_version_suffix(raw_series) or raw_series
            try:
                sug_title = sanitize_media_component(cleaned_series)
            except OrganizationPlanError:
                sug_title = cleaned_series
            sug_season = int(ep_match.group(2))
            sug_episode_id = ep_match.group(1).upper()
            matched_tv = (
                _find_existing_tv_folder(Path(tv_root), sug_title)
                if tv_ok and tv_root is not None
                else None
            )
            return "tv", sug_title, "", sug_season, sug_episode_id, matched_tv

        if len(rel_parts) >= 2:
            sug_title, sug_year, _ = _suggest_jellyfin_fields(rel_parts[0], tier)
            hist_year = history.get("movie_year") if history else None
            if (
                not sug_year
                and isinstance(hist_year, int)
                and not isinstance(hist_year, bool)
                and 1880 <= hist_year <= 2100
            ):
                folder_exists = bool(
                    movie_ok
                    and movie_root is not None
                    and (Path(movie_root) / rel_parts[0]).is_dir()
                )
                if not folder_exists:
                    sug_year = str(hist_year)
        else:
            sug_title, sug_year, _ = _suggest_jellyfin_fields(entry["label"], tier)

        matched_folder: str | None = None
        if movie_ok and movie_root is not None:
            matched = _find_existing_movie_folder(Path(movie_root), sug_title, sug_year)
            if matched is not None:
                matched_folder, sug_title, sug_year = matched
        return "movie", sug_title, sug_year, None, None, matched_folder

    def get_render_options(
        self,
        session_id: str,
        *,
        ffprobe: Path | None,
        config,
        profile_store,
        handbrake_available: bool,
        pipeline_store=None,
    ) -> dict:
        entry = self._entry(session_id)
        height, field_order = _probe_video_shape(ffprobe, entry.get("source_path"))
        stored = list(profile_store.list())
        tier = _resolution_tier(height)
        default_id = _default_handbrake_profile_id(
            config, tier, [item.profile_id for item in stored]
        )
        default_profile = next(i for i in stored if i.profile_id == default_id).profile
        interlaced = (height is not None and height <= 576) or (
            field_order not in (None, "progressive", "unknown")
        )
        needs_hb = interlaced or default_profile.nlmeans_preset is not None
        movie_root = getattr(config, "jellyfin_movie_root", None)
        tv_root = getattr(config, "jellyfin_tv_root", None)
        movie_ok = bool(movie_root and Path(movie_root).is_dir())
        tv_ok = bool(tv_root and Path(tv_root).is_dir())
        _, _, sug_edition = _suggest_jellyfin_fields(entry["label"], tier)
        (
            sug_kind,
            sug_title,
            sug_year,
            sug_season,
            sug_episode_id,
            matched_existing_folder,
        ) = self._resolve_render_suggestions(
            entry,
            tier=tier,
            movie_root=Path(movie_root) if movie_root else None,
            movie_ok=movie_ok,
            tv_root=Path(tv_root) if tv_root else None,
            tv_ok=tv_ok,
            pipeline_store=pipeline_store,
        )
        return {
            "source_height": height,
            "source_resolution_tier": tier,
            "source_field_order": field_order,
            "is_dvd_or_interlaced": interlaced,
            "handbrake_available": handbrake_available,
            "default_handbrake_profile_id": default_id,
            "recommended_pipeline": (
                "two_pass_handbrake"
                if needs_hb and handbrake_available
                else "single_pass_ffmpeg"
            ),
            "jellyfin_movie_available": movie_ok,
            "jellyfin_tv_available": tv_ok,
            "jellyfin_movie_folder_name": Path(movie_root).name if movie_ok else None,
            "jellyfin_tv_folder_name": Path(tv_root).name if tv_ok else None,
            "default_destination_mode": "jellyfin" if movie_ok else "custom",
            "suggested_media_kind": sug_kind,
            "suggested_title": sug_title,
            "suggested_year": sug_year,
            "suggested_edition": sug_edition,
            "suggested_season": sug_season,
            "suggested_episode_id": sug_episode_id,
            "matched_existing_folder": matched_existing_folder,
            "profiles": [
                {
                    "profile_id": item.profile_id,
                    "display_name": item.display_name,
                    "built_in": item.built_in,
                    "encoder": item.profile.encoder,
                    "encoder_preset": item.profile.encoder_preset,
                    "rate_control": item.profile.rate_control,
                    "effective_quality": _effective_quality(item.profile, height),
                    "effective_bitrate_kbps": _effective_bitrate(item.profile, height),
                    "selective_decomb": item.profile.selective_decomb,
                    "nlmeans_preset": item.profile.nlmeans_preset,
                    "nlmeans_tune": item.profile.nlmeans_tune,
                    "audio_primary_layout": item.profile.audio_primary_layout,
                    "audio_secondary_layout": item.profile.audio_secondary_layout,
                }
                for item in stored
            ],
        }

    def get_render_status(self, session_id: str) -> dict:
        self._entry(session_id)
        with _RENDER_LOCK:
            job = _RENDER_JOBS.get(session_id)
            if job is None:
                return {
                    "status": "idle",
                    "revision_sha256": None,
                    "profile": None,
                    "stage": None,
                    "progress_pct": 0.0,
                    "destination_relative": None,
                    "started_at": None,
                    "updated_at": None,
                    "finished_at": None,
                    "error": None,
                }
            return dict(job)

    @staticmethod
    def _validate_render_mode(
        confirm_render: bool,
        profile: Literal["compatible", "lossless"],
        render_mode: RenderPipelineMode | None,
        handbrake_profile: HandBrakeProfile | None,
    ) -> tuple[bool, Literal["compatible", "lossless"]]:
        if not confirm_render:
            raise FamilyFilterError("Explicit render approval is required")
        use_profile = render_mode in ("single_pass_ffmpeg", "two_pass_handbrake")
        if use_profile and handbrake_profile is None:
            raise FamilyFilterError("Choose a HandBrake profile for this render")
        if (
            render_mode == "single_pass_ffmpeg"
            and handbrake_profile is not None
            and handbrake_profile.nlmeans_preset is not None
        ):
            raise FamilyFilterError(
                "NLMeans grain cleanup requires 2-Pass via HandBrakeCLI"
            )
        if render_mode in ("compatible", "lossless"):
            profile = render_mode
        return use_profile, profile

    @staticmethod
    def _resolve_render_targets(
        entry: dict,
        source: Path,
        destination_path: Path | None,
        jellyfin_destination: Path | None,
        jellyfin_root: Path | None,
    ) -> tuple[Path, Path | None, Path | None]:
        if jellyfin_destination is not None:
            if jellyfin_destination.exists() or jellyfin_destination.is_symlink():
                raise FamilyFilterError(
                    "That Family edition already exists in Jellyfin; change the edition label or use a custom staging path"
                )
            jf_root = (
                jellyfin_root.resolve(strict=True)
                if jellyfin_root is not None
                else jellyfin_destination.parent.parent.resolve()
            )
            staging_dir = _pick_render_staging_dir(entry, source, jf_root)
            return (
                staging_dir / jellyfin_destination.name,
                staging_dir,
                jellyfin_destination,
            )
        if destination_path is None:
            raise FamilyFilterError("Enter a destination MKV path")
        return _validate_render_target(destination_path, source), None, None

    @staticmethod
    def _runner_kwargs(
        runner, official_fn, candidates: dict[str, object]
    ) -> dict[str, object]:
        try:
            params = inspect.signature(runner).parameters
        except (TypeError, ValueError):
            params = {}
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        return {
            key: value
            for key, value in candidates.items()
            if runner is official_fn or key in params or has_var_kw
        }

    @classmethod
    def _execute_render_worker(
        cls,
        *,
        source: Path,
        target: Path,
        staging_dir: Path | None,
        final_jf: Path | None,
        revision: FamilyRevision,
        ffmpeg: Path,
        ffprobe: Path,
        use_profile: bool,
        profile: Literal["compatible", "lossless"],
        render_mode: RenderPipelineMode | None,
        handbrake_profile: HandBrakeProfile | None,
        handbrake_executable: Path | None,
        allow_incomplete: bool,
        progress,
        runner,
        profile_runner,
        stem_options=None,
        default_skip_transition: SkipTransition = "cut",
        default_skip_transition_ms: int = 500,
        render_threads: int = 0,
    ) -> None:
        if staging_dir is not None:
            staging_dir.mkdir(parents=True, exist_ok=False)
        shared_extra: dict[str, object] = {
            "default_skip_transition": default_skip_transition,
            "default_skip_transition_ms": default_skip_transition_ms,
            "render_threads": render_threads,
        }
        if stem_options is not None:
            shared_extra["stem_options"] = stem_options
        if use_profile:
            profile_kwargs = cls._runner_kwargs(
                profile_runner, render_family_with_profile, shared_extra
            )
            profile_runner(
                source,
                target,
                revision,
                ffmpeg=ffmpeg,
                ffprobe=ffprobe,
                handbrake_profile=handbrake_profile,
                pipeline_mode=render_mode,
                handbrake_executable=handbrake_executable,
                confirm_render=True,
                allow_incomplete=allow_incomplete,
                progress_callback=progress,
                **profile_kwargs,
            )
        else:
            runner_kwargs = cls._runner_kwargs(
                runner,
                render_family_mkv,
                {"progress_callback": progress, **shared_extra},
            )
            runner(
                source,
                target,
                revision,
                ffmpeg=ffmpeg,
                ffprobe=ffprobe,
                profile=profile,
                confirm_render=True,
                allow_incomplete=allow_incomplete,
                **runner_kwargs,
            )
        if final_jf is not None:
            progress("Moving verified Family MKV to Jellyfin…", 97.0)
            _move_verified_to_jellyfin(target, final_jf)

    def _record_render_completion(
        self,
        session_id: str,
        *,
        revision_sha256: str,
        destination_relative: str | None,
        completed_at: str,
    ) -> None:
        try:
            self.mark_session_completed(
                session_id,
                revision_sha256=revision_sha256,
                destination_relative=destination_relative,
                completed_at=completed_at,
            )
        except (FamilyFilterError, KeyError, OSError):
            pass

    def _finalize_render_job(
        self,
        session_id: str,
        *,
        job: dict,
        final_status: str,
        revision_sha256: str,
        destination_relative: str | None,
        error_msg: str | None,
    ) -> None:
        done_at = _utc_now()
        if final_status == "completed":
            self._record_render_completion(
                session_id,
                revision_sha256=revision_sha256,
                destination_relative=destination_relative,
                completed_at=done_at,
            )
        with _RENDER_LOCK:
            _RENDER_JOBS[session_id] = {
                **job,
                "status": final_status,
                "stage": "Completed" if final_status == "completed" else job["stage"],
                "progress_pct": (
                    100.0 if final_status == "completed" else job["progress_pct"]
                ),
                "fps": None,
                "speed": None,
                "eta_seconds": None,
                "updated_at": done_at,
                "finished_at": done_at,
                "error": error_msg,
            }

    @staticmethod
    def _validate_render_threads(render_threads: int) -> None:
        if (
            isinstance(render_threads, bool)
            or not isinstance(render_threads, int)
            or not 0 <= render_threads <= 64
        ):
            raise FamilyFilterError("Render threads must be between 0 (auto) and 64")

    @staticmethod
    def _apply_progress_metrics(
        session_id: str,
        job: dict,
        stage: str,
        pct: float | None,
        metrics: dict[str, float | None] | None,
    ) -> None:
        with _RENDER_LOCK:
            if _RENDER_JOBS.get(session_id) is not job:
                return
            job["stage"] = stage
            job["updated_at"] = _utc_now()
            if pct is not None:
                job["progress_pct"] = round(min(100.0, max(0.0, float(pct))), 1)
            if metrics is not None:
                job["fps"] = metrics.get("fps")
                job["speed"] = metrics.get("speed")
                job["eta_seconds"] = metrics.get("eta_seconds")

    def start_render(
        self,
        session_id: str,
        *,
        revision_sha256: str,
        destination_path: Path | None = None,
        profile: Literal["compatible", "lossless"],
        confirm_render: bool,
        allow_incomplete: bool,
        ffmpeg: Path,
        ffprobe: Path,
        runner=render_family_mkv,
        render_mode: RenderPipelineMode | None = None,
        handbrake_profile: HandBrakeProfile | None = None,
        handbrake_executable: Path | None = None,
        profile_runner=render_family_with_profile,
        jellyfin_destination: Path | None = None,
        jellyfin_root: Path | None = None,
        destination_relative: str | None = None,
        stem_options=None,
        default_skip_transition: SkipTransition = "cut",
        default_skip_transition_ms: int = 500,
        render_threads: int = 0,
    ) -> dict:
        self._validate_render_threads(render_threads)
        use_profile, profile = self._validate_render_mode(
            confirm_render, profile, render_mode, handbrake_profile
        )
        entry = self._entry(session_id)
        source_raw = entry.get("source_path")
        if not source_raw or not Path(source_raw).is_file():
            raise FamilyFilterError("Attach an existing source MKV path first")
        source = Path(source_raw).resolve(strict=True)
        revision, digest = self._load_revision(entry)
        if revision_sha256 != digest:
            raise FamilyFilterError(
                "The approved revision digest changed; reload and review again"
            )
        if revision.incomplete_categories and not allow_incomplete:
            raise FamilyFilterError(
                "Incomplete analysis: " + ", ".join(revision.incomplete_categories)
            )
        target, staging_dir, final_jf = self._resolve_render_targets(
            entry, source, destination_path, jellyfin_destination, jellyfin_root
        )
        with _RENDER_LOCK:
            current = _RENDER_JOBS.get(session_id)
            if current and current.get("status") == "running":
                raise FamilyFilterError("A Family render is already running")
            now = _utc_now()
            job = {
                "status": "running",
                "revision_sha256": digest,
                "profile": render_mode if use_profile else profile,
                "stage": "Starting Family render...",
                "progress_pct": 0.0,
                "fps": None,
                "speed": None,
                "eta_seconds": None,
                "destination_relative": destination_relative,
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
                "error": None,
            }
            _RENDER_JOBS[session_id] = job
            initial_snapshot = dict(job)

        def _progress(
            stage: str,
            pct: float | None = None,
            metrics: dict[str, float | None] | None = None,
        ) -> None:
            self._apply_progress_metrics(session_id, job, stage, pct, metrics)

        def _worker() -> None:
            error_msg: str | None = None
            final_status = "completed"
            try:
                self._execute_render_worker(
                    source=source,
                    target=target,
                    staging_dir=staging_dir,
                    final_jf=final_jf,
                    revision=revision,
                    ffmpeg=ffmpeg,
                    ffprobe=ffprobe,
                    use_profile=use_profile,
                    profile=profile,
                    render_mode=render_mode,
                    handbrake_profile=handbrake_profile,
                    handbrake_executable=handbrake_executable,
                    allow_incomplete=allow_incomplete,
                    progress=_progress,
                    runner=runner,
                    profile_runner=profile_runner,
                    stem_options=stem_options,
                    default_skip_transition=default_skip_transition,
                    default_skip_transition_ms=default_skip_transition_ms,
                    render_threads=render_threads,
                )
            except Exception as exc:
                final_status = "failed"
                error_msg = (
                    str(exc)
                    if isinstance(exc, FamilyFilterError)
                    else type(exc).__name__
                )
            self._finalize_render_job(
                session_id,
                job=job,
                final_status=final_status,
                revision_sha256=digest,
                destination_relative=destination_relative,
                error_msg=error_msg,
            )

        threading.Thread(target=_worker, daemon=True).start()
        return initial_snapshot

    def load_session_revision_and_words(
        self, session_id: str
    ) -> tuple[FamilyRevision, list[dict]]:
        entry = self._entry(session_id)
        revision, _ = self._load_revision(entry)
        words_out: list[dict] = []
        words_path = Path(entry["words_path"]) if entry.get("words_path") else None
        if words_path is not None and words_path.is_file():
            timeline, _ = load_record(words_path, WordTimeline)
            words_out = [
                {
                    "text": word.text,
                    "start_ms": round(word.start * 1000),
                    "end_ms": round(word.end * 1000),
                }
                for word in timeline.words
            ]
        return revision, words_out

    def suggest_replacements_for_span(
        self,
        session_id: str,
        *,
        start_ms: int,
        end_ms: int,
        use_llm: bool = False,
        config=None,
    ) -> dict:
        from mkv_episode_matcher.media.family_word_replace import (
            suggest_word_replacements,
            suggest_word_replacements_llm,
        )

        if end_ms <= start_ms:
            raise FamilyFilterError("Span end must be greater than start")
        _rev, words = self.load_session_revision_and_words(session_id)
        flagged: list[str] = []
        before: list[str] = []
        after: list[str] = []
        for word in words:
            text = str(word["text"]).strip()
            if not text:
                continue
            ws, we = int(word["start_ms"]), int(word["end_ms"])
            if we > start_ms and ws < end_ms:
                flagged.append(text)
            elif we <= start_ms:
                before.append(text)
            elif ws >= end_ms and len(after) < 8:
                after.append(text)
        before_text = " ".join(before[-8:])
        after_text = " ".join(after)
        flagged_text = " ".join(flagged)
        result = suggest_word_replacements(
            flagged_text,
            before_text=before_text,
            after_text=after_text,
            duration_ms=end_ms - start_ms,
        )
        if use_llm:
            llm_rows = suggest_word_replacements_llm(
                flagged_text,
                before_text=before_text,
                after_text=after_text,
                duration_ms=end_ms - start_ms,
                config=config,
            )
            seen = {
                str(r["word"]).casefold()
                for r in result["suggestions"]  # type: ignore[index]
            }
            merged = list(result["suggestions"])  # type: ignore[arg-type]
            for row in llm_rows:
                key = str(row["word"]).casefold()
                if key not in seen:
                    seen.add(key)
                    merged.append(row)
            result["suggestions"] = merged[:12]
        return result
