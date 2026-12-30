"""Zero-dependency loopback-guarded MCP stdio server for RipWeaver."""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mkv_episode_matcher import __version__

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_BASE_URL = "http://127.0.0.1:8001"
SERVER_INSTRUCTIONS = (
    "RipWeaver is a local-first optical-disc ripping, episode/movie matching, "
    "Family Planning review (with vocal-stem audio muting), HandBrake transcoding, "
    "and collision-refusing media-library organization app at http://127.0.0.1:8001. "
    "When helping with first-time setup or troubleshooting, call "
    "`ripweaver_onboarding_check` first and read the `ripweaver://onboarding-guide` "
    "resource (or invoke the `ripweaver_first_time_setup` prompt). Never ask users "
    "to paste API keys or .env contents into chat; never touch triage- files; and "
    "always confirm with the user before calling `ripweaver_eject_drive` or "
    "`ripweaver_start_family_render`."
)
_FALLBACK_ONBOARDING_GUIDE = (
    "# RipWeaver AI Setup Guide\n\n"
    "1. Call `ripweaver_onboarding_check` to inspect missing tools, folders, and credential flags.\n"
    "2. Configure MakeMKV, HandBrakeCLI, FFmpeg, FFprobe, and separate staging/library roots in Settings.\n"
    "3. Enter API keys in Settings or via `mkv-match credentials <name>` (never in chat).\n"
    "4. Optional Family Planning: run `mkv-match family-filter install-timing --confirm-install`, "
    "pull Ollama `qwen3-vl:4b-instruct` (or `qwen3-vl:8b-instruct` on a dedicated GPU server), "
    "and install a vocal-stem separator via `mkv-match family-filter install-separator --backend cpu|directml|cuda|coreml --confirm-install`.\n"
    "5. Always confirm with the user before ejecting drives or starting Family renders.\n"
)


def _load_onboarding_guide() -> str:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "docs" / "AI_SETUP_GUIDE.md")
    candidates.append(
        Path(__file__).resolve().parent.parent / "docs" / "AI_SETUP_GUIDE.md"
    )
    for path in candidates:
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except OSError:
            continue
    return _FALLBACK_ONBOARDING_GUIDE


SCAN_MODES = [
    "guided_vision",
    "coarse_to_fine",
    "split_dialogue_vision",
    "balanced",
    "fast_vision",
    "thorough",
    "audio_only",
]
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024


class MCPError(RuntimeError):
    """Sanitized error returned to MCP clients."""


