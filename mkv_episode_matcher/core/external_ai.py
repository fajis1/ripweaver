"""Trusted LAN/loopback external GPU AI and ASR client with strict privacy guards."""

from __future__ import annotations

import base64
import io
import ipaddress
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

MAX_AUDIO_BYTES = 125_829_120  # 120 MiB (~60 min 16 kHz mono PCM16 WAV)
MAX_SEP_RESPONSE_BYTES = 256 * 1024 * 1024  # 256 MiB cap for batched float32 stem zips
MAX_SCOUT_BATCH_BYTES = 32 * 1024 * 1024  # 32 MiB cap per JPEG batch
_MAX_URL_LENGTH = 256
_MAX_MODEL_LENGTH = 200
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_TRUSTED_SUFFIXES = (".local", ".lan", ".home", ".internal")
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9._:/-]+$")
_TOKEN_STRIP = re.compile(r"[^\w']")


class ExternalAIError(RuntimeError):
    """Sanitized error raised when a trusted external AI/ASR call fails."""


def _normalize_token(word: str) -> str:
    return _TOKEN_STRIP.sub("", word.casefold().replace("’", "'"))


def _is_trusted_hostname(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_loopback or addr.is_private or addr.is_link_local
    except ValueError:
        pass
    if "." not in host:
        return bool(re.fullmatch(r"[a-z0-9-]+", host))
    return any(host.endswith(suffix) for suffix in _TRUSTED_SUFFIXES)


def validate_trusted_ai_url(raw: str | None) -> str | None:
    """Validate and normalize an optional loopback or private-LAN HTTP(S) base URL."""
    if raw is None:
        return None
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return None
    if len(cleaned) > _MAX_URL_LENGTH:
        raise ValueError("External AI server URL is too long")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("External AI server URL must use http:// or https://")
    if not parsed.hostname:
        raise ValueError("External AI server URL must include a hostname or IP")
    if parsed.username or parsed.password:
        raise ValueError("External AI server URL must not include credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("External AI server URL must not include a query or fragment")
    if not _is_trusted_hostname(parsed.hostname):
        raise ValueError(
            "External AI server URL must point to localhost or a private LAN host"
        )
    return cleaned


def validate_external_model_id(
    raw: str | None, *, allow_none: bool = False
) -> str | None:
    """Validate an external model identifier."""
    if raw is None:
        return None if allow_none else ""
    cleaned = raw.strip()
    if not cleaned:
        if allow_none:
            return None
        raise ValueError("External model identifier cannot be empty")
    if len(cleaned) > _MAX_MODEL_LENGTH or not _SAFE_MODEL.fullmatch(cleaned):
        raise ValueError("External model identifier contains unsupported characters")
    return cleaned


def _read_json_response(
    request: urllib.request.Request, *, timeout: float
) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status >= 400:
                raise ExternalAIError(f"External server returned HTTP {status}")
            payload = response.read(_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ExternalAIError(f"External server returned HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ExternalAIError(
            f"External server unreachable ({type(exc).__name__})"
        ) from None
    if len(payload) > _MAX_RESPONSE_BYTES:
        raise ExternalAIError("External server response exceeded size limit")
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ExternalAIError("External server returned invalid JSON") from None
    if not isinstance(decoded, dict):
        raise ExternalAIError("External server returned an unexpected JSON shape")
    return decoded


def _extract_model_ids(payload: dict[str, Any]) -> list[str]:
    models: list[str] = []
    data = payload.get("data")
    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                models.append(entry["id"])
    raw_models = payload.get("models")
    if isinstance(raw_models, list):
        for entry in raw_models:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                models.append(entry["name"])
            elif isinstance(entry, str):
                models.append(entry)
    return models


def probe_external_asr_server(
    base_url: str,
    *,
    project_id: str = "ripweaver",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Non-waking probe of /health and /v1/models on an OpenAI-compatible ASR server."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": "No URL configured",
        }
    headers = {"X-Project-Id": project_id, "Accept": "application/json"}
    sleeping: bool | None = None
    loaded_models: list[str] = []
    try:
        health = _read_json_response(
            urllib.request.Request(f"{url}/health", headers=headers, method="GET"),
            timeout=timeout,
        )
        if isinstance(health.get("sleeping"), bool):
            sleeping = health["sleeping"]
        if isinstance(health.get("loaded_models"), list):
            loaded_models = [
                item for item in health["loaded_models"] if isinstance(item, str)
            ]
    except ExternalAIError as exc:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": str(exc),
        }
    models: list[str] = []
    try:
        listing = _read_json_response(
            urllib.request.Request(f"{url}/v1/models", headers=headers, method="GET"),
            timeout=timeout,
        )
        models = _extract_model_ids(listing)
    except ExternalAIError:
        pass
    return {
        "reachable": True,
        "sleeping": sleeping,
        "loaded_models": loaded_models,
        "models": models,
        "error": None,
    }


def probe_external_ollama(base_url: str, *, timeout: float = 4.0) -> dict[str, Any]:
    """Non-waking probe of an Ollama server's /api/tags endpoint."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        return {"reachable": False, "models": [], "error": "No URL configured"}
    try:
        payload = _read_json_response(
            urllib.request.Request(
                f"{url}/api/tags",
                headers={"Accept": "application/json"},
                method="GET",
            ),
            timeout=timeout,
        )
        return {"reachable": True, "models": _extract_model_ids(payload), "error": None}
    except ExternalAIError as exc:
        return {"reachable": False, "models": [], "error": str(exc)}


def probe_external_openai_llm(
    base_url: str,
    *,
    project_id: str = "ripweaver",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Non-waking probe of /health and /v1/models on a llama-server/OpenAI LLM endpoint."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        return {"reachable": False, "models": [], "error": "No URL configured"}
    headers = {"X-Project-Id": project_id, "Accept": "application/json"}
    try:
        _read_json_response(
            urllib.request.Request(f"{url}/health", headers=headers, method="GET"),
            timeout=timeout,
        )
    except ExternalAIError as exc:
        return {"reachable": False, "models": [], "error": str(exc)}
    models: list[str] = []
    try:
        listing = _read_json_response(
            urllib.request.Request(f"{url}/v1/models", headers=headers, method="GET"),
            timeout=timeout,
        )
        models = _extract_model_ids(listing)
    except ExternalAIError:
        pass
    return {"reachable": True, "models": models, "error": None}


def _build_multipart_body(
    fields: list[tuple[str, str]], audio_bytes: bytes
) -> tuple[bytes, str]:
    boundary = f"----RipWeaver{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode()
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode()
    )
    chunks.append(audio_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _parse_word_entries(raw_words: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_words, list):
        raise ExternalAIError("External ASR response missing word timestamps")
    parsed: list[dict[str, Any]] = []
    for item in raw_words:
        if not isinstance(item, dict):
            raise ExternalAIError("External ASR word timestamp entry is invalid")
        word = item.get("word") if "word" in item else item.get("text")
        start = item.get("start")
        end = item.get("end")
        if (
            not isinstance(word, str)
            or not word.strip()
            or isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int | float)
            or not isinstance(end, int | float)
        ):
            raise ExternalAIError("External ASR word timestamp fields are invalid")
        start_f = float(start)
        end_f = float(end)
        if not math.isfinite(start_f) or not math.isfinite(end_f):
            raise ExternalAIError("External ASR returned non-finite timestamps")
        if start_f < 0 or end_f < start_f:
            raise ExternalAIError("External ASR returned invalid timestamp order")
        parsed.append({"text": word.strip(), "start": start_f, "end": end_f})
    return parsed


def transcribe_remote_audio(
    base_url: str,
    audio_path: Path,
    *,
    model: str,
    language: str = "en",
    verbose_words: bool = False,
    project_id: str = "ripweaver",
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Send a bounded WAV clip to /v1/audio/transcriptions using a redacted filename."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        raise ExternalAIError("No external ASR server URL is configured")
    model_id = validate_external_model_id(model)
    if not audio_path.is_file():
        raise ExternalAIError("Audio sample file is unavailable")
    size = audio_path.stat().st_size
    if size <= 0 or size > MAX_AUDIO_BYTES:
        raise ExternalAIError("Audio sample size is outside the 120 MiB server limit")
    audio_bytes = audio_path.read_bytes()
    fields = [
        ("model", str(model_id)),
        ("language", language),
        ("response_format", "verbose_json" if verbose_words else "json"),
    ]
    if verbose_words:
        fields.append(("timestamp_granularities[]", "word"))
    body, content_type = _build_multipart_body(fields, audio_bytes)
    request = urllib.request.Request(
        f"{url}/v1/audio/transcriptions",
        data=body,
        headers={
            "Content-Type": content_type,
            "Accept": "application/json",
            "X-Project-Id": project_id,
        },
        method="POST",
    )
    payload = _read_json_response(request, timeout=timeout)
    text = payload.get("text")
    if not isinstance(text, str):
        raise ExternalAIError("External ASR response missing text field")
    result: dict[str, Any] = {"text": text}
    if verbose_words:
        duration = payload.get("duration")
        result["duration"] = (
            float(duration)
            if isinstance(duration, int | float)
            and not isinstance(duration, bool)
            and math.isfinite(float(duration))
            else None
        )
        result["words"] = _parse_word_entries(payload.get("words"))
    return result


def _refine_with_aligned(
    original_words: list[dict[str, Any]],
    aligned_words: list[dict[str, Any]],
    duration: float | None,
) -> list[dict[str, Any]]:
    updated = [
        {
            "text": str(row["text"]),
            "start": float(row["start"]),
            "end": float(row["end"]),
            "aligned": bool(row.get("aligned", False)),
        }
        for row in original_words
    ]
    orig_tokens = [_normalize_token(row["text"]) for row in updated]
    aln_tokens = [_normalize_token(row["text"]) for row in aligned_words]
    max_duration = duration if duration is not None and duration > 0 else float("inf")
    proposed: dict[int, tuple[float, float]] = {}
    for before, after, count in SequenceMatcher(
        None, orig_tokens, aln_tokens, autojunk=False
    ).get_matching_blocks():
        for offset in range(count):
            if not orig_tokens[before + offset]:
                continue
            src = updated[before + offset]
            match = aligned_words[after + offset]
            start = float(match["start"])
            end = float(match["end"])
            if (
                match.get("aligned")
                and 0.0 <= start < end <= max_duration + 0.05
                and abs(start - src["start"]) <= 0.65
                and abs(end - src["end"]) <= 0.65
            ):
                proposed[before + offset] = (start, min(end, max_duration))
    for index, (start, end) in proposed.items():
        if index and updated[index - 1]["end"] > start:
            continue
        if index + 1 < len(updated) and updated[index + 1]["start"] < end:
            continue
        if start < end:
            updated[index]["start"] = start
            updated[index]["end"] = end
            updated[index]["aligned"] = True
    return updated


def align_remote_audio(
    base_url: str,
    audio_path: Path,
    words: list[dict[str, Any]],
    *,
    project_id: str = "ripweaver",
    timeout: float = 300.0,
) -> list[dict[str, Any]]:
    """Run Nyra forced alignment on a bounded WAV clip via /v1/audio/align."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        raise ExternalAIError("No external ASR server URL is configured")
    if not audio_path.is_file():
        raise ExternalAIError("Audio clip file is unavailable")
    size = audio_path.stat().st_size
    if size <= 0 or size > MAX_AUDIO_BYTES:
        raise ExternalAIError("Audio clip size is outside the 120 MiB server limit")
    encoded_audio = base64.b64encode(audio_path.read_bytes()).decode("ascii")
    body = json.dumps({
        "audio_base64": encoded_audio,
        "text": " ".join(str(row["text"]) for row in words),
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{url}/v1/audio/align",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Project-Id": project_id,
        },
        method="POST",
    )
    payload = _read_json_response(request, timeout=timeout)
    raw_duration = payload.get("duration")
    duration = (
        float(raw_duration)
        if isinstance(raw_duration, int | float)
        and not isinstance(raw_duration, bool)
        and math.isfinite(float(raw_duration))
        else None
    )
    raw_words = payload.get("words")
    if not isinstance(raw_words, list):
        raise ExternalAIError("External alignment response missing words")
    aligned_rows: list[dict[str, Any]] = []
    for item in _parse_word_entries(raw_words):
        aligned_rows.append(item)
    for idx, raw_item in enumerate(raw_words):
        aligned_rows[idx]["aligned"] = bool(
            isinstance(raw_item, dict) and raw_item.get("aligned", True)
        )
    return _refine_with_aligned(words, aligned_rows, duration)


def _build_multipart_files_body(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes]],
) -> tuple[bytes, str]:
    boundary = f"----RipWeaver{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode()
        )
    for field_name, filename, content in files:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                "Content-Type: audio/wav\r\n\r\n"
            ).encode()
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _read_binary_response(
    request: urllib.request.Request, *, timeout: float, max_bytes: int
) -> bytes:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status >= 400:
                raise ExternalAIError(f"External server returned HTTP {status}")
            payload = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise ExternalAIError(f"External server returned HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ExternalAIError(
            f"External server unreachable ({type(exc).__name__})"
        ) from None
    if len(payload) > max_bytes:
        raise ExternalAIError("External server response exceeded size limit")
    return payload


