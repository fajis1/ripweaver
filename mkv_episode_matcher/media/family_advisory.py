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
DTDD_BASE_URL = "https://www.doesthedogdie.com/api/v3"
ANGELFIN_REGISTRY_BASE_URL = "https://angelfin.media/api/registry/v1"
_ANGELFIN_MAX_DOC_CHARS = 256_000
_ANGELFIN_FILTER_ID_RE = re.compile(r"\b(flt_[A-Za-z0-9]{8,48})\b")
_ANGELFIN_FILTER_URL_RE = re.compile(
    r"https?://(?:www\.)?angelfin\.media/filters/(flt_[A-Za-z0-9]{8,48})(?:[/?#]|$)",
    re.IGNORECASE,
)
_ANGELFIN_MOVIE_SLUG_RE = re.compile(
    r"https?://(?:www\.)?angelfin\.media/movies/([a-z0-9][a-z0-9-]{1,120})(?:[/?#]|$)",
    re.IGNORECASE,
)
AdvisorySeverity = Literal["none", "mild", "moderate", "severe", "unknown"]
AdvisorySource = Literal[
    "gemini_search", "doesthedogdie", "angelfin", "manual_hints", "combined", "none"
]
_IMDB_ID_RE = re.compile(r"^tt\d{6,10}$")
_DTDD_SEX_TOPIC_RE = re.compile(
    r"(?i)\b(?:nudity|nude|sex|sexual(?:ly)?|topless|lingerie|underwear|erotic|"
    r"make\s+out|making\s+out|assault|rape|explicit)\b"
)
_DTDD_SEVERE_TOPIC_RE = re.compile(
    r"(?i)\b(?:explicit|rape|sexual(?:ly)?\s+assault(?:ed)?|full\s+frontal|graphic\s+sex)\b"
)
_ANGELFIN_KEEP_CAT_RE = re.compile(
    r"(?i)(?:nudity|nude|sex|sexual|suggestive|immodest|sensual|romance|"
    r"intimacy|lingerie|underwear|nsfw|erotic|kissing)"
)
_ANGELFIN_AUDIO_ONLY_CAT_RE = re.compile(
    r"(?i)(?:language|profanity|swearing|curse|slur|blasphemy|"
    r"violence|substance|drug|alcohol|tobacco|misc|bodily|fright|scary|gore|blood)"
)
_TS_RANGE_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\s*(?:[-–—]+|\bto\b)\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})",
    re.IGNORECASE,
)
_SEVERITY_RANK: dict[str, int] = {
    "unknown": 0,
    "none": 1,
    "mild": 2,
    "moderate": 3,
    "severe": 4,
}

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
    direct_windows: tuple[tuple[int, int], ...] = ()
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
    """Combine advisories from multiple sources, keeping the strongest severity."""
    cues: list[str] = []
    seen: set[str] = set()
    windows: list[tuple[int, int]] = []
    severity: AdvisorySeverity = "unknown"
    sources: set[str] = set()
    for adv in advisories:
        if adv.source != "none":
            sources.add(adv.source)
        if _SEVERITY_RANK.get(adv.sex_nudity_severity, 0) > _SEVERITY_RANK.get(
            severity, 0
        ):
            severity = adv.sex_nudity_severity
        windows.extend(adv.direct_windows)
        for cue in adv.scene_cues:
            key = cue.casefold()
            if key not in seen and len(cues) < _MAX_CUES:
                seen.add(key)
                cues.append(cue)
    if "combined" in sources or len(sources) > 1:
        source: AdvisorySource = "combined"
    elif sources:
        source = next(iter(sources))  # type: ignore[assignment]
    else:
        source = "none"
    return MovieAdvisory(
        sex_nudity_severity=severity,
        scene_cues=tuple(cues),
        direct_windows=tuple(merge_intervals(windows)),
        source=source,
    )


