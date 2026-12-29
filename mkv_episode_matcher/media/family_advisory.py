"""Privacy-minimal movie advisory lookup and transcript-to-cue window anchoring.

External search sends ONLY the sanitized canonical movie title and release year—
never MKV files, transcripts, filenames, or local paths.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import Literal

import requests
from pydantic import Field

from mkv_episode_matcher.media.family_filter import FamilyFilterError, FamilyRecord
from mkv_episode_matcher.media.gemini_failover import (
    is_gemini_model_unavailable_response,
    ordered_gemini_models,
)

GENERATE_CONTENT_URL = "https://generativelanguage.googleapis.com/v1beta/models"
AdvisorySeverity = Literal["none", "mild", "moderate", "severe", "unknown"]
AdvisorySource = Literal["gemini_search", "manual_hints", "combined", "none"]

_WINDOWS_PATH = re.compile(r"(?i)(?:[a-z]:\\|\\\\)")
_RESOLUTION_SUFFIX = re.compile(
    r"(?i)(?:\s*[-_–—]\s*(?:widescreen\s+)?(?:\d{3,4}x\d{3,4}|\d{3,4}p|4k|uhd|hdr|bluray|blu-ray|dvd|remux|pilot))"
    r"|(?:--?disc[-_]?\d+)"
    r"|(?:[-_][0-9a-f]{16}[-_]title[-_]\d+)"
    r"|(?:[-_]title[-_]\d+)"
    r"|(?:\b\d{3,4}x\d{3,4}\b)"
    r"|(?:\b\d{3,4}p\b)"
)
_YEAR_PAREN = re.compile(r"\((18[89]\d|19\d{2}|20\d{2}|2100)\)")
_YEAR_TRAILING = re.compile(r"(?:\s+|[-_])(18[89]\d|19\d{2}|20\d{2}|2100)$")
_BULLET_PREFIX = re.compile(r"^\s*(?:[-*•–—]+|\d+[.)])\s*")
_CODE_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_VALID_SEVERITIES = frozenset({"none", "mild", "moderate", "severe", "unknown"})
_MAX_CUES = 12
_MAX_CUE_CHARS = 240
_MAX_OUTLINE_MINUTES = 360

_STOPWORDS = frozenset({
    "about",
    "after",
    "again",
    "against",
    "along",
    "among",
    "another",
    "around",
    "because",
    "before",
    "behind",
    "being",
    "below",
    "between",
    "brief",
    "briefly",
    "character",
    "characters",
    "close",
    "comes",
    "could",
    "couple",
    "during",
    "earlier",
    "early",
    "feature",
    "featured",
    "features",
    "featuring",
    "female",
    "film",
    "first",
    "from",
    "front",
    "having",
    "heard",
    "himself",
    "herself",
    "includes",
    "including",
    "inside",
    "later",
    "looks",
    "making",
    "mild",
    "minute",
    "minutes",
    "moment",
    "moments",
    "movie",
    "near",
    "nudity",
    "often",
    "other",
    "others",
    "outside",
    "over",
    "parents",
    "people",
    "person",
    "scene",
    "scenes",
    "second",
    "seconds",
    "several",
    "sexual",
    "short",
    "shown",
    "shows",
    "some",
    "someone",
    "something",
    "suggestive",
    "their",
    "there",
    "these",
    "thing",
    "things",
    "think",
    "those",
    "through",
    "tight",
    "times",
    "under",
    "until",
    "wearing",
    "wears",
    "where",
    "which",
    "while",
    "whose",
    "with",
    "without",
    "woman",
    "women",
    "young",
})


class FamilyAdvisoryError(RuntimeError):
    """Raised when an external advisory lookup fails cleanly."""


class MovieAdvisory(FamilyRecord):
    sex_nudity_severity: AdvisorySeverity = "unknown"
    scene_cues: tuple[str, ...] = Field(default=(), max_length=_MAX_CUES)
    source: AdvisorySource = "none"


def sanitize_title_for_advisory(raw_title: str) -> tuple[str, int | None]:
    """Strip rip/resolution suffixes and reject anything resembling a local path."""
    if not raw_title or not isinstance(raw_title, str):
        return "", None
    if _WINDOWS_PATH.search(raw_title):
        return "", None
    cleaned = _RESOLUTION_SUFFIX.sub(" ", raw_title)
    cleaned = re.sub(r"[._]+", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -–—")
    year: int | None = None
    paren_match = _YEAR_PAREN.search(cleaned)
    if paren_match:
        year = int(paren_match.group(1))
        cleaned = _YEAR_PAREN.sub(" ", cleaned)
    else:
        trail_match = _YEAR_TRAILING.search(cleaned)
        if trail_match:
            candidate_title = cleaned[: trail_match.start()].strip(" -–—")
            if candidate_title:
                year = int(trail_match.group(1))
                cleaned = candidate_title
    cleaned = re.sub(r"\s*[-–—]+\s*", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -–—")
    if not cleaned or _WINDOWS_PATH.search(cleaned):
        return "", None
    return cleaned[:160], year


def _sanitize_cues(raw_cues: Sequence[object]) -> tuple[str, ...]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_cues:
        if not isinstance(item, str):
            continue
        text = _BULLET_PREFIX.sub("", item)
        text = " ".join(text.split()).strip()
        if not text or _WINDOWS_PATH.search(text):
            continue
        text = text[:_MAX_CUE_CHARS].strip()
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
        if len(cleaned) >= _MAX_CUES:
            break
    return tuple(cleaned)


def parse_manual_scene_hints(raw_hints: str | None) -> tuple[str, ...]:
    """Parse user-entered Parents Guide bullets or scene notes into safe cues."""
    if not raw_hints or not isinstance(raw_hints, str):
        return ()
    parts = re.split(r"[\r\n;]+", raw_hints)
    return _sanitize_cues(parts)


def merge_advisories(*advisories: MovieAdvisory) -> MovieAdvisory:
    """Combine manual hints and external search cues without duplicates."""
    cues: list[str] = []
    seen: set[str] = set()
    severity: AdvisorySeverity = "unknown"
    sources: set[str] = set()
    for adv in advisories:
        if adv.source != "none":
            sources.add(adv.source)
        if severity == "unknown" and adv.sex_nudity_severity != "unknown":
            severity = adv.sex_nudity_severity
        for cue in adv.scene_cues:
            key = cue.casefold()
            if key not in seen and len(cues) < _MAX_CUES:
                seen.add(key)
                cues.append(cue)
    if "gemini_search" in sources and "manual_hints" in sources:
        source: AdvisorySource = "combined"
    elif "gemini_search" in sources:
        source = "gemini_search"
    elif "manual_hints" in sources:
        source = "manual_hints"
    elif "combined" in sources:
        source = "combined"
    else:
        source = "none"
    return MovieAdvisory(
        sex_nudity_severity=severity,
        scene_cues=tuple(cues),
        source=source,
    )


def _extract_gemini_text(payload: dict) -> str:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise FamilyAdvisoryError("Gemini advisory returned no candidates")
    first = candidates[0]
    if not isinstance(first, dict):
        raise FamilyAdvisoryError("Gemini advisory candidate was invalid")
    content = first.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        raise FamilyAdvisoryError("Gemini advisory returned no text parts")
    texts = [
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    if not texts:
        raise FamilyAdvisoryError("Gemini advisory text was empty")
    return "\n".join(texts).strip()


def _parse_advisory_json(raw_text: str) -> MovieAdvisory:
    stripped = _CODE_FENCE.sub("", raw_text).strip()
    if not stripped.startswith("{"):
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start == -1 or end <= start:
            raise FamilyAdvisoryError("Gemini advisory response was not JSON")
        stripped = stripped[start : end + 1]
    try:
        data = json.loads(stripped)
    except ValueError as exc:
        raise FamilyAdvisoryError("Gemini advisory JSON was malformed") from exc
    if not isinstance(data, dict):
        raise FamilyAdvisoryError("Gemini advisory JSON must be an object")
    raw_severity = str(data.get("sex_nudity_severity", "unknown")).strip().lower()
    severity: AdvisorySeverity = (
        raw_severity if raw_severity in _VALID_SEVERITIES else "unknown"  # type: ignore[assignment]
    )
    raw_cues = data.get("scene_cues")
    cues = _sanitize_cues(raw_cues) if isinstance(raw_cues, list) else ()
    return MovieAdvisory(
        sex_nudity_severity=severity,
        scene_cues=cues,
        source="gemini_search",
    )


def lookup_movie_advisory_gemini(
    title: str,
    year: int | None,
    *,
    api_key: str,
    primary_model: str,
    fallback_models: Sequence[str] = (),
    post: Callable = requests.post,
    timeout: tuple[float, float] = (5.0, 25.0),
) -> MovieAdvisory:
    """Query Gemini Google Search grounding using ONLY the movie title and year."""
    safe_title, inferred_year = sanitize_title_for_advisory(title)
    if not safe_title or not api_key or not api_key.strip():
        return MovieAdvisory()
    effective_year = year if year is not None else inferred_year
    title_label = f"{safe_title} ({effective_year})" if effective_year else safe_title
    prompt = (
        f'Look up the public Parents Guide for the movie "{title_label}" focusing '
        "only on sex, nudity, lingerie/revealing attire scenes, and suggestive "
        "romantic moments. Return ONLY a strict JSON object with no extra text: "
        '{"sex_nudity_severity": "none|mild|moderate|severe|unknown", '
        '"scene_cues": ["short visual/scene description with character or setting '
        'cue", ...]}. Include at most 10 concise cues. Use an empty list if none '
        "are reported."
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": 0},
    }
    models = ordered_gemini_models(primary_model, fallback_models)
    last_error: FamilyAdvisoryError | None = None
    for idx, model in enumerate(models):
        url = f"{GENERATE_CONTENT_URL}/{model}:generateContent"
        try:
            response = post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key.strip(),
                },
                json=body,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise FamilyAdvisoryError("Gemini advisory request failed") from exc
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        raw_text = response.text if isinstance(getattr(response, "text", None), str) else None
        if not isinstance(payload, dict):
            payload = {}
        if response.status_code != 200:
            last_error = FamilyAdvisoryError(
                f"Gemini advisory failed (HTTP {response.status_code})"
            )
            if idx + 1 < len(models) and (
                is_gemini_model_unavailable_response(
                    response.status_code, payload, raw_text
                )
                or response.status_code in (429, 503)
            ):
                continue
            raise last_error
        return _parse_advisory_json(_extract_gemini_text(payload))
    raise last_error or FamilyAdvisoryError("Gemini advisory lookup failed")


def build_minute_transcript_outline(
    words: Sequence,
    duration_ms: int,
    *,
    words_per_minute: int = 24,
) -> list[dict[str, object]]:
    """Summarize timed words into compact 1-minute buckets for cue matching."""
    if not words or duration_ms <= 0:
        return []
    buckets: dict[int, list[str]] = {}
    for word in words:
        text = getattr(word, "text", "").strip()
        start_ms = getattr(word, "start_ms", -1)
        if not text or start_ms < 0 or start_ms > duration_ms:
            continue
        minute = start_ms // 60_000
        if minute >= _MAX_OUTLINE_MINUTES:
            break
        bucket = buckets.setdefault(minute, [])
        if len(bucket) < words_per_minute:
            bucket.append(text)
    return [
        {"minute": minute, "text": " ".join(buckets[minute])}
        for minute in sorted(buckets)
    ]


def _extract_cue_keywords(cue: str) -> tuple[set[str], set[str]]:
    """Return (general_keywords, proper_noun_keywords) for a single scene cue."""
    general: set[str] = set()
    proper: set[str] = set()
    tokens = _WORD_RE.findall(cue)
    for idx, token in enumerate(tokens):
        low = token.casefold().strip("'")
        if len(low) < 4 or low in _STOPWORDS:
            continue
        if len(low) >= 5:
            general.add(low)
        if idx > 0 and token[:1].isupper() and token[1:].islower() and len(low) >= 4:
            proper.add(low)
    return general, proper


def keyword_fallback_windows(
    cues: Sequence[str],
    outline: Sequence[dict[str, object]],
) -> list[tuple[int, int]]:
    """Locate candidate minute windows using keyword overlap with cue descriptions."""
    if not cues or not outline:
        return []
    cue_specs = [_extract_cue_keywords(cue) for cue in cues]
    windows: list[tuple[int, int]] = []
    for entry in outline:
        minute_raw = entry.get("minute")
        text_raw = entry.get("text")
        if not isinstance(minute_raw, int) or not isinstance(text_raw, str):
            continue
        minute_words = {
            token.casefold().strip("'") for token in _WORD_RE.findall(text_raw)
        }
        matched = False
        for general, proper in cue_specs:
            if proper and proper.intersection(minute_words):
                matched = True
                break
            if len(general.intersection(minute_words)) >= 2:
                matched = True
                break
        if matched:
            windows.append((minute_raw, minute_raw + 1))
    return windows


def merge_intervals(
    intervals: Sequence[tuple[int, int]],
    *,
    max_end: int | None = None,
) -> list[tuple[int, int]]:
    """Sort and merge overlapping or touching [start, end] integer intervals."""
    normalized: list[tuple[int, int]] = []
    for start, end in intervals:
        s = max(0, int(start))
        e = int(end) if max_end is None else min(max_end, int(end))
        if e > s:
            normalized.append((s, e))
    if not normalized:
        return []
    normalized.sort()
    merged = [normalized[0]]
    for start, end in normalized[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def subtract_intervals(
    total_duration_ms: int,
    covered: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Return sorted uncovered spans of [0, total_duration_ms] outside covered."""
    if total_duration_ms <= 0:
        return []
    merged = merge_intervals(covered, max_end=total_duration_ms)
    if not merged:
        return [(0, total_duration_ms)]
    uncovered: list[tuple[int, int]] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            uncovered.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < total_duration_ms:
        uncovered.append((cursor, total_duration_ms))
    return uncovered