def _read_zip_members(
    raw_zip: bytes, *, max_total_bytes: int = MAX_SEP_RESPONSE_BYTES
) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip), mode="r") as archive:
            total = 0
            members: dict[str, bytes] = {}
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/").split("/")[-1]
                total += info.file_size
                if total > max_total_bytes:
                    raise ExternalAIError("Separator archive exceeded size limit")
                data = archive.read(info)
                if len(data) > max_total_bytes:
                    raise ExternalAIError(
                        "Separator archive member exceeded size limit"
                    )
                members[name] = data
            return members
    except zipfile.BadZipFile:
        raise ExternalAIError(
            "External separator returned invalid zip archive"
        ) from None


def probe_external_audio_sep(
    base_url: str,
    *,
    project_id: str = "ripweaver",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Non-waking probe of /health and /v1/models on an external audio-separation server."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": "No URL configured",
        }
    headers = {"X-Project-Id": project_id, "Accept": "application/json"}
    sleeping: bool | None = None
    loaded_models: list[str] = []
    try:
        health = _read_json_response(
            urllib.request.Request(f"{url}/health", headers=headers, method="GET"),
            timeout=timeout,
        )
        if isinstance(health.get("sleeping"), bool):
            sleeping = health["sleeping"]
        if isinstance(health.get("loaded_models"), list):
            loaded_models = [
                item for item in health["loaded_models"] if isinstance(item, str)
            ]
    except ExternalAIError as exc:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": str(exc),
        }
    models: list[str] = []
    try:
        listing = _read_json_response(
            urllib.request.Request(f"{url}/v1/models", headers=headers, method="GET"),
            timeout=timeout,
        )
        models = _extract_model_ids(listing)
    except ExternalAIError:
        pass
    return {
        "reachable": True,
        "sleeping": sleeping,
        "loaded_models": loaded_models,
        "models": models,
        "error": None,
    }