def _pick_dtdd_item_id(items: object, target_year: int | None) -> int | None:
    if isinstance(items, dict):
        items = items.get("items")
    if not isinstance(items, list):
        return None
    movie_fallback: int | None = None
    any_fallback: int | None = None
    for entry in items:
        if not isinstance(entry, dict):
            continue
        item_id = entry.get("id")
        if not isinstance(item_id, int) or isinstance(item_id, bool):
            continue
        is_movie = str(entry.get("itemTypeName") or "").casefold() == "movie"
        year_match = target_year is not None and entry.get("releaseYear") == target_year
        if is_movie and year_match:
            return item_id
        if is_movie and movie_fallback is None:
            movie_fallback = item_id
        if year_match and any_fallback is None:
            any_fallback = item_id
        if any_fallback is None:
            any_fallback = item_id
    return movie_fallback if movie_fallback is not None else any_fallback


def _dtdd_topic_hit(
    row: object,
) -> tuple[int | None, str, AdvisorySeverity, int] | Literal["no"] | None:
    if not isinstance(row, dict):
        return None
    name = row.get("topicName")
    if not isinstance(name, str):
        topic = row.get("topic")
        name = topic.get("name") if isinstance(topic, dict) else None
    if not isinstance(name, str) or not _DTDD_SEX_TOPIC_RE.search(name):
        return None
    yes_sum, no_sum = row.get("yesSum"), row.get("noSum")
    if not isinstance(yes_sum, int) or not isinstance(no_sum, int):
        return None
    if yes_sum == 0 and no_sum >= 3:
        return "no"
    if not (yes_sum > no_sum and yes_sum >= 2):
        return None
    raw_tid = row.get("topicId")
    topic_id = raw_tid if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) else None
    raw_comments = row.get("numComments")
    num_comments = (
        raw_comments
        if isinstance(raw_comments, int) and not isinstance(raw_comments, bool)
        else 0
    )
    if _DTDD_SEVERE_TOPIC_RE.search(name) and yes_sum >= 5 and yes_sum >= 2 * no_sum:
        sev: AdvisorySeverity = "severe"
    else:
        sev = "moderate" if yes_sum >= 3 else "mild"
    return topic_id, name, sev, num_comments


def _classify_dtdd_stats(
    stats: object,
) -> tuple[AdvisorySeverity, tuple[str, ...], list[int]]:
    if not isinstance(stats, list):
        return "unknown", (), []
    cues: list[str] = []
    rating_topics: list[tuple[int, int]] = []
    severity: AdvisorySeverity = "unknown"
    clear_no_count = 0
    for row in stats:
        hit = _dtdd_topic_hit(row)
        if hit == "no":
            clear_no_count += 1
        elif hit is not None:
            topic_id, name, candidate, num_comments = hit
            cues.append(name)
            if topic_id is not None:
                rating_topics.append((num_comments, topic_id))
            if _SEVERITY_RANK[candidate] > _SEVERITY_RANK[severity]:
                severity = candidate
    if severity == "unknown" and clear_no_count >= 2:
        severity = "none"
    rating_topics.sort(reverse=True)
    ordered_ids = [tid for _count, tid in rating_topics]
    return severity, _sanitize_cues(cues), ordered_ids


def _dtdd_hms_to_ms(h: object, m: object, s: object) -> int | None:
    vals = (h, m, s)
    if all(v is None or v == -1 for v in vals):
        return None
    parts: list[int] = []
    for v in vals:
        if v is None or v == -1:
            parts.append(0)
        elif isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            parts.append(v)
        else:
            return None
    total_ms = (parts[0] * 3600 + parts[1] * 60 + parts[2]) * 1000
    return total_ms if total_ms > 0 else None


def _parse_dtdd_rating_window(
    rating: dict[str, object],
    *,
    duration_ms: int | None,
    pad_ms: int,
) -> tuple[int, int] | None:
    start_ms = _dtdd_hms_to_ms(
        rating.get("position1"), rating.get("position2"), rating.get("position3")
    )
    if start_ms is None:
        return None
    end_ms = _dtdd_hms_to_ms(
        rating.get("safePosition1"),
        rating.get("safePosition2"),
        rating.get("safePosition3"),
    )
    if end_ms is None or end_ms <= start_ms:
        end_ms = start_ms + 30_000
    padded_start = max(0, start_ms - max(0, pad_ms))
    padded_end = end_ms + max(0, pad_ms)
    if duration_ms is not None and duration_ms > 0:
        padded_end = min(duration_ms, padded_end)
    return (padded_start, padded_end) if padded_end > padded_start else None