def anchor_cues_to_windows(
    cues: Sequence[str],
    words: Sequence,
    duration_ms: int,
    *,
    matcher_fn: Callable[
        [list[str], list[dict[str, object]], int], list[tuple[int, int]]
    ]
    | None = None,
    pad_ms: int = 150_000,
) -> list[tuple[int, int]]:
    """Map advisory scene cues onto merged, padded millisecond windows."""
    if not cues or duration_ms <= 0:
        return []
    outline = build_minute_transcript_outline(words, duration_ms)
    if not outline:
        return []
    max_minute = max(0, duration_ms // 60_000)
    raw_minutes: list[tuple[int, int]] = []
    if matcher_fn is not None:
        try:
            raw_minutes = list(matcher_fn(list(cues), outline, max_minute))
        except FamilyFilterError:
            raw_minutes = []
    if not raw_minutes:
        raw_minutes = keyword_fallback_windows(cues, outline)
    padded: list[tuple[int, int]] = []
    for start_min, end_min in raw_minutes:
        lo = min(start_min, end_min)
        hi = max(start_min, end_min)
        lo = max(0, min(max_minute, lo))
        hi = max(lo, min(max_minute, hi))
        padded.append((
            max(0, lo * 60_000 - max(0, pad_ms)),
            min(duration_ms, (hi + 1) * 60_000 + max(0, pad_ms)),
        ))
    return merge_intervals(padded, max_end=duration_ms)