def validate_loopback_base_url(raw: str) -> str:
    """Allow only loopback HTTP(S) base URLs with no credentials, query, or fragment."""
    cleaned = (raw or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise MCPError("RipWeaver MCP base URL must use http:// or https://")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise MCPError(
            "RipWeaver MCP base URL must not include credentials, query, or fragment"
        )
    host = (parsed.hostname or "").strip().lower().strip("[]")
    if host != "localhost":
        try:
            addr = ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError as exc:
            raise MCPError(
                "RipWeaver MCP base URL must point to a loopback address"
            ) from exc
        if not addr.is_loopback:
            raise MCPError("RipWeaver MCP base URL must point to a loopback address")
    return cleaned


class _LoopbackClient:
    """Minimal loopback HTTP JSON client matching require_local_control headers."""

    def __init__(self, base_url: str, *, timeout: float = 15.0) -> None:
        self.base_url = validate_loopback_base_url(base_url)
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[bool, Any]:
        """Return (online, parsed_json). Raises MCPError on HTTP errors."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Accept": "application/json",
            "Origin": self.base_url,
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = f"HTTP {exc.code}"
            try:
                err_body = json.loads(exc.read(4096).decode("utf-8"))
                if isinstance(err_body, dict) and err_body.get("detail"):
                    detail = f"HTTP {exc.code}: {err_body['detail']}"
            except (OSError, ValueError, UnicodeDecodeError):
                pass
            raise MCPError(detail) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            return False, None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise MCPError("RipWeaver API response exceeded size limit")
        try:
            return True, json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError) as exc:
            raise MCPError("RipWeaver API returned invalid JSON") from exc

    def require_online(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        online, payload = self.request(method, path, body=body, timeout=timeout)
        if not online:
            raise MCPError(
                f"RipWeaver server is offline at {self.base_url}. "
                "Start it with `mkv-match serve`."
            )
        return payload


def _offline_config() -> dict[str, Any]:
    from mkv_episode_matcher.backend.routers.system import _public_config
    from mkv_episode_matcher.core.config_manager import get_config_manager

    return _public_config(get_config_manager().load())


def _offline_jobs() -> dict[str, Any]:
    from mkv_episode_matcher.core.config_manager import get_config_manager
    from mkv_episode_matcher.disc.orchestration_store import OrchestrationStore

    cfg = get_config_manager().load()
    db_path = cfg.cache_dir.parent / "orchestration" / "jobs.sqlite3"
    if not db_path.is_file():
        return {"server_online": False, "jobs": []}
    store = OrchestrationStore(db_path)
    jobs = store.list_jobs(limit=50)
    return {
        "server_online": False,
        "automatic_family_scan": bool(cfg.automatic_family_scan),
        "default_family_scan_mode": str(getattr(cfg, "family_scan_mode", "balanced")),
        "jobs": [
            {
                "job_id": j.job_id,
                "state": j.state,
                "plan_sha256": j.plan_sha256,
                "created_at": j.created_at,
                "updated_at": j.updated_at,
            }
            for j in jobs
        ],
    }


def _offline_family_queue() -> dict[str, Any]:
    from mkv_episode_matcher.core.config_manager import get_config_manager
    from mkv_episode_matcher.disc.orchestration_store import OrchestrationStore

    cfg = get_config_manager().load()
    db_path = cfg.cache_dir.parent / "orchestration" / "jobs.sqlite3"
    if not db_path.is_file():
        return {"server_online": False, "items": []}
    store = OrchestrationStore(db_path)
    default_mode = str(getattr(cfg, "family_scan_mode", "balanced"))
    return {
        "server_online": False,
        "items": store.list_family_scan_queue(
            default=bool(cfg.automatic_family_scan),
            default_mode=default_mode,
        ),
        "worker": {
            "automatic_family_scan": bool(cfg.automatic_family_scan),
            "default_scan_mode": default_mode,
        },
    }


def _offline_family_sessions(include_archived: bool) -> dict[str, Any]:
    from mkv_episode_matcher.backend.family_review_store import FamilyReviewStore

    sessions = FamilyReviewStore().list_sessions()
    if not include_archived:
        sessions = [row for row in sessions if not row.get("archived")]
    return {"server_online": False, "sessions": sessions}


def _quote_seg(value: Any, name: str) -> str:
    text = str(value or "").strip()
    if not text or "/" in text or "\\" in text or ".." in text:
        raise MCPError(f"Invalid {name}")
    return urllib.parse.quote(text, safe="")


def _filter_session_detail(
    payload: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any]:
    words = payload.get("words")
    if not isinstance(words, list):
        return payload
    query = str(args.get("word_query") or "").strip().casefold()
    max_words = args.get("max_words", 80)
    max_words = (
        max(0, min(500, int(max_words)))
        if isinstance(max_words, int) and not isinstance(max_words, bool)
        else 80
    )
    if query:
        matched = [w for w in words if query in str(w.get("text", "")).casefold()]
    else:
        matched = words
    result = dict(payload)
    result["total_word_count"] = len(words)
    result["words_truncated"] = len(matched) > max_words
    result["words"] = matched[:max_words]
    return result


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    destructive: bool
    handler: Callable[[_LoopbackClient, dict[str, Any]], Any]


def _bool_configured_map(
    cfg: dict[str, Any], mapping: list[tuple[str, str]]
) -> dict[str, bool]:
    return {
        label: bool(isinstance(cfg.get(field), str) and cfg.get(field).strip())
        for label, field in mapping
    }


def _build_onboarding_checklist(
    cfg: dict[str, Any],
    family_setup: dict[str, Any] | None,
    *,
    server_online: bool,
    drives_online: bool,
) -> dict[str, Any]:
    tools = _bool_configured_map(
        cfg,
        [
            ("makemkv", "makemkv_path"),
            ("handbrake", "handbrake_path"),
            ("ffmpeg", "ffmpeg_path"),
            ("ffprobe", "ffprobe_path"),
            ("tesseract", "tesseract_path"),
        ],
    )
    folders = _bool_configured_map(
        cfg,
        [
            ("rip_output_root", "rip_output_root"),
            ("transcode_output_root", "transcode_output_root"),
            ("deletion_staging_root", "deletion_staging_root"),
            ("jellyfin_tv_root", "jellyfin_tv_root"),
            ("jellyfin_movie_root", "jellyfin_movie_root"),
            ("media_triage_folder", "media_triage_folder"),
        ],
    )
    raw_creds = cfg.get("credential_status")
    credentials = {
        str(k): bool(v.get("configured"))
        for k, v in (raw_creds.items() if isinstance(raw_creds, dict) else ())
        if isinstance(v, dict)
    }
    ext_enabled = bool(cfg.get("external_ai_enabled"))
    ext_ollama = bool(
        isinstance(cfg.get("external_ollama_url"), str)
        and cfg.get("external_ollama_url").strip()
    )
    vision_model = (
        str(cfg.get("external_ollama_vision_model") or "qwen3-vl:8b-instruct")
        if ext_enabled and ext_ollama
        else str(cfg.get("family_vision_model") or "qwen3-vl:4b-instruct")
    )
    missing: list[str] = []
    if not server_online:
        missing.append(
            "Start RipWeaver Web UI (`RipWeaver.exe` or `uv run mkv-match serve`)"
        )
    for name in ("makemkv", "handbrake", "ffmpeg", "ffprobe"):
        if not tools[name]:
            missing.append(f"Configure {name} executable path in Settings")
    for field in ("rip_output_root", "transcode_output_root"):
        if not folders[field]:
            missing.append(f"Set separate staging folder: {field}")
    if not (folders["jellyfin_tv_root"] or folders["jellyfin_movie_root"]):
        missing.append(
            "Set at least one library root (jellyfin_tv_root or jellyfin_movie_root)"
        )
    return {
        "server_online": server_online,
        "drives_online": drives_online,
        "tools": tools,
        "folders": folders,
        "credentials": credentials,
        "family_setup": {
            "automatic_family_scan": bool(cfg.get("automatic_family_scan")),
            "family_scan_mode": str(cfg.get("family_scan_mode") or "balanced"),
            "vision_model": vision_model,
            "audio_mute_mode": str(cfg.get("family_audio_mute_mode") or "stem"),
            "preview_stem_mute": cfg.get("family_preview_stem_mute") is not False,
            "timing_configured": bool(cfg.get("family_timing_python")),
            "separator_configured": bool(cfg.get("family_audio_sep_python")),
            "timing_detected": list(family_setup.get("detected", []))
            if family_setup
            else [],
            "separator_detected": list(family_setup.get("separator_detected", []))
            if family_setup
            else [],
            "timing_install_command": family_setup.get("timing_install_command")
            if family_setup
            else None,
            "separator_install_commands": family_setup.get("separator_install_commands")
            if family_setup
            else None,
        },
        "external_ai": {
            "enabled": ext_enabled,
            "asr_configured": bool(cfg.get("external_asr_url")),
            "ollama_configured": ext_ollama,
            "llm_configured": bool(cfg.get("external_llm_url")),
            "audio_sep_configured": bool(cfg.get("external_audio_sep_url")),
        },
        "missing_required": missing,
    }


def _handle_onboarding_check(client: _LoopbackClient, _args: dict[str, Any]) -> Any:
    online, status_payload = client.request("GET", "/system/status")
    cfg_online, cfg_payload = client.request("GET", "/system/config")
    cfg = (
        cfg_payload
        if (cfg_online and isinstance(cfg_payload, dict))
        else _offline_config()
    )
    setup_payload: dict[str, Any] | None = None
    drives_online = False
    if online:
        s_ok, s_data = client.request("GET", "/system/family/setup")
        if s_ok and isinstance(s_data, dict):
            setup_payload = s_data
        d_ok, _ = client.request("GET", "/rip/drives")
        drives_online = d_ok
    checklist = _build_onboarding_checklist(
        cfg,
        setup_payload,
        server_online=online,
        drives_online=drives_online,
    )
    if online and isinstance(status_payload, dict):
        checklist["version"] = status_payload.get("version")
    else:
        checklist["version"] = __version__
    return checklist


def _handle_status(client: _LoopbackClient, _args: dict[str, Any]) -> Any:
    online, payload = client.request("GET", "/system/status")
    if online and isinstance(payload, dict):
        return {"server_online": True, **payload}
    return {
        "server_online": False,
        "version": __version__,
        "status": "offline",
        "base_url": client.base_url,
    }


def _handle_get_settings(client: _LoopbackClient, _args: dict[str, Any]) -> Any:
    online, payload = client.request("GET", "/system/config")
    if online and isinstance(payload, dict):
        return {"server_online": True, "config": payload}
    return {"server_online": False, "config": _offline_config()}


def _handle_list_drives(client: _LoopbackClient, _args: dict[str, Any]) -> Any:
    return client.require_online("GET", "/rip/drives")


def _handle_list_jobs(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    limit = args.get("limit", 20)
    limit = (
        max(1, min(200, int(limit)))
        if isinstance(limit, int) and not isinstance(limit, bool)
        else 20
    )
    online, payload = client.request("GET", "/rip/jobs")
    if online and isinstance(payload, dict):
        data = dict(payload)
        jobs = data.get("jobs")
        if isinstance(jobs, list):
            data["jobs"] = jobs[:limit]
        return {"server_online": True, **data}
    offline = _offline_jobs()
    offline["jobs"] = offline["jobs"][:limit]
    return offline


def _handle_list_pipeline(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    payload = client.require_online("GET", "/rip/pipeline/items")
    stage = args.get("stage")
    state = args.get("state")
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        items = payload["items"]
        if stage:
            items = [i for i in items if i.get("stage") == stage]
        if state:
            items = [i for i in items if i.get("state") == state]
        return {**payload, "items": items}
    return payload


def _handle_family_queue(client: _LoopbackClient, _args: dict[str, Any]) -> Any:
    online, payload = client.request("GET", "/family/queue")
    if online and isinstance(payload, dict):
        return {"server_online": True, **payload}
    return _offline_family_queue()


def _handle_list_sessions(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    include_archived = bool(args.get("include_archived", True))
    online, payload = client.request("GET", "/family/sessions")
    if online and isinstance(payload, dict):
        sessions = payload.get("sessions", [])
        if not include_archived and isinstance(sessions, list):
            sessions = [s for s in sessions if not s.get("archived")]
        return {"server_online": True, "sessions": sessions}
    return _offline_family_sessions(include_archived)


def _handle_get_session(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    sid = _quote_seg(args.get("session_id"), "session_id")
    payload = client.require_online("GET", f"/family/sessions/{sid}")
    if isinstance(payload, dict):
        return _filter_session_detail(payload, args)
    return payload


def _handle_render_status(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    sid = _quote_seg(args.get("session_id"), "session_id")
    return client.require_online("GET", f"/family/sessions/{sid}/render-status")


def _handle_check_external_ai(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    body: dict[str, Any] = {}
    keys = (
        "external_asr_url",
        "external_ollama_url",
        "external_llm_url",
        "external_audio_sep_url",
    )
    if any(args.get(k) for k in keys):
        body = {k: args.get(k) for k in keys if args.get(k)}
    else:
        online, cfg = client.request("GET", "/system/config")
        if online and isinstance(cfg, dict):
            body = {k: cfg.get(k) for k in keys if cfg.get(k)}
    return client.require_online(
        "POST", "/system/external-ai/check", body=body, timeout=20.0
    )


def _handle_pipeline_pause_resume(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    action = str(args.get("action") or "").strip().lower()
    if action not in ("pause", "resume"):
        raise MCPError("action must be 'pause' or 'resume'")
    return client.require_online("POST", f"/rip/pipeline/{action}")


def _handle_family_queue_action(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    job_id = _quote_seg(args.get("job_id"), "job_id")
    media_id = _quote_seg(args.get("media_id"), "media_id")
    action = str(args.get("action") or "").strip().lower()
    if action not in ("retry", "skip"):
        raise MCPError("action must be 'retry' or 'skip'")
    return client.require_online("POST", f"/family/queue/{job_id}/{media_id}/{action}")


def _handle_set_scan_mode(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    job_id = _quote_seg(args.get("job_id"), "job_id")
    media_id = _quote_seg(args.get("media_id"), "media_id")
    mode = args.get("scan_mode")
    if mode is not None and mode not in SCAN_MODES:
        raise MCPError(f"scan_mode must be one of {SCAN_MODES} or null")
    scope = str(args.get("scope") or "video").strip().lower()
    if scope not in ("video", "disc"):
        raise MCPError("scope must be 'video' or 'disc'")
    return client.require_online(
        "PUT",
        f"/family/queue/{job_id}/{media_id}/scan-mode",
        body={"scan_mode": mode, "scope": scope},
    )


def _handle_set_default_family_scan(
    client: _LoopbackClient, args: dict[str, Any]
) -> Any:
    if not isinstance(args.get("enabled"), bool):
        raise MCPError("enabled must be a boolean")
    return client.require_online(
        "POST",
        "/rip/family-scan/default",
        body={
            "enabled": args["enabled"],
            "release_waiting": bool(args.get("release_waiting", False)),
        },
    )


def _handle_revise_finding(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    sid = _quote_seg(args.get("session_id"), "session_id")
    op = str(args.get("op") or "").strip()
    if op not in ("override", "undo", "include_profanity"):
        raise MCPError("op must be 'override', 'undo', or 'include_profanity'")
    body: dict[str, Any] = {"op": op}
    for key in (
        "finding_id",
        "decision",
        "start_ms",
        "end_ms",
        "include_profanity",
    ):
        if key in args and args[key] is not None:
            body[key] = args[key]
    return client.require_online("POST", f"/family/sessions/{sid}/revise", body=body)


def _handle_archive_session(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    sid = _quote_seg(args.get("session_id"), "session_id")
    if not isinstance(args.get("archived"), bool):
        raise MCPError("archived must be a boolean")
    return client.require_online(
        "POST",
        f"/family/sessions/{sid}/archive",
        body={"archived": args["archived"]},
    )


def _handle_eject_drive(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    if args.get("confirm_eject") is not True:
        raise MCPError("Refusing to eject drive without explicit confirm_eject=true")
    idx = args.get("drive_index")
    if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
        raise MCPError("drive_index must be a non-negative integer")
    return client.require_online(
        "POST",
        f"/rip/drives/{idx}/eject",
        body={"confirm_eject": True},
    )


def _handle_start_render(client: _LoopbackClient, args: dict[str, Any]) -> Any:
    if args.get("confirm_render") is not True:
        raise MCPError(
            "Refusing to start Family render without explicit confirm_render=true"
        )
    sid = _quote_seg(args.get("session_id"), "session_id")
    digest = str(args.get("revision_sha256") or "").strip()
    if len(digest) != 64:
        raise MCPError("revision_sha256 must be a 64-character SHA-256 hex digest")
    body: dict[str, Any] = {
        "revision_sha256": digest,
        "confirm_render": True,
        "render_mode": str(args.get("render_mode") or "single_pass_ffmpeg"),
        "destination_mode": str(args.get("destination_mode") or "jellyfin"),
        "allow_incomplete": bool(args.get("allow_incomplete", False)),
    }
    for key in (
        "media_kind",
        "library_title",
        "edition_label",
        "season_number",
        "episode_id",
        "destination_path",
    ):
        if key in args and args[key] is not None:
            body[key] = args[key]
    if args.get("library_year") is not None:
        year_text = str(args["library_year"]).strip()
        if year_text:
            body["library_year"] = year_text
    if args.get("handbrake_profile_id") is not None:
        body["handbrake_profile_id"] = args["handbrake_profile_id"]
    elif args.get("profile_id") is not None:
        body["handbrake_profile_id"] = args["profile_id"]
    return client.require_online(
        "POST", f"/family/sessions/{sid}/render", body=body, timeout=30.0
    )


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "ripweaver_onboarding_check",
        "Inspect RipWeaver first-time setup readiness: missing executables, staging/library folders, credential configured flags (no secrets), Family analyzer/separator detection, and install commands.",
        {"type": "object", "properties": {}},
        True,
        False,
        _handle_onboarding_check,
    ),
    ToolSpec(
        "ripweaver_status",
        "Get RipWeaver server status and version (works offline).",
        {"type": "object", "properties": {}},
        True,
        False,
        _handle_status,
    ),
    ToolSpec(
        "ripweaver_get_settings",
        "Read non-secret public RipWeaver settings (never exposes API keys or .env).",
        {"type": "object", "properties": {}},
        True,
        False,
        _handle_get_settings,
    ),
    ToolSpec(
        "ripweaver_list_drives",
        "List detected optical drives and loaded disc status.",
        {"type": "object", "properties": {}},
        True,
        False,
        _handle_list_drives,
    ),
    ToolSpec(
        "ripweaver_list_jobs",
        "List recent rip orchestration jobs (works offline from SQLite).",
        {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200}},
        },
        True,
        False,
        _handle_list_jobs,
    ),
    ToolSpec(
        "ripweaver_list_pipeline",
        "List processing pipeline items with optional stage/state filters.",
        {
            "type": "object",
            "properties": {
                "stage": {"type": "string"},
                "state": {"type": "string"},
            },
        },
        True,
        False,
        _handle_list_pipeline,
    ),
    ToolSpec(
        "ripweaver_family_queue",
        "List the Family Planning scan queue, live progress, and scan modes.",
        {"type": "object", "properties": {}},
        True,
        False,
        _handle_family_queue,
    ),
    ToolSpec(
        "ripweaver_list_family_sessions",
        "List saved Family Review sessions (works offline).",
        {
            "type": "object",
            "properties": {"include_archived": {"type": "boolean"}},
        },
        True,
        False,
        _handle_list_sessions,
    ),
    ToolSpec(
        "ripweaver_get_family_session",
        "Get Family Review session findings, edits, and bounded transcript word search.",
        {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "word_query": {"type": "string"},
                "max_words": {"type": "integer", "minimum": 0, "maximum": 500},
            },
        },
        True,
        False,
        _handle_get_session,
    ),
    ToolSpec(
        "ripweaver_family_render_status",
        "Check live render progress percentage and completion status for a session.",
        {
            "type": "object",
            "required": ["session_id"],
            "properties": {"session_id": {"type": "string"}},
        },
        True,
        False,
        _handle_render_status,
    ),
    ToolSpec(
        "ripweaver_check_external_ai",
        "Run non-waking health checks against external ASR, Ollama, LLM, and Audio Separator servers.",
        {
            "type": "object",
            "properties": {
                "external_asr_url": {"type": "string"},
                "external_ollama_url": {"type": "string"},
                "external_llm_url": {"type": "string"},
                "external_audio_sep_url": {"type": "string"},
            },
        },
        True,
        False,
        _handle_check_external_ai,
    ),
    ToolSpec(
        "ripweaver_pipeline_pause_resume",
        "Pause or resume the RipWeaver downstream processing queue.",
        {
            "type": "object",
            "required": ["action"],
            "properties": {"action": {"type": "string", "enum": ["pause", "resume"]}},
        },
        False,
        False,
        _handle_pipeline_pause_resume,
    ),
    ToolSpec(
        "ripweaver_family_queue_action",
        "Retry a failed/skipped Family scan or skip a waiting/failed scan straight to transcoding.",
        {
            "type": "object",
            "required": ["job_id", "media_id", "action"],
            "properties": {
                "job_id": {"type": "string"},
                "media_id": {"type": "string"},
                "action": {"type": "string", "enum": ["retry", "skip"]},
            },
        },
        False,
        False,
        _handle_family_queue_action,
    ),
    ToolSpec(
        "ripweaver_set_family_scan_mode",
        "Set the Family scan mode for a single video or an entire disc.",
        {
            "type": "object",
            "required": ["job_id", "media_id", "scan_mode"],
            "properties": {
                "job_id": {"type": "string"},
                "media_id": {"type": "string"},
                "scan_mode": {
                    "type": ["string", "null"],
                    "enum": [*SCAN_MODES, None],
                },
                "scope": {"type": "string", "enum": ["video", "disc"]},
            },
        },
        False,
        False,
        _handle_set_scan_mode,
    ),
    ToolSpec(
        "ripweaver_set_default_family_scan",
        "Toggle the global automatic Family Planning default and optionally release waiting items.",
        {
            "type": "object",
            "required": ["enabled"],
            "properties": {
                "enabled": {"type": "boolean"},
                "release_waiting": {"type": "boolean"},
            },
        },
        False,
        False,
        _handle_set_default_family_scan,
    ),
    ToolSpec(
        "ripweaver_revise_family_finding",
        "Revise a Family Review finding (override mute/skip/restore, undo, or toggle profanity).",
        {
            "type": "object",
            "required": ["session_id", "op"],
            "properties": {
                "session_id": {"type": "string"},
                "op": {
                    "type": "string",
                    "enum": ["override", "undo", "include_profanity"],
                },
                "finding_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["mute", "skip", "restore"]},
                "start_ms": {"type": "integer", "minimum": 0},
                "end_ms": {"type": "integer", "minimum": 1},
                "include_profanity": {"type": "boolean"},
            },
        },
        False,
        False,
        _handle_revise_finding,
    ),
    ToolSpec(
        "ripweaver_archive_family_session",
        "Archive or unarchive a completed Family Review session.",
        {
            "type": "object",
            "required": ["session_id", "archived"],
            "properties": {
                "session_id": {"type": "string"},
                "archived": {"type": "boolean"},
            },
        },
        False,
        False,
        _handle_archive_session,
    ),
    ToolSpec(
        "ripweaver_eject_drive",
        "Eject an optical drive tray (requires explicit confirm_eject=true).",
        {
            "type": "object",
            "required": ["drive_index", "confirm_eject"],
            "properties": {
                "drive_index": {"type": "integer", "minimum": 0},
                "confirm_eject": {"type": "boolean"},
            },
        },
        False,
        True,
        _handle_eject_drive,
    ),
    ToolSpec(
        "ripweaver_start_family_render",
        "Start rendering an approved Family Review revision (requires confirm_render=true).",
        {
            "type": "object",
            "required": ["session_id", "revision_sha256", "confirm_render"],
            "properties": {
                "session_id": {"type": "string"},
                "revision_sha256": {"type": "string"},
                "confirm_render": {"type": "boolean"},
                "render_mode": {"type": "string"},
                "destination_mode": {"type": "string", "enum": ["jellyfin", "custom"]},
                "media_kind": {"type": "string", "enum": ["movie", "tv"]},
                "library_title": {"type": "string"},
                "library_year": {"type": ["string", "integer"]},
                "edition_label": {"type": "string"},
                "season_number": {"type": "integer"},
                "episode_id": {"type": "string"},
                "profile_id": {"type": "string"},
                "destination_path": {"type": "string"},
                "allow_incomplete": {"type": "boolean"},
            },
        },
        False,
        True,
        _handle_start_render,
    ),
)

_TOOL_MAP = {spec.name: spec for spec in TOOLS}
RESOURCES: tuple[dict[str, str], ...] = (
    {
        "uri": "ripweaver://onboarding-guide",
        "name": "RipWeaver AI Setup & Orientation Guide",
        "description": "Complete onboarding checklist, architecture overview, and safety rules for AI assistants.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "ripweaver://status",
        "name": "RipWeaver Status",
        "description": "Server status, version, and reachability.",
        "mimeType": "application/json",
    },
    {
        "uri": "ripweaver://family/queue",
        "name": "Family Planning Queue",
        "description": "Current Family Planning queue, live progress, and scan modes.",
        "mimeType": "application/json",
    },
    {
        "uri": "ripweaver://drives",
        "name": "Optical Drives",
        "description": "Detected optical drives and loaded discs.",
        "mimeType": "application/json",
    },
)
PROMPTS: tuple[dict[str, Any], ...] = (
    {
        "name": "ripweaver_first_time_setup",
        "description": "Walk a new user through first-time RipWeaver setup safely using live diagnostics and the AI Setup Guide.",
        "arguments": [],
    },
)


def _jsonrpc_result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _jsonrpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": message},
    }


def _handle_initialize(msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    requested = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSIONS[0])
    negotiated = (
        requested
        if requested in SUPPORTED_PROTOCOL_VERSIONS
        else SUPPORTED_PROTOCOL_VERSIONS[0]
    )
    return _jsonrpc_result(
        msg_id,
        {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"listChanged": False},
                "prompts": {"listChanged": False},
            },
            "serverInfo": {"name": "ripweaver", "version": __version__},
            "instructions": SERVER_INSTRUCTIONS,
        },
    )


def _handle_tools_list(msg_id: Any, read_only: bool) -> dict[str, Any]:
    items = [
        {
            "name": spec.name,
            "description": spec.description,
            "inputSchema": spec.input_schema,
            "annotations": {
                "readOnlyHint": spec.read_only,
                "destructiveHint": spec.destructive,
                "openWorldHint": False,
            },
        }
        for spec in TOOLS
        if not read_only or spec.read_only
    ]
    return _jsonrpc_result(msg_id, {"tools": items})


def _handle_tools_call(
    msg_id: Any, params: dict[str, Any], client: _LoopbackClient, read_only: bool
) -> dict[str, Any]:
    name = str(params.get("name") or "")
    spec = _TOOL_MAP.get(name)
    if spec is None:
        return _jsonrpc_error(msg_id, -32602, f"Unknown tool: {name}")
    if read_only and not spec.read_only:
        return _jsonrpc_error(
            msg_id, -32001, f"Tool '{name}' is disabled in read-only mode"
        )
    args = params.get("arguments")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return _jsonrpc_error(msg_id, -32602, "Tool arguments must be an object")
    try:
        payload = spec.handler(client, args)
        return _jsonrpc_result(
            msg_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, indent=2, ensure_ascii=False),
                    }
                ],
                "isError": False,
            },
        )
    except MCPError as exc:
        return _jsonrpc_result(
            msg_id,
            {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            },
        )
    except Exception as exc:
        return _jsonrpc_result(
            msg_id,
            {
                "content": [{"type": "text", "text": f"Error: {type(exc).__name__}"}],
                "isError": True,
            },
        )


def _handle_resources_read(
    msg_id: Any, params: dict[str, Any], client: _LoopbackClient
) -> dict[str, Any]:
    uri = str(params.get("uri") or "")
    if uri == "ripweaver://onboarding-guide":
        return _jsonrpc_result(
            msg_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "text/markdown",
                        "text": _load_onboarding_guide(),
                    }
                ]
            },
        )
    try:
        if uri == "ripweaver://status":
            payload = _handle_status(client, {})
        elif uri == "ripweaver://family/queue":
            payload = _handle_family_queue(client, {})
        elif uri == "ripweaver://drives":
            payload = _handle_list_drives(client, {})
        else:
            return _jsonrpc_error(msg_id, -32002, f"Unknown resource: {uri}")
    except MCPError as exc:
        return _jsonrpc_error(msg_id, -32000, str(exc))
    return _jsonrpc_result(
        msg_id,
        {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(payload, indent=2, ensure_ascii=False),
                }
            ]
        },
    )


def _handle_prompts_get(msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "")
    if name != "ripweaver_first_time_setup":
        return _jsonrpc_error(msg_id, -32602, f"Unknown prompt: {name}")
    guide = _load_onboarding_guide()
    return _jsonrpc_result(
        msg_id,
        {
            "description": PROMPTS[0]["description"],
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            "Please help me finish setting up RipWeaver for the first time. "
                            "Start by calling `ripweaver_onboarding_check`, then walk me through "
                            "each missing item one step at a time using the guide below:\n\n"
                            + guide
                        ),
                    },
                }
            ],
        },
    )


def handle_message(
    message: dict[str, Any], client: _LoopbackClient, *, read_only: bool = False
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message; return None for notifications."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if msg_id is None:
        return None
    if method == "initialize":
        return _handle_initialize(msg_id, params)
    if method == "ping":
        return _jsonrpc_result(msg_id, {})
    if method == "tools/list":
        return _handle_tools_list(msg_id, read_only)
    if method == "tools/call":
        return _handle_tools_call(msg_id, params, client, read_only)
    if method == "resources/list":
        return _jsonrpc_result(msg_id, {"resources": list(RESOURCES)})
    if method == "resources/read":
        return _handle_resources_read(msg_id, params, client)
    if method == "prompts/list":
        return _jsonrpc_result(msg_id, {"prompts": list(PROMPTS)})
    if method == "prompts/get":
        return _handle_prompts_get(msg_id, params)
    return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")


def run_stdio_server(
    *, base_url: str = DEFAULT_BASE_URL, read_only: bool = False
) -> int:
    """Run the newline-delimited JSON-RPC 2.0 MCP server over stdin/stdout."""
    client = _LoopbackClient(base_url)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            resp = _jsonrpc_error(None, -32700, "Parse error")
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        if not isinstance(message, dict):
            resp = _jsonrpc_error(None, -32600, "Invalid Request")
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        response = handle_message(message, client, read_only=read_only)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run RipWeaver's loopback-guarded MCP stdio server."
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="Loopback RipWeaver Web UI URL (default: http://127.0.0.1:8001)",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Expose only read-only inspection tools.",
    )
    args = parser.parse_args(argv)
    try:
        return run_stdio_server(base_url=args.base_url, read_only=args.read_only)
    except MCPError as exc:
        print(f"ripweaver mcp error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