def separate_remote_audio(
    base_url: str,
    wav_bytes: bytes,
    *,
    model: str = "bs-roformer-v1",
    project_id: str = "ripweaver",
    timeout: float = 300.0,
) -> tuple[bytes, bytes]:
    """Send one pcm_f32le slice WAV to /v1/audio/separate and return (vocals, instrumental)."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        raise ExternalAIError("No external audio separator URL is configured")
    model_id = validate_external_model_id(model)
    if not wav_bytes or len(wav_bytes) > MAX_AUDIO_BYTES:
        raise ExternalAIError("Audio slice size is outside the server limit")
    body, content_type = _build_multipart_files_body(
        fields=[("model", str(model_id)), ("output_format", "wav_f32")],
        files=[("file", "slice.wav", wav_bytes)],
    )
    request = urllib.request.Request(
        f"{url}/v1/audio/separate",
        data=body,
        headers={
            "Content-Type": content_type,
            "Accept": "application/zip",
            "X-Project-Id": project_id,
        },
        method="POST",
    )
    raw_zip = _read_binary_response(
        request, timeout=timeout, max_bytes=MAX_SEP_RESPONSE_BYTES
    )
    members = _read_zip_members(raw_zip)
    if "vocals.wav" not in members or "instrumental.wav" not in members:
        raise ExternalAIError(
            "External separator archive missing vocals.wav or instrumental.wav"
        )
    return members["vocals.wav"], members["instrumental.wav"]


def separate_remote_audio_batch(
    base_url: str,
    slices_wav_bytes: list[bytes],
    *,
    model: str = "bs-roformer-v1",
    project_id: str = "ripweaver",
    timeout: float = 600.0,
) -> list[tuple[bytes, bytes]]:
    """Send multiple pcm_f32le slices to /v1/audio/separate-batch in one arbiter turn."""
    if not slices_wav_bytes:
        return []
    url = validate_trusted_ai_url(base_url)
    if not url:
        raise ExternalAIError("No external audio separator URL is configured")
    model_id = validate_external_model_id(model)
    total_in = 0
    files: list[tuple[str, str, bytes]] = []
    for idx, data in enumerate(slices_wav_bytes):
        if not data:
            raise ExternalAIError("Empty audio slice cannot be separated")
        total_in += len(data)
        if total_in > MAX_SEP_RESPONSE_BYTES:
            raise ExternalAIError("Batched audio slices exceed server size limit")
        files.append(("files[]", f"slice_{idx:03d}.wav", data))
    body, content_type = _build_multipart_files_body(
        fields=[("model", str(model_id)), ("output_format", "wav_f32")],
        files=files,
    )
    request = urllib.request.Request(
        f"{url}/v1/audio/separate-batch",
        data=body,
        headers={
            "Content-Type": content_type,
            "Accept": "application/zip",
            "X-Project-Id": project_id,
        },
        method="POST",
    )
    raw_zip = _read_binary_response(
        request, timeout=timeout, max_bytes=MAX_SEP_RESPONSE_BYTES
    )
    members = _read_zip_members(raw_zip)
    results: list[tuple[bytes, bytes]] = []
    for idx in range(len(slices_wav_bytes)):
        v_key = f"{idx:03d}_vocals.wav"
        i_key = f"{idx:03d}_instrumental.wav"
        if v_key not in members or i_key not in members:
            raise ExternalAIError(
                f"External separator batch archive missing {v_key} or {i_key}"
            )
        results.append((members[v_key], members[i_key]))
    return results


def _build_multipart_jpeg_body(
    *,
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes]],
) -> tuple[bytes, str]:
    boundary = f"----RipWeaverScout{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode()
        )
    for field_name, filename, content in files:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                "Content-Type: image/jpeg\r\n\r\n"
            ).encode()
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def probe_external_vision_scout(
    base_url: str,
    *,
    project_id: str = "ripweaver",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Non-waking probe of /health and /v1/models on an external Vision Scout server."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": "No URL configured",
        }
    headers = {"X-Project-Id": project_id, "Accept": "application/json"}
    sleeping: bool | None = None
    loaded_models: list[str] = []
    try:
        health = _read_json_response(
            urllib.request.Request(f"{url}/health", headers=headers, method="GET"),
            timeout=timeout,
        )
        if isinstance(health.get("sleeping"), bool):
            sleeping = health["sleeping"]
        if isinstance(health.get("loaded_models"), list):
            loaded_models = [
                item for item in health["loaded_models"] if isinstance(item, str)
            ]
    except ExternalAIError as exc:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": str(exc),
        }
    models: list[str] = []
    try:
        listing = _read_json_response(
            urllib.request.Request(f"{url}/v1/models", headers=headers, method="GET"),
            timeout=timeout,
        )
        models = _extract_model_ids(listing)
    except ExternalAIError:
        pass
    return {
        "reachable": True,
        "sleeping": sleeping,
        "loaded_models": loaded_models,
        "models": models,
        "error": None,
    }


def scout_remote_frames_batch(
    base_url: str,
    frames_jpeg: list[bytes],
    *,
    nudenet_threshold: float = 0.45,
    siglip_threshold: float = 0.22,
    project_id: str = "ripweaver",
    timeout: float = 120.0,
) -> list[dict[str, Any]]:
    """Send a batch of JPEG frames to /v1/vision/scout-batch for fast pre-filtering."""
    if not frames_jpeg:
        return []
    url = validate_trusted_ai_url(base_url)
    if not url:
        raise ExternalAIError("No external Vision Scout URL is configured")
    total_bytes = 0
    files: list[tuple[str, str, bytes]] = []
    for idx, data in enumerate(frames_jpeg):
        if not data:
            raise ExternalAIError("Empty frame cannot be scored by Vision Scout")
        total_bytes += len(data)
        if total_bytes > MAX_SCOUT_BATCH_BYTES:
            raise ExternalAIError("Vision Scout batch exceeded payload size limit")
        files.append(("files[]", f"f_{idx:04d}.jpg", data))
    body, content_type = _build_multipart_jpeg_body(
        fields=[
            ("nudenet_threshold", f"{float(nudenet_threshold):.4f}"),
            ("siglip_threshold", f"{float(siglip_threshold):.4f}"),
        ],
        files=files,
    )
    request = urllib.request.Request(
        f"{url}/v1/vision/scout-batch",
        data=body,
        headers={
            "Content-Type": content_type,
            "Accept": "application/json",
            "X-Project-Id": project_id,
        },
        method="POST",
    )
    payload = _read_json_response(request, timeout=timeout)
    raw_results = payload.get("results")
    if not isinstance(raw_results, list) or len(raw_results) != len(frames_jpeg):
        raise ExternalAIError("External Vision Scout returned invalid result count")
    cleaned: list[dict[str, Any]] = []
    for entry in raw_results:
        if not isinstance(entry, dict):
            cleaned.append({
                "flagged": False,
                "nudenet_score": 0.0,
                "siglip_score": 0.0,
                "label": None,
            })
            continue
        nn = entry.get("nudenet_score", 0.0)
        sl = entry.get("siglip_score", 0.0)
        nn_score = (
            float(nn)
            if isinstance(nn, int | float) and not isinstance(nn, bool)
            else 0.0
        )
        sl_score = (
            float(sl)
            if isinstance(sl, int | float) and not isinstance(sl, bool)
            else 0.0
        )
        label = entry.get("label")
        cleaned.append({
            "flagged": bool(entry.get("flagged", False))
            or nn_score >= nudenet_threshold
            or sl_score >= siglip_threshold,
            "nudenet_score": nn_score,
            "siglip_score": sl_score,
            "label": str(label)[:80] if isinstance(label, str) and label.strip() else None,
        })
    return cleaned


MAX_REPLACE_RESPONSE_BYTES = 32 * 1024 * 1024  # 32 MiB cap for float32 replacement WAV


def probe_external_speech_replace(
    base_url: str,
    *,
    project_id: str = "ripweaver",
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Non-waking probe of /health and /v1/models on an external speech-replace server."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": "No URL configured",
        }
    headers = {"X-Project-Id": project_id, "Accept": "application/json"}
    sleeping: bool | None = None
    loaded_models: list[str] = []
    try:
        health = _read_json_response(
            urllib.request.Request(f"{url}/health", headers=headers, method="GET"),
            timeout=timeout,
        )
        if isinstance(health.get("sleeping"), bool):
            sleeping = health["sleeping"]
        if isinstance(health.get("loaded_models"), list):
            loaded_models = [
                item for item in health["loaded_models"] if isinstance(item, str)
            ]
    except ExternalAIError as exc:
        return {
            "reachable": False,
            "sleeping": None,
            "loaded_models": [],
            "models": [],
            "error": str(exc),
        }
    models: list[str] = []
    try:
        listing = _read_json_response(
            urllib.request.Request(f"{url}/v1/models", headers=headers, method="GET"),
            timeout=timeout,
        )
        models = _extract_model_ids(listing)
    except ExternalAIError:
        pass
    return {
        "reachable": True,
        "sleeping": sleeping,
        "loaded_models": loaded_models,
        "models": models,
        "error": None,
    }


def replace_remote_word_audio(
    base_url: str,
    ref_wav_bytes: bytes,
    *,
    ref_text: str,
    replacement_text: str,
    target_duration_ms: int,
    mode: str = "inpaint",
    model: str = "f5-tts-v1",
    project_id: str = "ripweaver",
    timeout: float = 60.0,
) -> bytes:
    """Send reference vocals WAV + text to /v1/audio/replace-word and return float32 WAV."""
    url = validate_trusted_ai_url(base_url)
    if not url:
        raise ExternalAIError("No external speech-replacement URL is configured")
    model_id = validate_external_model_id(model)
    if not ref_wav_bytes or len(ref_wav_bytes) > MAX_AUDIO_BYTES:
        raise ExternalAIError("Reference audio size is outside the server limit")
    body, content_type = _build_multipart_files_body(
        fields=[
            ("model", str(model_id)),
            ("mode", "clone" if mode == "clone" else "inpaint"),
            ("ref_text", ref_text[:240]),
            ("replacement_text", replacement_text[:60]),
            ("target_duration_ms", str(max(1, int(target_duration_ms)))),
            ("output_format", "wav_f32"),
        ],
        files=[("ref_audio", "ref.wav", ref_wav_bytes)],
    )
    request = urllib.request.Request(
        f"{url}/v1/audio/replace-word",
        data=body,
        headers={
            "Content-Type": content_type,
            "Accept": "audio/wav",
            "X-Project-Id": project_id,
        },
        method="POST",
    )
    return _read_binary_response(
        request, timeout=timeout, max_bytes=MAX_REPLACE_RESPONSE_BYTES
    )