def _fetch_dtdd_topic_ratings(
    item_id: int,
    topic_ids: Sequence[int],
    *,
    headers: dict[str, str],
    get: Callable,
    timeout: tuple[float, float],
    duration_ms: int | None,
    pad_ms: int,
) -> tuple[list[tuple[int, int]], list[str]]:
    windows: list[tuple[int, int]] = []
    cues: list[str] = []
    for topic_id in topic_ids:
        try:
            resp = get(
                f"{DTDD_BASE_URL}/items/{item_id}/ratings",
                params={"topicId": topic_id},
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
            if resp.status_code == 429 or resp.status_code != 200:
                break
            rows = resp.json()
        except (requests.RequestException, ValueError):
            break
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or row.get("no") == 1:
                continue
            win = _parse_dtdd_rating_window(
                row, duration_ms=duration_ms, pad_ms=pad_ms
            )
            if win is not None:
                windows.append(win)
            for key in ("cueDescription", "triggerDescription"):
                val = row.get(key)
                if isinstance(val, str) and val.strip():
                    cues.append(val.strip())
    return windows, cues


def _dtdd_search_params(
    *,
    safe_imdb: str,
    tmdb_id: int | None,
    safe_title: str,
    effective_year: int | None,
) -> dict[str, str] | None:
    if _IMDB_ID_RE.fullmatch(safe_imdb):
        return {"imdb": safe_imdb}
    if isinstance(tmdb_id, int) and not isinstance(tmdb_id, bool) and tmdb_id > 0:
        return {"tmdb": str(tmdb_id)}
    if safe_title:
        query = f"{safe_title} {effective_year}" if effective_year else safe_title
        return {"q": query}
    return None


def lookup_movie_advisory_dtdd(
    title: str,
    year: int | None = None,
    *,
    api_key: str,
    imdb_id: str | None = None,
    tmdb_id: int | None = None,
    duration_ms: int | None = None,
    pad_ms: int = 30_000,
    max_rating_topics: int = 5,
    get: Callable = requests.get,
    timeout: tuple[float, float] = (5.0, 20.0),
) -> MovieAdvisory:
    """Query DoesTheDogDie.com API v3.0 using ONLY title/year or IMDb/TMDB ID."""
    safe_imdb = imdb_id.strip() if isinstance(imdb_id, str) else ""
    safe_title, inferred_year = sanitize_title_for_advisory(title)
    effective_year = year if year is not None else inferred_year
    params = _dtdd_search_params(
        safe_imdb=safe_imdb,
        tmdb_id=tmdb_id,
        safe_title=safe_title,
        effective_year=effective_year,
    )
    if not api_key or not api_key.strip() or params is None:
        return MovieAdvisory()
    headers = {"X-API-KEY": api_key.strip(), "Accept": "application/json"}
    try:
        search_resp = get(
            f"{DTDD_BASE_URL}/items",
            params=params,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if search_resp.status_code != 200:
            raise FamilyAdvisoryError(
                f"DoesTheDogDie search failed (HTTP {search_resp.status_code})"
            )
        search_data = search_resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise FamilyAdvisoryError("DoesTheDogDie search request failed") from exc
    item_id = _pick_dtdd_item_id(search_data, effective_year)
    if item_id is None:
        return MovieAdvisory()
    try:
        detail_resp = get(
            f"{DTDD_BASE_URL}/items/{item_id}",
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if detail_resp.status_code != 200:
            raise FamilyAdvisoryError(
                f"DoesTheDogDie item lookup failed (HTTP {detail_resp.status_code})"
            )
        detail_data = detail_resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise FamilyAdvisoryError("DoesTheDogDie item request failed") from exc
    if not isinstance(detail_data, dict):
        return MovieAdvisory()
    severity, topic_cues, rating_topic_ids = _classify_dtdd_stats(
        detail_data.get("topicItemStats")
    )
    rating_windows: list[tuple[int, int]] = []
    rating_cues: list[str] = []
    if rating_topic_ids and max_rating_topics > 0:
        rating_windows, rating_cues = _fetch_dtdd_topic_ratings(
            item_id,
            rating_topic_ids[:max_rating_topics],
            headers=headers,
            get=get,
            timeout=timeout,
            duration_ms=duration_ms,
            pad_ms=pad_ms,
        )
    all_cues = _sanitize_cues([*rating_cues, *topic_cues])
    return MovieAdvisory(
        sex_nudity_severity=severity,
        scene_cues=all_cues,
        direct_windows=tuple(merge_intervals(rating_windows, max_end=duration_ms)),
        source="doesthedogdie",
    )


def _segment_ms_bounds(seg: dict[str, object]) -> tuple[int, int] | None:
    if "startMs" in seg and "endMs" in seg:
        raw_s, raw_e = seg.get("startMs"), seg.get("endMs")
        scale = 1.0
    elif "start_ms" in seg and "end_ms" in seg:
        raw_s, raw_e = seg.get("start_ms"), seg.get("end_ms")
        scale = 1.0
    elif "start_seconds" in seg and "end_seconds" in seg:
        raw_s, raw_e = seg.get("start_seconds"), seg.get("end_seconds")
        scale = 1000.0
    else:
        raw_s, raw_e = seg.get("start"), seg.get("end")
        scale = 1000.0
    if isinstance(raw_s, bool) or isinstance(raw_e, bool):
        return None
    if not isinstance(raw_s, int | float) or not isinstance(raw_e, int | float):
        return None
    start_ms = int(round(float(raw_s) * scale))
    end_ms = int(round(float(raw_e) * scale))
    return (start_ms, end_ms) if 0 <= start_ms < end_ms else None


def _keep_angelfin_segment(seg: dict[str, object]) -> bool:
    category = str(seg.get("category") or "").strip()
    subcategory = str(seg.get("subcategory") or "").strip().lower()
    action = str(seg.get("recommendedAction") or seg.get("action") or "").strip().lower()
    if action == "mute" or subcategory == "explicit-words":
        return False
    if category and _ANGELFIN_KEEP_CAT_RE.search(category):
        return True
    if category and _ANGELFIN_AUDIO_ONLY_CAT_RE.search(category):
        return False
    return action == "skip" or not category


def extract_angelfin_work_ids(
    raw_text: str | None,
) -> tuple[str | None, int | None]:
    """Extract validated (imdb_id, tmdb_id) from AngelFin v1 JSON when present."""
    if not raw_text or not isinstance(raw_text, str):
        return None, None
    stripped = raw_text.strip()
    if not stripped.startswith("{"):
        return None, None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    work = parsed.get("work")
    if not isinstance(work, dict):
        return None, None
    raw_imdb = work.get("imdbId")
    imdb_id = (
        raw_imdb.strip()
        if isinstance(raw_imdb, str) and _IMDB_ID_RE.fullmatch(raw_imdb.strip())
        else None
    )
    raw_tmdb = work.get("tmdbId")
    tmdb_id = (
        raw_tmdb
        if isinstance(raw_tmdb, int) and not isinstance(raw_tmdb, bool) and raw_tmdb > 0
        else None
    )
    return imdb_id, tmdb_id


def _parse_angelfin_json(
    parsed: object,
    *,
    duration_ms: int | None,
    pad_ms: int,
) -> tuple[list[tuple[int, int]], tuple[str, ...]]:
    segments = (
        parsed
        if isinstance(parsed, list)
        else (
            parsed.get("entries")
            if isinstance(parsed, dict) and isinstance(parsed.get("entries"), list)
            else (parsed.get("segments") if isinstance(parsed, dict) else None)
        )
    )
    if not isinstance(segments, list):
        return [], ()
    raw_windows: list[tuple[int, int]] = []
    cue_texts: list[str] = []
    for seg in segments:
        if not isinstance(seg, dict) or not _keep_angelfin_segment(seg):
            continue
        bounds = _segment_ms_bounds(seg)
        if bounds is not None:
            s_ms, e_ms = bounds
            raw_windows.append((max(0, s_ms - max(0, pad_ms)), e_ms + max(0, pad_ms)))
        for key in ("description", "note", "label"):
            val = seg.get(key)
            if isinstance(val, str) and val.strip():
                cue_texts.append(val.strip())
                break
    return merge_intervals(raw_windows, max_end=duration_ms), _sanitize_cues(cue_texts)


def extract_angelfin_reference(
    raw_text: str | None,
) -> tuple[str | None, str | None]:
    """Extract (filter_id, movie_slug) from a pasted AngelFin ID or URL."""
    if not raw_text or not isinstance(raw_text, str):
        return None, None
    stripped = raw_text.strip()
    if not stripped or stripped.startswith(("{", "[")):
        return None, None
    url_filter = _ANGELFIN_FILTER_URL_RE.search(stripped)
    if url_filter:
        return url_filter.group(1), None
    bare_filter = _ANGELFIN_FILTER_ID_RE.search(stripped)
    if bare_filter:
        return bare_filter.group(1), None
    movie_url = _ANGELFIN_MOVIE_SLUG_RE.search(stripped)
    if movie_url:
        return None, movie_url.group(1).lower()
    return None, None


def slug_to_title_year(slug: str) -> tuple[str, int | None]:
    """Convert an angelfin.media movie slug into (title, optional_year)."""
    cleaned = slug.replace("-", " ").replace("_", " ").strip()
    return sanitize_title_for_advisory(cleaned)


def _norm_title_words(text: str) -> set[str]:
    return {tok.casefold() for tok in _WORD_RE.findall(text) if tok}


def _match_angelfin_title_year(
    work: dict[str, object],
    *,
    target_words: set[str],
    target_year: int | None,
) -> tuple[int, int] | None:
    item_words = _norm_title_words(str(work.get("title") or ""))
    if not target_words or not item_words:
        return None
    if item_words == target_words:
        title_score = 3
    else:
        union = len(item_words | target_words)
        if len(target_words) >= 2 and union > 0 and (len(item_words & target_words) / union) >= 0.75:
            title_score = 2
        else:
            return None
    item_year = work.get("year")
    valid_year = (
        item_year
        if isinstance(item_year, int) and not isinstance(item_year, bool)
        else None
    )
    if target_year is None or valid_year is None:
        return title_score, 0
    if valid_year == target_year:
        return title_score, 2
    if abs(valid_year - target_year) <= 1:
        return title_score, 1
    return None


def _score_angelfin_candidate(
    item: object,
    *,
    target_words: set[str],
    target_year: int | None,
    exact_id_query: bool,
    duration_ms: int | None,
) -> tuple[int, int, int, int] | None:
    if not isinstance(item, dict):
        return None
    filter_id = item.get("filterId")
    if not isinstance(filter_id, str) or not _ANGELFIN_FILTER_ID_RE.fullmatch(filter_id):
        return None
    if str(item.get("mediaType") or "movie").casefold() != "movie":
        return None
    work = item.get("work") if isinstance(item.get("work"), dict) else {}
    if exact_id_query:
        title_score, year_bonus = 3, 0
    else:
        matched = _match_angelfin_title_year(
            work, target_words=target_words, target_year=target_year
        )
        if matched is None:
            return None
        title_score, year_bonus = matched
    edition = item.get("edition") if isinstance(item.get("edition"), dict) else {}
    ed_rt = edition.get("runtimeMs")
    rt_score = (
        -abs(ed_rt - duration_ms)
        if (
            isinstance(duration_ms, int)
            and duration_ms > 0
            and isinstance(ed_rt, int)
            and not isinstance(ed_rt, bool)
            and ed_rt > 0
        )
        else 0
    )
    counts = item.get("counts") if isinstance(item.get("counts"), dict) else {}
    skip_c = counts.get("skip") if isinstance(counts.get("skip"), int) else 0
    mute_c = counts.get("mute") if isinstance(counts.get("mute"), int) else 0
    return (title_score, year_bonus, rt_score, skip_c + mute_c)


def _select_best_angelfin_item(
    items: object,
    *,
    target_title: str,
    target_year: int | None,
    exact_id_query: bool,
    duration_ms: int | None,
) -> dict[str, object] | None:
    if not isinstance(items, list):
        return None
    target_words = _norm_title_words(target_title)
    best_item: dict[str, object] | None = None
    best_key: tuple[int, int, int, int] | None = None
    for item in items:
        key = _score_angelfin_candidate(
            item,
            target_words=target_words,
            target_year=target_year,
            exact_id_query=exact_id_query,
            duration_ms=duration_ms,
        )
        if key is not None and (best_key is None or key > best_key):
            best_key = key
            best_item = item  # type: ignore[assignment]
    return best_item


def _angelfin_search_param_candidates(
    *,
    safe_imdb: str,
    tmdb_id: int | None,
    safe_title: str,
) -> list[tuple[dict[str, str], bool]]:
    if _IMDB_ID_RE.fullmatch(safe_imdb):
        return [({"imdbId": safe_imdb}, True)]
    if isinstance(tmdb_id, int) and not isinstance(tmdb_id, bool) and tmdb_id > 0:
        return [({"tmdbId": str(tmdb_id)}, True)]
    if not safe_title:
        return []
    queries: list[str] = [safe_title]
    words = safe_title.split()
    if len(words) >= 3:
        tail = " ".join(words[1:])
        if len(tail) >= 4 and tail not in queries:
            queries.append(tail)
    if len(words) >= 2 and len(words[0]) >= 4 and words[0] not in queries:
        queries.append(words[0])
    return [({"q": q}, False) for q in queries]


def _download_angelfin_filter(
    filter_id: str,
    *,
    headers: dict[str, str],
    get: Callable,
    timeout: tuple[float, float],
) -> tuple[dict[str, object], str]:
    try:
        resp = get(
            f"{ANGELFIN_REGISTRY_BASE_URL}/filters/{filter_id}/download",
            params={"format": "angelfin-json"},
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise FamilyAdvisoryError("AngelFin filter download request failed") from exc
    if resp.status_code != 200:
        raise FamilyAdvisoryError(
            f"AngelFin filter download failed (HTTP {resp.status_code})"
        )
    raw_text = getattr(resp, "text", None)
    try:
        doc = resp.json()
    except ValueError as exc:
        raise FamilyAdvisoryError("AngelFin filter JSON was malformed") from exc
    if not isinstance(doc, dict):
        raise FamilyAdvisoryError("AngelFin filter JSON must be an object")
    entries = doc.get("entries")
    segments = doc.get("segments")
    if not isinstance(entries, list) and not isinstance(segments, list):
        raise FamilyAdvisoryError("AngelFin filter JSON is missing entries")
    if isinstance(raw_text, str) and raw_text.strip():
        serialized = raw_text.strip()
    else:
        serialized = json.dumps(doc, ensure_ascii=False)
    if len(serialized) > _ANGELFIN_MAX_DOC_CHARS:
        raise FamilyAdvisoryError("AngelFin filter document exceeds size limit")
    return doc, serialized


def fetch_angelfin_filter_document(
    *,
    filter_id: str | None = None,
    title: str | None = None,
    year: int | None = None,
    imdb_id: str | None = None,
    tmdb_id: int | None = None,
    duration_ms: int | None = None,
    get: Callable = requests.get,
    timeout: tuple[float, float] = (5.0, 20.0),
) -> tuple[dict[str, object] | None, str | None]:
    """Fetch a public CC-BY-4.0 AngelFin v1 filter document without credentials."""
    headers = {"Accept": "application/json", "User-Agent": "RipWeaver/1.4"}
    if filter_id and _ANGELFIN_FILTER_ID_RE.fullmatch(filter_id.strip()):
        return _download_angelfin_filter(
            filter_id.strip(), headers=headers, get=get, timeout=timeout
        )
    safe_imdb = imdb_id.strip() if isinstance(imdb_id, str) else ""
    safe_title, inferred_year = (
        sanitize_title_for_advisory(title) if isinstance(title, str) else ("", None)
    )
    effective_year = year if year is not None else inferred_year
    candidates = _angelfin_search_param_candidates(
        safe_imdb=safe_imdb, tmdb_id=tmdb_id, safe_title=safe_title
    )
    for params, exact_id_query in candidates:
        try:
            resp = get(
                f"{ANGELFIN_REGISTRY_BASE_URL}/filters",
                params=params,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise FamilyAdvisoryError("AngelFin registry search failed") from exc
        if resp.status_code != 200:
            raise FamilyAdvisoryError(
                f"AngelFin registry search failed (HTTP {resp.status_code})"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise FamilyAdvisoryError("AngelFin registry JSON was malformed") from exc
        items = payload.get("items") if isinstance(payload, dict) else payload
        best = _select_best_angelfin_item(
            items,
            target_title=safe_title,
            target_year=effective_year,
            exact_id_query=exact_id_query,
            duration_ms=duration_ms,
        )
        if best is not None:
            matched_id = str(best["filterId"])
            return _download_angelfin_filter(
                matched_id, headers=headers, get=get, timeout=timeout
            )
    return None, None


def angelfin_document_to_advisory(
    doc: dict[str, object],
    *,
    duration_ms: int | None = None,
    base_pad_ms: int = 30_000,
    max_runtime_delta_ms: int = 180_000,
) -> tuple[MovieAdvisory, dict[str, object]]:
    """Convert an AngelFin v1 document to (MovieAdvisory, metadata) with runtime guard."""
    work = doc.get("work") if isinstance(doc.get("work"), dict) else {}
    edition = doc.get("edition") if isinstance(doc.get("edition"), dict) else {}
    meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
    author_obj = meta.get("author") if isinstance(meta.get("author"), dict) else {}
    raw_entries = doc.get("entries")
    if not isinstance(raw_entries, list):
        raw_entries = doc.get("segments") if isinstance(doc.get("segments"), list) else []

    raw_ed_rt = edition.get("runtimeMs")
    edition_runtime_ms = (
        raw_ed_rt
        if isinstance(raw_ed_rt, int) and not isinstance(raw_ed_rt, bool) and raw_ed_rt > 0
        else None
    )
    runtime_delta_ms: int | None = None
    runtime_mismatch = False
    effective_pad_ms = max(0, base_pad_ms)
    if edition_runtime_ms is not None and isinstance(duration_ms, int) and duration_ms > 0:
        runtime_delta_ms = abs(edition_runtime_ms - duration_ms)
        if runtime_delta_ms > max_runtime_delta_ms:
            runtime_mismatch = True
        else:
            effective_pad_ms = min(120_000, max(0, base_pad_ms) + runtime_delta_ms)

    windows, cues = _parse_angelfin_json(
        doc, duration_ms=duration_ms, pad_ms=effective_pad_ms
    )
    if runtime_mismatch:
        windows = []

    raw_imdb = work.get("imdbId")
    imdb_id = (
        raw_imdb.strip()
        if isinstance(raw_imdb, str) and _IMDB_ID_RE.fullmatch(raw_imdb.strip())
        else None
    )
    raw_tmdb = work.get("tmdbId")
    tmdb_id = (
        raw_tmdb
        if isinstance(raw_tmdb, int) and not isinstance(raw_tmdb, bool) and raw_tmdb > 0
        else None
    )
    raw_year = work.get("year")
    year = (
        raw_year
        if isinstance(raw_year, int) and not isinstance(raw_year, bool)
        else None
    )
    metadata: dict[str, object] = {
        "filter_id": str(doc.get("filterId") or "") or None,
        "title": str(work.get("title") or "") or None,
        "year": year,
        "imdb_id": imdb_id,
        "tmdb_id": tmdb_id,
        "edition_name": str(edition.get("name") or "") or None,
        "edition_runtime_ms": edition_runtime_ms,
        "runtime_delta_ms": runtime_delta_ms,
        "runtime_mismatch": runtime_mismatch,
        "total_entries": len(raw_entries),
        "kept_windows": len(windows),
        "author": str(author_obj.get("displayName") or "") or None,
        "license": str(meta.get("license") or "CC-BY-4.0"),
    }
    adv = MovieAdvisory(
        sex_nudity_severity="moderate" if (windows or cues) else "unknown",
        scene_cues=cues,
        direct_windows=tuple(windows),
        source="angelfin",
    )
    return adv, metadata


def lookup_movie_advisory_angelfin(
    title: str,
    year: int | None = None,
    *,
    filter_id: str | None = None,
    imdb_id: str | None = None,
    tmdb_id: int | None = None,
    duration_ms: int | None = None,
    pad_ms: int = 30_000,
    get: Callable = requests.get,
    timeout: tuple[float, float] = (5.0, 20.0),
) -> tuple[MovieAdvisory, tuple[str | None, int | None]]:
    """Query AngelFin Community Registry v1 and return (MovieAdvisory, (imdb_id, tmdb_id))."""
    doc, _raw = fetch_angelfin_filter_document(
        filter_id=filter_id,
        title=title,
        year=year,
        imdb_id=imdb_id,
        tmdb_id=tmdb_id,
        duration_ms=duration_ms,
        get=get,
        timeout=timeout,
    )
    if doc is None:
        return MovieAdvisory(), (imdb_id, tmdb_id)
    adv, meta = angelfin_document_to_advisory(
        doc, duration_ms=duration_ms, base_pad_ms=pad_ms
    )
    resolved_imdb = str(meta["imdb_id"]) if meta.get("imdb_id") else imdb_id
    resolved_tmdb = (
        int(meta["tmdb_id"]) if isinstance(meta.get("tmdb_id"), int) else tmdb_id
    )
    return adv, (resolved_imdb, resolved_tmdb)


def _hms_to_ms(hours: str | None, minutes: str, seconds: str) -> int:
    return (int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)) * 1000


def parse_angelfin_and_timestamp_hints(
    raw_text: str | None,
    *,
    duration_ms: int | None = None,
    pad_ms: int = 30_000,
) -> tuple[list[tuple[int, int]], tuple[str, ...]]:
    """Parse AngelFin JSON, MM:SS-MM:SS ranges, and plain-text scene cues."""
    if not raw_text or not isinstance(raw_text, str):
        return [], ()
    stripped = raw_text.strip()
    if not stripped:
        return [], ()
    if stripped.startswith(("{", "[")):
        try:
            return _parse_angelfin_json(
                json.loads(stripped), duration_ms=duration_ms, pad_ms=pad_ms
            )
        except ValueError:
            pass
    raw_windows: list[tuple[int, int]] = []
    remaining_lines: list[str] = []
    for line in re.split(r"[\r\n;]+", stripped):
        matches = list(_TS_RANGE_RE.finditer(line))
        for match in matches:
            s_ms = _hms_to_ms(match.group(1), match.group(2), match.group(3))
            e_ms = _hms_to_ms(match.group(4), match.group(5), match.group(6))
            if 0 <= s_ms < e_ms:
                raw_windows.append(
                    (max(0, s_ms - max(0, pad_ms)), e_ms + max(0, pad_ms))
                )
        cleaned = _TS_RANGE_RE.sub("", line).strip(" -–—:,")
        if cleaned:
            remaining_lines.append(cleaned)
    return (
        merge_intervals(raw_windows, max_end=duration_ms),
        parse_manual_scene_hints("\n".join(remaining_lines)),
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
