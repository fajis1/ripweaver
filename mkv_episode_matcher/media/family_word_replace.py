"""Timing- and context-aware word replacement suggestions and local Phase 2 replacer.

All synthesis and optional LLM suggestions stay 100% local / trusted LAN only.
Every failure, missing backend, short reference, or stretch > 1.15x returns None
so Phase 1 surgical vocal-stem muting always applies as the safe fallback.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import numpy as np
import soundfile as sf

from mkv_episode_matcher.core.external_ai import (
    ExternalAIError,
    replace_remote_word_audio,
    validate_trusted_ai_url,
)
from mkv_episode_matcher.media.family_audio_stem import (
    MAX_STRETCH_RATIO,
    MIN_STRETCH_RATIO,
    ReplacementContext,
    ReplacementResult,
    resample_and_fit,
)
from mkv_episode_matcher.media.family_filter import Edit

RoleHint = Literal["noun", "verb", "adj", "interj", "general"]
FitLabel = Literal["great", "tight", "stretch_risk"]

MIN_REFERENCE_SPEECH_SEC = 1.5
MIN_EXPLICIT_REFERENCE_SPEECH_SEC = 0.6
MAX_REFERENCE_SPEECH_SEC = 10.0
MAX_AUTO_REF_SEC = 8.0
REF_SILENCE_TAIL_MS = 150
REMOTE_REF_SAMPLE_RATE = 24_000
MIN_FIT_RATIO = 0.40
MAX_REPLACE_COMPRESS_RATIO = 1.40
_DANGLING_TAIL_WORDS = frozenset({
    "a", "an", "the", "my", "your", "his", "her", "our", "their", "this", "that",
    "to", "of", "in", "on", "at", "for", "with", "and", "or", "but", "it's", "its",
})
_TOKEN_RE = re.compile(r"[A-Za-z']+")
_VOWEL_GROUP_RE = re.compile(r"[aeiouy]+", re.IGNORECASE)
_BAD_SUGGESTION_RE = re.compile(r'[\\/:*?"<>|\r\n\x00-\x1f\x7f]')
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)

_DETERMINERS = frozenset({
    "a", "an", "the", "my", "your", "his", "her", "our", "their", "this", "that", "some", "no",
})
_VERB_AFTER = frozenset({
    "up", "off", "out", "around", "it", "him", "her", "them", "me", "you", "this", "that",
})
_VERB_BEFORE = frozenset({
    "to", "will", "would", "can", "could", "should", "dont", "don't", "didnt", "didn't",
    "gonna", "wanna", "let", "stop", "just", "go",
})
_INTERJ_BEFORE = frozenset({"oh", "aw", "ah", "well", "holy", "what"})

_CatalogEntry = tuple[str, RoleHint, str]

REPLACEMENT_CATALOG: dict[str, tuple[_CatalogEntry, ...]] = {
    "fuck": (
        ("fudge", "interj", "classic 1-syllable stand-in"),
        ("frick", "interj", "crisp 1-syllable match"),
        ("heck", "interj", "natural exclamation"),
        ("mess", "verb", "clean verb fit"),
        ("screw", "verb", "conversational verb fit"),
        ("junk", "noun", "clean noun fit"),
    ),
    "fucking": (
        ("freaking", "adj", "closest phonetic & 2-syllable fit"),
        ("frigging", "adj", "tight 2-syllable modifier"),
        ("stinking", "adj", "natural emphasis"),
        ("total", "adj", "clean intensifier"),
        ("blasted", "adj", "classic movie dub fit"),
    ),
    "fucked": (
        ("messed", "verb", "natural 1-syllable past tense"),
        ("ruined", "verb", "clear meaning match"),
        ("wrecked", "verb", "crisp 1-syllable verb"),
        ("toast", "adj", "works for 'we're ___'"),
    ),
    "fucker": (
        ("jerk", "noun", "short insult replacement"),
        ("sucker", "noun", "2-syllable phonetic match"),
        ("buster", "noun", "clean 2-syllable fit"),
        ("bozo", "noun", "lightweight 2-syllable noun"),
    ),
    "motherfucker": (
        ("son of a gun", "interj", "4-syllable rhythm match"),
        ("mother trucker", "interj", "classic TV edit"),
        ("dirty rotten", "adj", "modifier rhythm match"),
    ),
    "shit": (
        ("shoot", "interj", "closest 1-syllable match"),
        ("crud", "noun", "clean 1-syllable noun"),
        ("junk", "noun", "natural noun stand-in"),
        ("stuff", "noun", "smooth everyday word"),
        ("crap", "noun", "mild conversational match"),
    ),
    "shitty": (
        ("crummy", "adj", "2-syllable match"),
        ("lousy", "adj", "natural 2-syllable adj"),
        ("awful", "adj", "clear tone match"),
        ("terrible", "adj", "stronger emphasis"),
    ),
    "bullshit": (
        ("baloney", "noun", "classic clean stand-in"),
        ("nonsense", "noun", "exact 2-syllable match"),
        ("hogwash", "noun", "exact 2-syllable rhythm"),
        ("bogus", "adj", "fits 'that's ___'"),
    ),
    "bitch": (
        ("jerk", "noun", "clean 1-syllable noun"),
        ("witch", "noun", "phonetic 1-syllable match"),
        ("brat", "noun", "mild 1-syllable noun"),
        ("whine", "verb", "clean verb fit"),
    ),
    "bitching": (
        ("whining", "verb", "exact 2-syllable match"),
        ("griping", "verb", "natural 2-syllable verb"),
        ("moaning", "verb", "smooth 2-syllable verb"),
    ),
    "ass": (
        ("butt", "noun", "exact 1-syllable match"),
        ("rear", "noun", "clean 1-syllable noun"),
        ("tail", "noun", "natural movie dub"),
        ("back", "noun", "clean idiomatic fit"),
    ),
    "asshole": (
        ("jerkface", "noun", "2-syllable match"),
        ("numskull", "noun", "2-syllable insult"),
        ("airhead", "noun", "clean 2-syllable noun"),
        ("jerk", "noun", "shorter natural noun"),
    ),
    "badass": (
        ("awesome", "adj", "2-syllable match"),
        ("tough guy", "noun", "natural 2-syllable noun"),
        ("hero", "noun", "clean 2-syllable fit"),
    ),
    "kickass": (
        ("awesome", "adj", "exact 2-syllable match"),
        ("epic", "adj", "punchy 2-syllable adj"),
        ("fierce", "adj", "strong modifier"),
    ),
    "smartass": (
        ("smartmouth", "noun", "exact 2-syllable match"),
        ("wise guy", "noun", "classic 2-syllable fit"),
        ("smarty", "noun", "light 2-syllable noun"),
    ),
    "damn": (
        ("darn", "interj", "exact 1-syllable match"),
        ("dang", "interj", "natural 1-syllable match"),
        ("drat", "interj", "clean exclamation"),
    ),
    "damned": (
        ("darned", "adj", "exact 1-syllable match"),
        ("blasted", "adj", "classic clean adj"),
    ),
    "dammit": (
        ("darn it", "interj", "exact 2-syllable match"),
        ("dang it", "interj", "natural 2-syllable match"),
    ),
    "goddamn": (
        ("goshdarn", "adj", "exact 2-syllable match"),
        ("blasted", "adj", "clean 2-syllable adj"),
        ("confound", "verb", "2-syllable classic"),
    ),
    "goddammit": (
        ("darn it", "interj", "short exclamation"),
        ("gosh darn it", "interj", "exact 3-syllable match"),
        ("oh come on", "interj", "natural 3-syllable fit"),
    ),
    "hell": (
        ("heck", "interj", "exact 1-syllable match"),
        ("hades", "noun", "noun meaning match"),
        ("earth", "noun", "fits 'what on ___'"),
    ),
    "bastard": (
        ("rascal", "noun", "2-syllable match"),
        ("scoundrel", "noun", "2-syllable classic"),
        ("creep", "noun", "short modern noun"),
    ),
    "crap": (
        ("crud", "noun", "exact 1-syllable match"),
        ("junk", "noun", "natural 1-syllable noun"),
        ("stuff", "noun", "clean everyday noun"),
    ),
    "piss": (
        ("tick", "verb", "fits '___ off'"),
        ("bug", "verb", "mild 1-syllable verb"),
    ),
    "pissed": (
        ("ticked", "adj", "exact 1-syllable match"),
        ("mad", "adj", "natural 1-syllable adj"),
        ("miffed", "adj", "mild 1-syllable adj"),
    ),
    "dick": (
        ("jerk", "noun", "clean 1-syllable noun"),
        ("fool", "noun", "natural 1-syllable noun"),
    ),
    "cock": (
        ("jerk", "noun", "clean 1-syllable noun"),
        ("rook", "noun", "1-syllable stand-in"),
    ),
    "cunt": (
        ("jerk", "noun", "clean 1-syllable noun"),
        ("creep", "noun", "natural 1-syllable noun"),
    ),
    "whore": (
        ("creep", "noun", "clean 1-syllable noun"),
        ("jerk", "noun", "1-syllable stand-in"),
    ),
    "slut": (
        ("jerk", "noun", "clean 1-syllable noun"),
        ("creep", "noun", "1-syllable stand-in"),
    ),
    "screw": (
        ("mess", "verb", "exact 1-syllable match"),
        ("trick", "verb", "clean 1-syllable verb"),
    ),
    "suck": (
        ("stink", "verb", "exact 1-syllable match"),
        ("bite", "verb", "mild 1-syllable fit"),
    ),
    "jesus": (
        ("geez", "interj", "short exclamation"),
        ("jiminy", "interj", "mild exclamation"),
        ("goodness", "interj", "exact 2-syllable fit"),
    ),
    "christ": (
        ("geez", "interj", "clean 1-syllable match"),
        ("man", "interj", "natural 1-syllable fit"),
        ("gosh", "interj", "mild exclamation"),
    ),
    "oh my god": (
        ("oh my gosh", "interj", "exact 3-syllable match"),
        ("oh goodness", "interj", "clean 3-syllable fit"),
        ("my word", "interj", "short exclamation"),
    ),
}

_PROFANE_BLOCKLIST = frozenset(REPLACEMENT_CATALOG.keys())


def estimate_syllables(text: str) -> int:
    """Estimate English syllable count for a word or short phrase (min 1)."""
    tokens = _TOKEN_RE.findall(text.casefold())
    if not tokens:
        return 1
    total = 0
    for token in tokens:
        word = token.replace("'", "")
        if not word:
            continue
        if len(word) <= 3:
            total += 1
            continue
        groups = _VOWEL_GROUP_RE.findall(word)
        count = len(groups)
        if word.endswith("e") and not word.endswith(("le", "ye", "ee")) and count > 1:
            count -= 1
        elif word.endswith(("es", "ed")) and not word.endswith(("ted", "ded", "ses", "zes", "ches", "shes")) and count > 1:
            count -= 1
        total += max(1, count)
    return max(1, total)


def _infer_context_role(before_text: str, after_text: str) -> RoleHint:
    b_tokens = [t.casefold() for t in _TOKEN_RE.findall(before_text)]
    a_tokens = [t.casefold() for t in _TOKEN_RE.findall(after_text)]
    prev_word = b_tokens[-1] if b_tokens else ""
    next_word = a_tokens[0] if a_tokens else ""
    if prev_word in _INTERJ_BEFORE or (prev_word == "the" and len(b_tokens) >= 2 and b_tokens[-2] == "what"):
        return "interj"
    if prev_word in _VERB_BEFORE or next_word in _VERB_AFTER:
        return "verb"
    if prev_word in _DETERMINERS:
        return "noun"
    if next_word and next_word not in {"and", "or", "but", "is", "was", "to", "in", "on", "of"}:
        return "adj"
    return "general"


def _timing_fit(
    candidate: str,
    *,
    original_syllables: int,
    duration_ms: int,
) -> tuple[int, float, FitLabel]:
    cand_syl = estimate_syllables(candidate)
    ratio = cand_syl / max(1, original_syllables)
    if duration_ms > 0:
        expected_ms = cand_syl * 185.0
        # Blend syllable ratio with real duration when flagged span is sensible (80ms..2.5s).
        if 80 <= duration_ms <= 2500:
            dur_ratio = expected_ms / float(duration_ms)
            if 0.6 <= dur_ratio <= 1.6:
                ratio = 0.7 * ratio + 0.3 * dur_ratio
    if 0.90 <= ratio <= 1.10:
        fit: FitLabel = "great"
    elif MIN_STRETCH_RATIO <= ratio <= MAX_STRETCH_RATIO:
        fit = "tight"
    else:
        fit = "stretch_risk"
    return cand_syl, round(ratio, 2), fit


def _lookup_catalog_entries(flagged_text: str) -> list[_CatalogEntry]:
    normalized = " ".join(t.casefold() for t in _TOKEN_RE.findall(flagged_text))
    if normalized in REPLACEMENT_CATALOG:
        return list(REPLACEMENT_CATALOG[normalized])
    for tok in _TOKEN_RE.findall(normalized):
        if tok in REPLACEMENT_CATALOG:
            return list(REPLACEMENT_CATALOG[tok])
    # Generic safe rhythm-matched fallback if word is unrecognized.
    return [
        ("fudge", "interj", "general clean stand-in"),
        ("shoot", "interj", "general 1-syllable match"),
        ("freaking", "adj", "general 2-syllable match"),
        ("darn", "interj", "general mild stand-in"),
    ]


def suggest_word_replacements(
    flagged_text: str,
    *,
    before_text: str = "",
    after_text: str = "",
    duration_ms: int = 0,
    max_suggestions: int = 8,
) -> dict[str, object]:
    """Return timing- and context-ranked clean replacement suggestions offline."""
    clean_flagged = " ".join(flagged_text.strip().split())
    orig_syl = estimate_syllables(clean_flagged)
    role = _infer_context_role(before_text, after_text)
    fit_rank = {"great": 0, "tight": 1, "stretch_risk": 2}
    scored: list[tuple[tuple[int, int, float], dict[str, object]]] = []
    seen: set[str] = set()
    for word, entry_role, reason in _lookup_catalog_entries(clean_flagged):
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        cand_syl, ratio, fit = _timing_fit(
            word, original_syllables=orig_syl, duration_ms=duration_ms
        )
        role_penalty = 0 if (role == "general" or entry_role == role) else 1
        sort_key = (role_penalty, fit_rank[fit], abs(ratio - 1.0))
        scored.append((
            sort_key,
            {
                "word": word,
                "syllables": cand_syl,
                "estimated_ratio": ratio,
                "fit": fit,
                "reason": reason,
                "source": "dictionary",
            },
        ))
    scored.sort(key=lambda pair: pair[0])
    return {
        "flagged_text": clean_flagged,
        "before_text": before_text.strip(),
        "after_text": after_text.strip(),
        "duration_ms": int(duration_ms),
        "original_syllables": orig_syl,
        "inferred_role": role,
        "suggestions": [row for _key, row in scored[:max_suggestions]],
    }


def _resolve_local_llm_target(config) -> tuple[str, str, Literal["openai", "ollama"]] | None:
    if config is None:
        return None
    ext_enabled = bool(getattr(config, "external_ai_enabled", False))
    ext_llm = getattr(config, "external_llm_url", None)
    ext_llm_model = getattr(config, "external_llm_model", None)
    if ext_enabled and ext_llm and ext_llm_model:
        try:
            url = validate_trusted_ai_url(str(ext_llm))
            if url:
                return url, str(ext_llm_model), "openai"
        except ExternalAIError:
            pass
    ext_ollama = getattr(config, "external_ollama_url", None)
    ollama_model = str(
        getattr(config, "external_ollama_vision_model", None)
        or getattr(config, "family_vision_model", "qwen3-vl:4b-instruct")
    )
    if ext_enabled and ext_ollama:
        try:
            url = validate_trusted_ai_url(str(ext_ollama))
            if url:
                return url, ollama_model, "ollama"
        except ExternalAIError:
            pass
    return "http://127.0.0.1:11434", str(
        getattr(config, "family_vision_model", "qwen3-vl:4b-instruct")
    ), "ollama"


def _parse_llm_replacements(
    raw_content: str,
    *,
    orig_syl: int,
    duration_ms: int,
) -> list[dict[str, object]]:
    stripped = _CODE_FENCE_RE.sub("", raw_content).strip()
    if not stripped.startswith("{"):
        lo, hi = stripped.find("{"), stripped.rfind("}")
        if lo == -1 or hi <= lo:
            return []
        stripped = stripped[lo : hi + 1]
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return []
    rows = parsed.get("replacements") if isinstance(parsed, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict[str, object]] = []
    seen: set[str] = set()
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        word = " ".join(str(row.get("word") or "").strip().split())
        if (
            not word
            or len(word) > 40
            or _BAD_SUGGESTION_RE.search(word)
            or word.casefold() in _PROFANE_BLOCKLIST
            or word.casefold() in seen
        ):
            continue
        seen.add(word.casefold())
        cand_syl, ratio, fit = _timing_fit(
            word, original_syllables=orig_syl, duration_ms=duration_ms
        )
        reason = " ".join(str(row.get("reason") or "context match").strip().split())[:80]
        out.append({
            "word": word,
            "syllables": cand_syl,
            "estimated_ratio": ratio,
            "fit": fit,
            "reason": reason,
            "source": "local_llm",
        })
    return out


def suggest_word_replacements_llm(
    flagged_text: str,
    *,
    before_text: str,
    after_text: str,
    duration_ms: int,
    config,
    urlopen: Callable = urllib.request.urlopen,
    timeout: float = 15.0,
) -> list[dict[str, object]]:
    """Ask a local/LAN LLM (never cloud) for clean timing-matched word replacements."""
    target = _resolve_local_llm_target(config)
    if target is None:
        return []
    url, model, kind = target
    orig_syl = estimate_syllables(flagged_text)
    prompt = (
        "Suggest up to 5 family-friendly spoken replacements for [FLAGGED] that match "
        f"the grammar, tone, and ~{orig_syl} syllable(s) ({duration_ms} ms).\n"
        f"Line: {before_text} [FLAGGED] {after_text}\n"
        'Return ONLY JSON: {"replacements":[{"word":"...","reason":"short reason"}]}'
    )
    if kind == "openai":
        endpoint = f"{url}/v1/chat/completions"
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": 220,
        }
    else:
        endpoint = f"{url}/api/chat"
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.3},
        }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Project-Id": "ripweaver",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read(1_048_576).decode("utf-8", errors="replace"))
    except Exception:
        return []
    if kind == "openai":
        choices = payload.get("choices") if isinstance(payload, dict) else None
        content = (
            choices[0].get("message", {}).get("content", "")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict)
            else ""
        )
    else:
        msg = payload.get("message") if isinstance(payload, dict) else None
        content = msg.get("content", "") if isinstance(msg, dict) else ""
    if not isinstance(content, str) or not content.strip():
        return []
    return _parse_llm_replacements(content, orig_syl=orig_syl, duration_ms=duration_ms)


@dataclass(frozen=True)
class SpanReplacementSpec:
    start_ms: int
    end_ms: int
    replacement_text: str
    ref_text: str = ""
    voice_ref_spans: tuple[tuple[int, int], ...] = ()
    nearby_words: tuple[tuple[int, int, str], ...] = ()


def _word_ms_bounds(word: dict) -> tuple[int, int, str]:
    text = str(word.get("text") or "").strip()
    if "start_ms" in word and "end_ms" in word:
        return int(word["start_ms"]), int(word["end_ms"]), text
    return round(float(word.get("start", 0.0)) * 1000), round(float(word.get("end", 0.0)) * 1000), text


def build_span_replacement_specs(
    edits: Sequence[Edit],
    words: Sequence[dict] | None,
    *,
    context_pad_ms: int = 6000,
) -> tuple[SpanReplacementSpec, ...]:
    """Build per-span replacement specs for mute edits carrying replacement_text."""
    specs: list[SpanReplacementSpec] = []
    word_rows = [_word_ms_bounds(w) for w in (words or ())]
    for edit in edits:
        if edit.action != "mute" or not edit.replacement_text:
            continue
        explicit_spans = tuple(
            (s.start_ms, s.end_ms) for s in getattr(edit, "voice_ref_spans", ())
        )
        nearby = tuple(
            sorted(
                (
                    (s_ms, e_ms, text)
                    for s_ms, e_ms, text in word_rows
                    if text
                    and e_ms >= edit.start_ms - 35_000
                    and s_ms <= edit.end_ms + 35_000
                    and (e_ms <= edit.start_ms or s_ms >= edit.end_ms)
                ),
                key=lambda row: (row[0], row[1]),
            )
        )
        if explicit_spans:
            ref_parts = [
                text
                for s_ms, e_ms, text in nearby
                if any(e_ms > r_s and s_ms < r_e for r_s, r_e in explicit_spans)
            ]
        else:
            ref_parts = [
                text
                for s_ms, e_ms, text in nearby
                if s_ms >= edit.start_ms - context_pad_ms
                and e_ms <= edit.end_ms + context_pad_ms
            ]
        specs.append(
            SpanReplacementSpec(
                start_ms=edit.start_ms,
                end_ms=edit.end_ms,
                replacement_text=edit.replacement_text,
                ref_text=" ".join(ref_parts)[:240],
                voice_ref_spans=explicit_spans,
                nearby_words=nearby,
            )
        )
    return tuple(specs)


def _rms(audio: np.ndarray) -> float:
    if audio.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(audio.astype(np.float64)))))


def _active_speech_seconds(audio: np.ndarray, sample_rate: int) -> float:
    if audio.size == 0 or sample_rate <= 0:
        return 0.0
    thresh = 10.0 ** (-42.0 / 20.0)
    frame = max(1, round(0.02 * sample_rate))
    active_frames = sum(
        1
        for off in range(0, audio.shape[0], frame)
        if _rms(audio[off : off + frame]) >= thresh
    )
    return active_frames * 0.02


def _concat_with_short_fade(
    chunks: Sequence[np.ndarray], sample_rate: int, fade_ms: int = 10
) -> np.ndarray:
    non_empty = [c.astype(np.float32, copy=True) for c in chunks if c.shape[0] > 0]
    if not non_empty:
        return np.zeros((0, 1), dtype=np.float32)
    if len(non_empty) == 1:
        return non_empty[0]
    fade = max(1, round(fade_ms * sample_rate / 1000))
    shaped: list[np.ndarray] = []
    for idx, chunk in enumerate(non_empty):
        edge = min(fade, chunk.shape[0] // 2)
        if edge > 0:
            if idx > 0:
                ramp_in = np.linspace(0.0, 1.0, edge, dtype=np.float32)[:, None]
                chunk[:edge] *= ramp_in
            if idx < len(non_empty) - 1:
                ramp_out = np.linspace(1.0, 0.0, edge, dtype=np.float32)[:, None]
                chunk[-edge:] *= ramp_out
        shaped.append(chunk)
    return np.concatenate(shaped, axis=0)


def _collapse_active_vocal_mono(vocals: np.ndarray) -> np.ndarray:
    """Collapse active channels of a vocal stem to (N, 1) without silent-channel dilution."""
    arr = np.asarray(vocals, dtype=np.float32)
    if arr.ndim == 1:
        return arr[:, None]
    if arr.shape[1] == 1:
        return arr
    ch_rms = np.array([_rms(arr[:, ch]) for ch in range(arr.shape[1])], dtype=np.float64)
    active = np.where(ch_rms > 1e-5)[0]
    if active.size == 0:
        return np.zeros((arr.shape[0], 1), dtype=np.float32)
    summed = np.sum(arr[:, active], axis=1, keepdims=True, dtype=np.float64)
    vec_rms = float(np.sqrt(np.sum(np.square(ch_rms[active]))))
    sum_rms = _rms(summed)
    if sum_rms > 1e-6:
        mono = summed * (vec_rms / sum_rms)
    else:
        mono = summed / float(np.sqrt(float(active.size)))
    return np.clip(mono, -1.0, 1.0).astype(np.float32)


def _cap_reference_duration(
    ref: np.ndarray,
    sample_rate: int,
    *,
    take_end: bool = False,
    max_sec: float = MAX_REFERENCE_SPEECH_SEC,
) -> np.ndarray:
    max_samples = max(1, round(max_sec * sample_rate))
    if ref.shape[0] <= max_samples:
        return ref
    return ref[-max_samples:] if take_end else ref[:max_samples]


def _project_mono_to_channels(
    mono: np.ndarray,
    vocals: np.ndarray,
    mute_start: int,
    mute_end: int,
) -> np.ndarray:
    """Project a mono replacement back into multi-channel space matching original L/C/R panning."""
    n_channels = vocals.shape[1]
    if n_channels == 1:
        return mono
    span_rms = np.array(
        [_rms(vocals[mute_start:mute_end, ch]) for ch in range(n_channels)],
        dtype=np.float64,
    )
    if float(np.max(span_rms)) < 1e-5:
        span_rms = np.array(
            [_rms(vocals[:, ch]) for ch in range(n_channels)], dtype=np.float64
        )
    total = float(np.sqrt(np.sum(np.square(span_rms))))
    if total < 1e-5:
        weights = np.zeros(n_channels, dtype=np.float32)
        weights[0] = 1.0
    else:
        weights = (span_rms / total).astype(np.float32)
    return np.clip(mono * weights[None, :], -1.0, 1.0).astype(np.float32)


def _center_place_with_fade(
    audio: np.ndarray, target_len: int, sample_rate: int, fade_ms: int = 10
) -> np.ndarray:
    clip = np.asarray(audio, dtype=np.float32).copy()
    if clip.ndim == 1:
        clip = clip[:, None]
    edge = min(max(1, round(fade_ms * sample_rate / 1000)), clip.shape[0] // 2)
    if edge > 0:
        clip[:edge] *= np.linspace(0.0, 1.0, edge, dtype=np.float32)[:, None]
        clip[-edge:] *= np.linspace(1.0, 0.0, edge, dtype=np.float32)[:, None]
    out = np.zeros((target_len, clip.shape[1]), dtype=np.float32)
    if clip.shape[0] >= target_len:
        return clip[:target_len, :]
    offset = (target_len - clip.shape[0]) // 2
    out[offset : offset + clip.shape[0], :] = clip
    return out


def _select_explicit_reference(
    mono_vocals: np.ndarray,
    mute_start: int,
    mute_end: int,
    sample_rate: int,
    explicit_ranges: Sequence[tuple[int, int]],
) -> tuple[np.ndarray | None, str | None]:
    n_samples = mono_vocals.shape[0]
    pieces: list[np.ndarray] = []
    for raw_s, raw_e in sorted(explicit_ranges):
        s = max(0, min(n_samples, raw_s))
        e = max(s, min(n_samples, raw_e))
        if e <= s:
            continue
        if e <= mute_start or s >= mute_end:
            pieces.append(mono_vocals[s:e])
        else:
            if s < mute_start:
                pieces.append(mono_vocals[s:mute_start])
            if e > mute_end:
                pieces.append(mono_vocals[mute_end:e])
    if not pieces:
        return (
            None,
            f"selected actor voice has 0.0s audio in window (need ≥{MIN_EXPLICIT_REFERENCE_SPEECH_SEC:.1f}s)",
        )
    combined = _concat_with_short_fade(pieces, sample_rate)
    secs = _active_speech_seconds(combined, sample_rate)
    if secs < MIN_EXPLICIT_REFERENCE_SPEECH_SEC:
        return (
            None,
            f"selected actor voice has only {secs:.1f}s clean speech (need ≥{MIN_EXPLICIT_REFERENCE_SPEECH_SEC:.1f}s)",
        )
    return _cap_reference_duration(combined, sample_rate, take_end=False), None


def _select_clean_reference(
    vocals: np.ndarray,
    mute_start: int,
    mute_end: int,
    sample_rate: int,
    *,
    explicit_ranges: Sequence[tuple[int, int]] | None = None,
) -> tuple[np.ndarray | None, str | None]:
    mono = _collapse_active_vocal_mono(vocals)
    if explicit_ranges:
        return _select_explicit_reference(
            mono, mute_start, mute_end, sample_rate, explicit_ranges
        )

    before = mono[:mute_start]
    after = mono[mute_end:]
    before_sec = _active_speech_seconds(before, sample_rate)
    after_sec = _active_speech_seconds(after, sample_rate)
    if before_sec >= MIN_REFERENCE_SPEECH_SEC or after_sec >= MIN_REFERENCE_SPEECH_SEC:
        take_before = before_sec >= after_sec
        chosen = before if take_before else after
        return _cap_reference_duration(chosen, sample_rate, take_end=take_before), None
    combined = _concat_with_short_fade([before, after], sample_rate)
    if _active_speech_seconds(combined, sample_rate) >= MIN_REFERENCE_SPEECH_SEC:
        return _cap_reference_duration(combined, sample_rate, take_end=False), None
    return None, f"need ≥{MIN_REFERENCE_SPEECH_SEC:.1f}s clean speech nearby"


def _ensure_terminal_punctuation(text: str) -> str:
    cleaned = " ".join(str(text).strip().split())
    if not cleaned:
        return ""
    if cleaned[-1] in ".!?":
        return cleaned
    return f"{cleaned}."


def _append_reference_silence_tail(
    ref: np.ndarray, sample_rate: int, tail_ms: int = REF_SILENCE_TAIL_MS
) -> np.ndarray:
    arr = np.asarray(ref, dtype=np.float32).copy()
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.shape[0] == 0 or tail_ms <= 0:
        return arr
    fade = min(max(1, round(0.025 * sample_rate)), arr.shape[0] // 4)
    if fade > 0:
        arr[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)[:, None]
    tail = np.zeros((max(1, round(tail_ms * sample_rate / 1000)), arr.shape[1]), dtype=np.float32)
    return np.concatenate([arr, tail], axis=0)


def _synthesis_budget_ms(replacement_text: str, target_ms: int) -> int:
    syl = max(1, estimate_syllables(replacement_text))
    natural = min(1800, syl * 380 + 140)
    return max(int(target_ms), natural)


def _trim_synth_silence(audio: np.ndarray, sample_rate: int) -> np.ndarray:
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    n_samples = arr.shape[0]
    if n_samples == 0 or sample_rate <= 0:
        return arr
    frame = max(1, round(0.01 * sample_rate))
    rms_env = np.array(
        [_rms(arr[off : off + frame]) for off in range(0, n_samples, frame)],
        dtype=np.float64,
    )
    if rms_env.size == 0:
        return arr
    thresh = max(0.012, 0.14 * float(np.max(rms_env)))
    idx = np.where(rms_env >= thresh)[0]
    if idx.size == 0:
        return arr
    s = max(0, int(idx[0]) * frame - round(0.01 * sample_rate))
    e = min(n_samples, (int(idx[-1]) + 1) * frame + round(0.02 * sample_rate))
    if e - s < round(0.04 * sample_rate):
        return arr
    return arr[s:e, :]


def _select_snapped_words(
    in_bounds: list[tuple[int, int, str]], *, prefer_tail: bool
) -> list[tuple[int, int, str]]:
    max_ms = round(MAX_AUTO_REF_SEC * 1000)
    if prefer_tail:
        selected: list[tuple[int, int, str]] = []
        end_anchor = in_bounds[-1][1]
        for row in reversed(in_bounds):
            if end_anchor - row[0] > max_ms and selected:
                break
            selected.append(row)
        selected.reverse()
        return selected
    selected = []
    start_anchor = in_bounds[0][0]
    for row in in_bounds:
        if row[1] - start_anchor > max_ms and selected:
            break
        selected.append(row)
    return selected


def _word_slice_bounds(
    selected: Sequence[tuple[int, int, str]],
    sample_rate: int,
    window_start_sample: int,
    mono_len: int,
    *,
    mute_start: int,
    mute_end: int,
    prefer_tail: bool,
) -> tuple[int, int]:
    pad_samples = round(0.04 * sample_rate)
    s_idx = max(0, round(selected[0][0] * sample_rate / 1000) - window_start_sample - pad_samples)
    e_idx = min(mono_len, round(selected[-1][1] * sample_rate / 1000) - window_start_sample + pad_samples)
    if prefer_tail:
        return s_idx, min(e_idx, mute_start)
    return max(s_idx, mute_end), e_idx


def _trim_dangling_tail_words(
    selected: list[tuple[int, int, str]],
    mono: np.ndarray,
    sample_rate: int,
    *,
    window_start_sample: int,
    mute_start: int,
    mute_end: int,
) -> list[tuple[int, int, str]]:
    while len(selected) > 1:
        tail_word = selected[-1][2].strip().rstrip(".,!?;:").lower()
        if tail_word not in _DANGLING_TAIL_WORDS:
            break
        trimmed = selected[:-1]
        s_idx, e_idx = _word_slice_bounds(
            trimmed, sample_rate, window_start_sample, mono.shape[0],
            mute_start=mute_start, mute_end=mute_end, prefer_tail=True,
        )
        if e_idx <= s_idx or _active_speech_seconds(mono[s_idx:e_idx], sample_rate) < MIN_REFERENCE_SPEECH_SEC:
            break
        selected = trimmed
    return selected


def _snap_auto_reference_to_words(
    mono: np.ndarray,
    start_sample: int,
    end_sample: int,
    sample_rate: int,
    *,
    window_start_sample: int,
    nearby_words: Sequence[tuple[int, int, str]],
    mute_start: int,
    mute_end: int,
    prefer_tail: bool,
) -> tuple[np.ndarray, str] | None:
    if not nearby_words or end_sample <= start_sample:
        return None
    start_ms = (window_start_sample + start_sample) * 1000 / sample_rate
    end_ms = (window_start_sample + end_sample) * 1000 / sample_rate
    in_bounds = [
        row
        for row in nearby_words
        if row[2] and start_ms <= (row[0] + row[1]) * 0.5 <= end_ms
    ]
    if not in_bounds:
        return None
    selected = _select_snapped_words(in_bounds, prefer_tail=prefer_tail)
    if prefer_tail:
        selected = _trim_dangling_tail_words(
            selected, mono, sample_rate,
            window_start_sample=window_start_sample,
            mute_start=mute_start, mute_end=mute_end,
        )
    s_idx, e_idx = _word_slice_bounds(
        selected, sample_rate, window_start_sample, mono.shape[0],
        mute_start=mute_start, mute_end=mute_end, prefer_tail=prefer_tail,
    )
    if e_idx <= s_idx:
        return None
    snapped = mono[s_idx:e_idx]
    if _active_speech_seconds(snapped, sample_rate) < MIN_REFERENCE_SPEECH_SEC:
        return None
    matched_text = _ensure_terminal_punctuation(" ".join(row[2] for row in selected))
    return snapped, matched_text


def _finalize_reference_clip(
    raw_ref: np.ndarray,
    ref_text: str,
    sample_rate: int,
    *,
    take_end: bool,
) -> tuple[np.ndarray, float, str]:
    pre_tail_cap = max(0.5, MAX_REFERENCE_SPEECH_SEC - REF_SILENCE_TAIL_MS / 1000.0)
    capped = _cap_reference_duration(raw_ref, sample_rate, take_end=take_end, max_sec=pre_tail_cap)
    ref_rms = _rms(capped)
    tailed = _append_reference_silence_tail(capped, sample_rate, REF_SILENCE_TAIL_MS)
    return tailed, ref_rms, _ensure_terminal_punctuation(ref_text)


def _prepare_reference_and_text(
    vocals: np.ndarray,
    mute_start: int,
    mute_end: int,
    sample_rate: int,
    *,
    window_start_sample: int,
    spec: SpanReplacementSpec,
    explicit_ranges: Sequence[tuple[int, int]] | None = None,
) -> tuple[np.ndarray | None, float, str, str | None]:
    mono = _collapse_active_vocal_mono(vocals)
    if explicit_ranges:
        ref, err = _select_explicit_reference(mono, mute_start, mute_end, sample_rate, explicit_ranges)
        if ref is None:
            return None, 0.0, "", err
        if spec.nearby_words and spec.voice_ref_spans:
            parts = [
                text
                for s_ms, e_ms, text in spec.nearby_words
                if any(e_ms > r_s and s_ms < r_e for r_s, r_e in spec.voice_ref_spans)
            ]
            matched = " ".join(parts) or spec.ref_text
        else:
            matched = spec.ref_text
        tailed, ref_rms, final_text = _finalize_reference_clip(ref, matched, sample_rate, take_end=False)
        return tailed, ref_rms, final_text, None

    before_sec = _active_speech_seconds(mono[:mute_start], sample_rate)
    after_sec = _active_speech_seconds(mono[mute_end:], sample_rate)
    if before_sec >= MIN_REFERENCE_SPEECH_SEC or after_sec >= MIN_REFERENCE_SPEECH_SEC:
        order = (True, False) if before_sec >= after_sec else (False, True)
        for try_before in order:
            side_sec = before_sec if try_before else after_sec
            if side_sec < MIN_REFERENCE_SPEECH_SEC:
                continue
            snapped = _snap_auto_reference_to_words(
                mono,
                0 if try_before else mute_end,
                mute_start if try_before else mono.shape[0],
                sample_rate,
                window_start_sample=window_start_sample,
                nearby_words=spec.nearby_words,
                mute_start=mute_start,
                mute_end=mute_end,
                prefer_tail=try_before,
            )
            if snapped is not None:
                tailed, ref_rms, final_text = _finalize_reference_clip(
                    snapped[0], snapped[1], sample_rate, take_end=try_before
                )
                return tailed, ref_rms, final_text, None
        take_before = before_sec >= after_sec
        raw = mono[:mute_start] if take_before else mono[mute_end:]
        tailed, ref_rms, final_text = _finalize_reference_clip(
            raw, spec.ref_text, sample_rate, take_end=take_before
        )
        return tailed, ref_rms, final_text, None

    fallback, err = _select_clean_reference(vocals, mute_start, mute_end, sample_rate)
    if fallback is None:
        return None, 0.0, "", err
    tailed, ref_rms, final_text = _finalize_reference_clip(
        fallback, spec.ref_text, sample_rate, take_end=False
    )
    return tailed, ref_rms, final_text, None


def _time_stretch_ffmpeg(
    ffmpeg: Path, audio: np.ndarray, sample_rate: int, ratio: float
) -> np.ndarray:
    with TemporaryDirectory(prefix="rw-atempo-") as tmp:
        in_wav = Path(tmp) / "in.wav"
        out_wav = Path(tmp) / "out.wav"
        sf.write(in_wav, audio.astype(np.float32), sample_rate, subtype="FLOAT")
        proc = subprocess.run(
            [
                str(ffmpeg),
                "-v",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(in_wav),
                "-filter:a",
                f"atempo={ratio:.6f}",
                "-c:a",
                "pcm_f32le",
                str(out_wav),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not out_wav.is_file():
            raise RuntimeError("FFmpeg atempo failed")
        stretched, _ = sf.read(out_wav, dtype="float32", always_2d=True)
        return stretched


def _encode_wav_f32_bytes(audio: np.ndarray, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.asarray(audio, dtype=np.float32), sample_rate, format="WAV", subtype="FLOAT")
    return buf.getvalue()


def resolve_local_speech_replace_python(config) -> Path | None:
    """Return configured or auto-detected isolated local F5-TTS Python executable."""
    configured = getattr(config, "family_speech_replace_python", None) if config else None
    if configured:
        candidate = Path(configured)
        if candidate.is_file():
            return candidate
    from mkv_episode_matcher.media.family_setup import detected_speech_replace_tools

    for tool in detected_speech_replace_tools():
        candidate = Path(tool["python"])
        if candidate.is_file():
            return candidate
    return None


def _synthesize_local_worker(
    python_exe: Path,
    ref_audio: np.ndarray,
    sample_rate: int,
    *,
    ref_text: str,
    replacement_text: str,
    mode: str,
    timeout: float = 180.0,
) -> tuple[np.ndarray, int]:
    from mkv_episode_matcher.media.family_setup import speech_replace_worker_script

    worker = speech_replace_worker_script()
    if not python_exe.is_file() or not worker.is_file():
        raise RuntimeError("Local Speech Replace worker is unavailable")
    with TemporaryDirectory(prefix="rw-replace-") as tmp:
        root = Path(tmp)
        ref_wav = root / "ref.wav"
        out_wav = root / "out.wav"
        manifest = root / "manifest.json"
        sf.write(ref_wav, np.asarray(ref_audio, dtype=np.float32), sample_rate, subtype="FLOAT")
        manifest.write_text(
            json.dumps({
                "ref_wav": str(ref_wav),
                "out_wav": str(out_wav),
                "ref_text": ref_text[:240],
                "replacement_text": replacement_text[:60],
                "mode": mode,
            }),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [
                str(python_exe),
                "-I",
                "-X",
                "utf8",
                "-B",
                str(worker),
                "--replace-manifest",
                str(manifest),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not out_wav.is_file():
            raise RuntimeError("Local Speech Replace synthesis failed")
        synth, synth_sr = sf.read(out_wav, dtype="float32", always_2d=True)
        return np.asarray(synth, dtype=np.float32), int(synth_sr)


class ConfiguredWordReplacer:
    """Production Phase 2 WordReplacer supporting remote CT 101 and/or local fp32 F5-TTS."""

    def __init__(
        self,
        specs: Sequence[SpanReplacementSpec],
        *,
        remote_url: str | None = None,
        local_python: Path | None = None,
        model: str = "f5-tts-v1",
        mode: Literal["inpaint", "clone"] = "inpaint",
        ffmpeg: Path | None = None,
        remote_fn: Callable[..., bytes] = replace_remote_word_audio,
        local_fn: Callable[..., tuple[np.ndarray, int]] = _synthesize_local_worker,
    ) -> None:
        self.specs = tuple(specs)
        self.remote_url = remote_url
        self.local_python = local_python
        self.model = model
        self.mode = mode
        self.ffmpeg = ffmpeg
        self.remote_fn = remote_fn
        self.local_fn = local_fn
        self.last_outcomes: list[dict[str, object]] = []
        self._last_synth_error: str | None = None

    def clear_outcomes(self) -> None:
        self.last_outcomes.clear()

    def _record_outcome(
        self,
        *,
        label: str,
        used_replacement: bool,
        reason: str,
        stretch_ratio: float | None = None,
    ) -> None:
        entry: dict[str, object] = {
            "label": label,
            "used_replacement": used_replacement,
            "reason": reason,
        }
        if stretch_ratio is not None:
            entry["stretch_ratio"] = round(stretch_ratio, 2)
        self.last_outcomes.append(entry)

    def _find_spec(
        self, abs_start_ms: int, abs_end_ms: int
    ) -> SpanReplacementSpec | None:
        for spec in self.specs:
            if abs_end_ms > spec.start_ms and abs_start_ms < spec.end_ms:
                return spec
        return None

    def _synthesize_candidate(
        self,
        ref: np.ndarray,
        sample_rate: int,
        spec: SpanReplacementSpec,
        target_ms: int,
        *,
        ref_text: str | None = None,
    ) -> tuple[np.ndarray, int] | None:
        self._last_synth_error = None
        effective_ref_text = (spec.ref_text if ref_text is None else ref_text)[:240]
        synth_text = _ensure_terminal_punctuation(spec.replacement_text)[:60]
        budget_ms = _synthesis_budget_ms(spec.replacement_text, target_ms)
        if self.remote_url:
            try:
                remote_len = max(
                    1, round(ref.shape[0] * REMOTE_REF_SAMPLE_RATE / max(1, sample_rate))
                )
                ref_24k = resample_and_fit(
                    ref,
                    sample_rate,
                    REMOTE_REF_SAMPLE_RATE,
                    remote_len,
                    target_channels=1,
                )
                wav_bytes = self.remote_fn(
                    self.remote_url,
                    _encode_wav_f32_bytes(ref_24k, REMOTE_REF_SAMPLE_RATE),
                    ref_text=effective_ref_text,
                    replacement_text=synth_text,
                    target_duration_ms=budget_ms,
                    mode=self.mode,
                    model=self.model,
                )
                synth, synth_sr = sf.read(
                    io.BytesIO(wav_bytes), dtype="float32", always_2d=True
                )
                if synth.size > 0 and np.all(np.isfinite(synth)):
                    return np.asarray(synth, dtype=np.float32), int(synth_sr)
                self._last_synth_error = "F5-TTS returned empty audio"
            except ExternalAIError as exc:
                self._last_synth_error = f"F5-TTS: {exc}"
            except Exception as exc:
                self._last_synth_error = f"F5-TTS {type(exc).__name__}"
        if self.local_python is not None:
            try:
                synth, synth_sr = self.local_fn(
                    self.local_python,
                    ref,
                    sample_rate,
                    ref_text=effective_ref_text,
                    replacement_text=spec.replacement_text[:60],
                    mode=self.mode,
                )
                if synth.size > 0 and np.all(np.isfinite(synth)):
                    return np.asarray(synth, dtype=np.float32), int(synth_sr)
                if not self._last_synth_error:
                    self._last_synth_error = "Local F5-TTS returned empty audio"
            except Exception as exc:
                if not self._last_synth_error:
                    self._last_synth_error = f"Local F5-TTS {type(exc).__name__}"
        return None

    def _fit_and_normalize_clip(
        self,
        synth: np.ndarray,
        synth_sr: int,
        ref_rms: float,
        target_len: int,
        sample_rate: int,
        *,
        label: str = "",
    ) -> tuple[np.ndarray, float, float] | None:
        synth_mono = resample_and_fit(
            synth,
            synth_sr,
            sample_rate,
            max(1, round(synth.shape[0] * sample_rate / max(1, synth_sr))),
            target_channels=1,
        )
        trimmed = _trim_synth_silence(synth_mono, sample_rate)
        ratio = trimmed.shape[0] / max(1, target_len)
        max_allowed = MAX_REPLACE_COMPRESS_RATIO if self.ffmpeg is not None else MAX_STRETCH_RATIO
        if not (MIN_FIT_RATIO <= ratio <= max_allowed):
            trimmed_ms = trimmed.shape[0] * 1000 / max(1, sample_rate)
            target_ms = target_len * 1000 / max(1, sample_rate)
            reason = (
                f'"{label}" is {round(trimmed_ms)}ms vs {round(target_ms)}ms slot '
                f"({ratio:.2f}× — try a shorter word or widen selection to the full phrase)"
                if ratio > max_allowed
                else f'"{label}" fell back to stem mute '
                f"(timing {ratio:.2f}× outside {MIN_FIT_RATIO:.2f}–{max_allowed:.2f}×; try Nyra alignment)"
            )
            self._record_outcome(
                label=label,
                used_replacement=False,
                stretch_ratio=ratio,
                reason=reason,
            )
            return None
        if ratio < MIN_STRETCH_RATIO:
            fitted = _center_place_with_fade(trimmed, target_len, sample_rate)
            effective_stretch = 1.0
        else:
            stretched = trimmed
            if self.ffmpeg is not None and abs(ratio - 1.0) > 0.02:
                try:
                    stretched = _time_stretch_ffmpeg(
                        self.ffmpeg, trimmed, sample_rate, ratio
                    )
                except Exception:
                    self._record_outcome(
                        label=label,
                        used_replacement=False,
                        stretch_ratio=ratio,
                        reason=f'"{label}" fell back to stem mute (audio time-stretch failed)',
                    )
                    return None
            fitted = resample_and_fit(
                stretched,
                sample_rate,
                sample_rate,
                target_len,
                target_channels=1,
            )
            effective_stretch = min(ratio, MAX_STRETCH_RATIO)
        gen_rms = _rms(fitted if ratio >= MIN_STRETCH_RATIO else trimmed)
        if ref_rms > 1e-4 and gen_rms > 1e-4:
            gain = min(3.0, max(0.3, ref_rms / gen_rms))
            fitted = np.clip(fitted * gain, -1.0, 1.0).astype(np.float32)
        if not np.all(np.isfinite(fitted)):
            self._record_outcome(
                label=label,
                used_replacement=False,
                stretch_ratio=ratio,
                reason=f'"{label}" fell back to stem mute (audio time-stretch failed)',
            )
            return None
        return fitted, effective_stretch, ratio

    def replace_span(self, ctx: ReplacementContext) -> ReplacementResult | None:
        if (not self.remote_url and self.local_python is None) or not self.specs:
            return None
        abs_start_ms = round((ctx.window_start_sample + ctx.mute_start) * 1000 / ctx.sample_rate)
        abs_end_ms = round((ctx.window_start_sample + ctx.mute_end) * 1000 / ctx.sample_rate)
        spec = self._find_spec(abs_start_ms, abs_end_ms)
        if spec is None:
            return None
        explicit_ranges = (
            [
                (
                    round(s_ms * ctx.sample_rate / 1000) - ctx.window_start_sample,
                    round(e_ms * ctx.sample_rate / 1000) - ctx.window_start_sample,
                )
                for s_ms, e_ms in spec.voice_ref_spans
            ]
            if spec.voice_ref_spans
            else None
        )
        ref, ref_rms, ref_text, ref_err = _prepare_reference_and_text(
            ctx.vocals,
            ctx.mute_start,
            ctx.mute_end,
            ctx.sample_rate,
            window_start_sample=ctx.window_start_sample,
            spec=spec,
            explicit_ranges=explicit_ranges,
        )
        if ref is None:
            self._record_outcome(
                label=spec.replacement_text,
                used_replacement=False,
                reason=(
                    f'"{spec.replacement_text}" fell back to stem mute '
                    f"({ref_err or f'need ≥{MIN_REFERENCE_SPEECH_SEC:.1f}s clean speech nearby'})"
                ),
            )
            return None
        target_len = ctx.mute_end - ctx.mute_start
        target_ms = max(1, round(target_len * 1000 / ctx.sample_rate))
        synthesized = self._synthesize_candidate(
            ref, ctx.sample_rate, spec, target_ms, ref_text=ref_text
        )
        if synthesized is None:
            err_detail = self._last_synth_error or "F5-TTS synthesis unavailable"
            self._record_outcome(
                label=spec.replacement_text,
                used_replacement=False,
                reason=f'"{spec.replacement_text}" fell back to stem mute ({err_detail})',
            )
            return None
        synth, synth_sr = synthesized
        prepared = self._fit_and_normalize_clip(
            synth,
            synth_sr,
            ref_rms,
            target_len,
            ctx.sample_rate,
            label=spec.replacement_text,
        )
        if prepared is None:
            return None
        fitted_mono, effective_stretch, display_ratio = prepared
        spatialized = _project_mono_to_channels(
            fitted_mono, ctx.vocals, ctx.mute_start, ctx.mute_end
        )
        fit_note = (
            f"natural fit {display_ratio:.2f}×"
            if display_ratio < MIN_STRETCH_RATIO
            else f"{display_ratio:.2f}×"
        )
        self._record_outcome(
            label=spec.replacement_text,
            used_replacement=True,
            stretch_ratio=display_ratio,
            reason=f'F5-TTS replaced "{spec.replacement_text}" ({fit_note})',
        )
        return ReplacementResult(
            audio=spatialized,
            sample_rate=ctx.sample_rate,
            stretch_ratio=effective_stretch,
            label=spec.replacement_text,
        )
