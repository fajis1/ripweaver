"""Unit and stdio subprocess tests for the RipWeaver MCP server."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mkv_episode_matcher import mcp_server


def _route_fake_get(path: str) -> tuple[int, dict]:
    if path == "/system/status":
        return 200, {"status": "ready", "version": "1.4.0"}
    if path == "/system/config":
        return 200, {
            "makemkv_path": "C:/tools/makemkvcon.exe",
            "ffmpeg_path": "C:/tools/ffmpeg.exe",
            "ffprobe_path": "C:/tools/ffprobe.exe",
            "handbrake_path": "",
            "rip_output_root": "D:/staging/rips",
            "transcode_output_root": "",
            "jellyfin_movie_root": "E:/Movies",
            "credential_status": {
                "tmdb": {"configured": True, "last4": "1234"},
                "opensubtitles-api": {"configured": False, "last4": None},
            },
            "family_scan_mode": "split_dialogue_vision",
            "external_ai_enabled": True,
            "external_ollama_url": "http://127.0.0.1:11435",
            "external_ollama_vision_model": "qwen3-vl:8b-instruct",
        }
    if path == "/system/family/setup":
        return 200, {
            "detected": [{"label": "Timing", "python": "py.exe", "snapshot": None}],
            "separator_detected": [],
            "timing_install_command": "mkv-match family-filter install-timing --confirm-install",
            "separator_install_commands": {
                "cpu": "mkv-match family-filter install-separator --backend cpu --confirm-install"
            },
        }
    if path == "/rip/drives":
        return 200, {"drives": [{"drive_index": 0, "has_disc": False}]}
    if path == "/family/queue":
        return 200, {"items": [], "worker": {"queue_paused": False}}
    if path == "/family/sessions/fam-123":
        words = [{"text": f"word{i}", "start": i, "end": i + 0.5} for i in range(120)]
        words[50]["text"] = "needleword"
        return 200, {
            "session": {"session_id": "fam-123"},
            "findings": [{"finding_id": "f1"}],
            "words": words,
        }
    return 404, {"detail": "Not found"}


def _route_fake_write(method: str, path: str, body: dict | None) -> tuple[int, dict]:
    if method == "POST" and path == "/rip/drives/0/eject":
        return 200, {"ejected": True}
    if method == "POST" and path == "/family/sessions/fam-123/render":
        return 200, {"status": "running", "session_id": "fam-123"}
    if method == "PUT" and path == "/family/queue/job-1/media-1/scan-mode":
        assert body is not None
        return 200, {
            "updated": True,
            "scope": body["scope"],
            "scan_mode": body["scan_mode"],
            "scan_mode_source": "disc",
        }
    return 404, {"detail": "Not found"}


def _start_fake_ripweaver():
    requests_seen: list[tuple[str, str, dict | None, str | None]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _respond(self, code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> dict | None:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return None
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self):  # noqa: N802
            requests_seen.append(("GET", self.path, None, self.headers.get("Origin")))
            self._respond(*_route_fake_get(self.path))

        def do_POST(self):  # noqa: N802
            body = self._read_body()
            requests_seen.append(("POST", self.path, body, self.headers.get("Origin")))
            self._respond(*_route_fake_write("POST", self.path, body))

        def do_PUT(self):  # noqa: N802
            body = self._read_body()
            requests_seen.append(("PUT", self.path, body, self.headers.get("Origin")))
            self._respond(*_route_fake_write("PUT", self.path, body))

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", requests_seen


def test_validate_loopback_base_url():
    assert mcp_server.validate_loopback_base_url("http://127.0.0.1:8001/") == (
        "http://127.0.0.1:8001"
    )
    assert mcp_server.validate_loopback_base_url("http://localhost:8001") == (
        "http://localhost:8001"
    )
    assert mcp_server.validate_loopback_base_url("http://[::1]:8001") == (
        "http://[::1]:8001"
    )
    for bad in (
        "http://192.168.1.50:8001",
        "https://example.com",
        "ftp://127.0.0.1:8001",
        "http://user:pass@127.0.0.1:8001",
        "http://127.0.0.1:8001?foo=bar",
    ):
        with pytest.raises(mcp_server.MCPError):
            mcp_server.validate_loopback_base_url(bad)


def test_protocol_lifecycle_read_only_and_confirmation_guardrails():
    server, base_url, seen = _start_fake_ripweaver()
    try:
        client = mcp_server._LoopbackClient(base_url)

        init = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            client,
        )
        assert init is not None
        assert init["result"]["protocolVersion"] == "2025-03-26"
        assert init["result"]["serverInfo"]["name"] == "ripweaver"
        assert "prompts" in init["result"]["capabilities"]
        assert "ripweaver_onboarding_check" in init["result"]["instructions"]

        # Notification produces no response.
        assert (
            mcp_server.handle_message(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}, client
            )
            is None
        )
        assert mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "ping"}, client
        ) == {"jsonrpc": "2.0", "id": 2, "result": {}}

        full_tools = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            client,
            read_only=False,
        )["result"]["tools"]
        ro_tools = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
            client,
            read_only=True,
        )["result"]["tools"]
        assert len(full_tools) == 19
        assert len(ro_tools) == 11
        assert all(t["annotations"]["readOnlyHint"] for t in ro_tools)

        # Read-only mode blocks mutating tools.
        blocked = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_eject_drive",
                    "arguments": {"drive_index": 0, "confirm_eject": True},
                },
            },
            client,
            read_only=True,
        )
        assert blocked["error"]["code"] == -32001

        # Confirmation flags refuse before calling HTTP.
        eject_refused = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_eject_drive",
                    "arguments": {"drive_index": 0, "confirm_eject": False},
                },
            },
            client,
        )
        assert eject_refused["result"]["isError"] is True
        assert not any(path.endswith("/eject") for _, path, _, _ in seen)

        render_refused = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_start_family_render",
                    "arguments": {
                        "session_id": "fam-123",
                        "revision_sha256": "a" * 64,
                        "confirm_render": False,
                    },
                },
            },
            client,
        )
        assert render_refused["result"]["isError"] is True
        assert not any(path.endswith("/render") for _, path, _, _ in seen)

        # Confirmed eject and render succeed and send Origin header.
        eject_ok = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_eject_drive",
                    "arguments": {"drive_index": 0, "confirm_eject": True},
                },
            },
            client,
        )
        assert eject_ok["result"]["isError"] is False
        assert any(
            m == "POST" and p == "/rip/drives/0/eject" and o == base_url
            for m, p, _, o in seen
        )

        render_ok = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_start_family_render",
                    "arguments": {
                        "session_id": "fam-123",
                        "revision_sha256": "a" * 64,
                        "confirm_render": True,
                    },
                },
            },
            client,
        )
        assert render_ok["result"]["isError"] is False

        # Word search filtering and cap on session detail.
        sess_resp = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_get_family_session",
                    "arguments": {
                        "session_id": "fam-123",
                        "word_query": "needle",
                        "max_words": 10,
                    },
                },
            },
            client,
        )
        sess_data = json.loads(sess_resp["result"]["content"][0]["text"])
        assert sess_data["total_word_count"] == 120
        assert sess_data["words"] == [{"text": "needleword", "start": 50, "end": 50.5}]

        # Scan mode forwarding.
        mode_resp = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_set_family_scan_mode",
                    "arguments": {
                        "job_id": "job-1",
                        "media_id": "media-1",
                        "scan_mode": "split_dialogue_vision",
                        "scope": "disc",
                    },
                },
            },
            client,
        )
        assert mode_resp["result"]["isError"] is False
        assert any(
            m == "PUT"
            and p == "/family/queue/job-1/media-1/scan-mode"
            and b == {"scan_mode": "split_dialogue_vision", "scope": "disc"}
            for m, p, b, _ in seen
        )

        # Resources list and read (including onboarding guide).
        res_list = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 12, "method": "resources/list"}, client
        )["result"]["resources"]
        assert len(res_list) == 4
        res_read = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "resources/read",
                "params": {"uri": "ripweaver://drives"},
            },
            client,
        )
        drives_payload = json.loads(res_read["result"]["contents"][0]["text"])
        assert drives_payload["drives"][0]["drive_index"] == 0

        guide_read = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "resources/read",
                "params": {"uri": "ripweaver://onboarding-guide"},
            },
            client,
        )
        guide_text = guide_read["result"]["contents"][0]["text"]
        assert "RipWeaver AI Setup" in guide_text
        assert "ripweaver_onboarding_check" in guide_text

        # Prompts list and get.
        prompts = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 15, "method": "prompts/list"}, client
        )["result"]["prompts"]
        assert prompts[0]["name"] == "ripweaver_first_time_setup"
        prompt_get = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 16,
                "method": "prompts/get",
                "params": {"name": "ripweaver_first_time_setup"},
            },
            client,
        )
        assert (
            "ripweaver_onboarding_check"
            in prompt_get["result"]["messages"][0]["content"]["text"]
        )

        # Onboarding check tool reports structured missing items without secrets.
        onboard = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 17,
                "method": "tools/call",
                "params": {"name": "ripweaver_onboarding_check", "arguments": {}},
            },
            client,
        )
        onboard_text = onboard["result"]["content"][0]["text"]
        assert "1234" not in onboard_text
        onboard_data = json.loads(onboard_text)
        assert onboard_data["server_online"] is True
        assert onboard_data["tools"]["makemkv"] is True
        assert onboard_data["tools"]["handbrake"] is False
        assert onboard_data["credentials"]["tmdb"] is True
        assert onboard_data["credentials"]["opensubtitles-api"] is False
        assert onboard_data["family_setup"]["vision_model"] == "qwen3-vl:8b-instruct"
        assert any("handbrake" in item for item in onboard_data["missing_required"])
        assert any(
            "transcode_output_root" in item for item in onboard_data["missing_required"]
        )
    finally:
        server.shutdown()
        server.server_close()


def test_stdio_subprocess_roundtrip():
    server, base_url, _ = _start_fake_ripweaver()
    try:
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ripweaver_status", "arguments": {}},
            },
        ]
        stdin_text = "\n".join(json.dumps(m) for m in messages) + "\n"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "mkv_episode_matcher.mcp_server",
                "--base-url",
                base_url,
            ],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        assert len(lines) == 2
        r1 = json.loads(lines[0])
        r2 = json.loads(lines[1])
        assert r1["result"]["protocolVersion"] == "2024-11-05"
        status_payload = json.loads(r2["result"]["content"][0]["text"])
        assert status_payload["server_online"] is True
        assert status_payload["version"] == "1.4.0"
    finally:
        server.shutdown()
        server.server_close()


def test_start_family_render_coerces_year_and_maps_profile_id():
    server, base_url, seen = _start_fake_ripweaver()
    try:
        client = mcp_server._LoopbackClient(base_url)
        resp = mcp_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "ripweaver_start_family_render",
                    "arguments": {
                        "session_id": "fam-123",
                        "revision_sha256": "a" * 64,
                        "confirm_render": True,
                        "media_kind": "movie",
                        "library_title": "Transformers",
                        "library_year": 2007,
                        "profile_id": "balanced-custom",
                    },
                },
            },
            client,
        )
        assert resp is not None
        assert resp["result"]["isError"] is False
        sent = next(
            b
            for m, p, b, _ in seen
            if m == "POST" and p == "/family/sessions/fam-123/render"
        )
        assert sent["library_year"] == "2007"
        assert sent["handbrake_profile_id"] == "balanced-custom"
        assert "profile_id" not in sent
    finally:
        server.shutdown()
        server.server_close()
