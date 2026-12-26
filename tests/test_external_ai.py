from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from mkv_episode_matcher.backend.routers import system as system_router
from mkv_episode_matcher.core.external_ai import (
    ExternalAIError,
    align_remote_audio,
    probe_external_asr_server,
    transcribe_remote_audio,
    validate_external_model_id,
    validate_trusted_ai_url,
)
from mkv_episode_matcher.core.models import Config
from mkv_episode_matcher.core.providers.asr import (
    RemoteASRProvider,
    clear_asr_provider_cache,
)
from mkv_episode_matcher.media.family_local_analysis import (
    LocalMovieAnalysis,
    TimedWord,
)


def _start_fake_server(handler_cls):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_validate_trusted_ai_url_and_model_id():
    assert validate_trusted_ai_url(None) is None
    assert validate_trusted_ai_url("   ") is None
    assert (
        validate_trusted_ai_url("http://127.0.0.1:11438/") == "http://127.0.0.1:11438"
    )
    assert (
        validate_trusted_ai_url("http://192.168.90.246:11438")
        == "http://192.168.90.246:11438"
    )
    assert validate_trusted_ai_url("http://gpu-box.local:11438") == (
        "http://gpu-box.local:11438"
    )
    with pytest.raises(ValueError, match="private LAN"):
        validate_trusted_ai_url("https://api.example.com:11438")
    with pytest.raises(ValueError, match="credentials"):
        validate_trusted_ai_url("http://user:pass@127.0.0.1:11438")
    with pytest.raises(ValueError, match="http://"):
        validate_trusted_ai_url("ftp://127.0.0.1:11438")

    assert (
        validate_external_model_id("/models/Ternary-Bonsai-2.5-27B.gguf")
        == "/models/Ternary-Bonsai-2.5-27B.gguf"
    )
    assert validate_external_model_id("", allow_none=True) is None
    with pytest.raises(ValueError, match="unsupported"):
        validate_external_model_id("bad model;rm")

    cfg = Config(
        external_ai_enabled=True,
        external_asr_url="http://127.0.0.1:11438/",
        external_asr_matching_model="whisper-small",
        external_asr_family_model="crisperwhisper-2-small",
    )
    assert cfg.external_asr_url == "http://127.0.0.1:11438"
    with pytest.raises(ValueError):
        Config(external_asr_url="https://public.example.org")


def test_probe_transcribe_and_align_against_fake_server(tmp_path):
    seen_headers: list[str | None] = []
    seen_bodies: list[bytes] = []

    class FakeASRHandler(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            return

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            seen_headers.append(self.headers.get("X-Project-Id"))
            if self.path == "/health":
                self._send_json(
                    200, {"ok": True, "sleeping": True, "loaded_models": []}
                )
            elif self.path == "/v1/models":
                self._send_json(
                    200,
                    {
                        "data": [
                            {"id": "whisper-small"},
                            {"id": "crisperwhisper-2-small"},
                            {"id": "nyra-align-en"},
                        ]
                    },
                )
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            seen_headers.append(self.headers.get("X-Project-Id"))
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            seen_bodies.append(body)
            if self.path == "/v1/audio/transcriptions":
                self._send_json(
                    200,
                    {
                        "text": "Hello [UM] world",
                        "duration": 2.0,
                        "words": [
                            {"word": "Hello", "start": 0.1, "end": 0.5},
                            {"word": "[UM]", "start": 0.6, "end": 0.9},
                            {"word": "world", "start": 1.0, "end": 1.5},
                        ],
                    },
                )
            elif self.path == "/v1/audio/align":
                self._send_json(
                    200,
                    {
                        "duration": 2.0,
                        "words": [
                            {
                                "word": "Hello",
                                "start": 0.12,
                                "end": 0.48,
                                "aligned": True,
                            },
                            {
                                "word": "world",
                                "start": 1.02,
                                "end": 1.48,
                                "aligned": True,
                            },
                        ],
                    },
                )
            else:
                self._send_json(404, {"error": "not found"})

    server, url = _start_fake_server(FakeASRHandler)
    try:
        probe = probe_external_asr_server(url, project_id="ripweaver")
        assert probe["reachable"] is True
        assert probe["sleeping"] is True
        assert probe["models"] == [
            "whisper-small",
            "crisperwhisper-2-small",
            "nyra-align-en",
        ]

        # Real filename must never appear in the multipart upload.
        secret_wav = tmp_path / "private_movie_canary_999.wav"
        secret_wav.write_bytes(b"RIFFfakeWAVEdata")

        plain = transcribe_remote_audio(
            url, secret_wav, model="whisper-small", verbose_words=False
        )
        assert plain["text"] == "Hello [UM] world"
        assert b"private_movie_canary_999" not in seen_bodies[-1]
        assert b'filename="audio.wav"' in seen_bodies[-1]

        verbose = transcribe_remote_audio(
            url, secret_wav, model="crisperwhisper-2-small", verbose_words=True
        )
        assert len(verbose["words"]) == 3
        assert verbose["words"][1]["text"] == "[UM]"

        aligned = align_remote_audio(
            url,
            secret_wav,
            [
                {"text": "Hello", "start": 0.1, "end": 0.5, "aligned": False},
                {"text": "world", "start": 1.0, "end": 1.5, "aligned": False},
            ],
        )
        assert aligned[0]["aligned"] is True
        assert aligned[0]["start"] == pytest.approx(0.12)
        assert aligned[1]["aligned"] is True
        assert all(hdr == "ripweaver" for hdr in seen_headers)
    finally:
        server.shutdown()
        server.server_close()


def test_remote_asr_provider_falls_back_to_local_on_failure(tmp_path):
    class FailingHandler(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            return

        def do_GET(self):  # noqa: N802
            self.send_response(503)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            self.send_response(503)
            self.end_headers()

    server, url = _start_fake_server(FailingHandler)
    wav = tmp_path / "clip.wav"
    wav.write_bytes(b"RIFFfakeWAVEdata")
    calls: list[str] = []

    class FakeLocal:
        def load(self):
            calls.append("load")

        def transcribe(self, _path: Path) -> str:
            calls.append("transcribe")
            return "local fallback text"

        def calculate_match_score(self, _a: str, _b: str) -> float:
            return 0.9

    try:
        provider = RemoteASRProvider(
            remote_url=url,
            remote_model="whisper-small",
            local_model_config={"type": "whisper", "name": "small"},
            fallback_local=True,
        )
        provider._fallback = FakeLocal()  # type: ignore[assignment]
        provider.load()
        assert provider.transcribe(wav) == "local fallback text"
        assert calls == ["load", "transcribe"]

        strict = RemoteASRProvider(
            remote_url=url,
            remote_model="whisper-small",
            local_model_config={"type": "whisper", "name": "small"},
            fallback_local=False,
        )
        with pytest.raises(RuntimeError, match="unavailable"):
            strict.load()
        with pytest.raises(ExternalAIError):
            strict.transcribe(wav)
    finally:
        server.shutdown()
        server.server_close()
        clear_asr_provider_cache()


def test_local_movie_analysis_remote_and_fallback(tmp_path, monkeypatch):
    from mkv_episode_matcher.media import family_local_analysis as fla

    wav_stub = tmp_path / "source.mkv"
    wav_stub.write_bytes(b"mkv")

    def fake_extract(_ffmpeg, _source, _start, _dur, args):
        Path(args[-1]).write_bytes(b"RIFFfakeWAVE")

    monkeypatch.setattr(fla, "_extract", fake_extract)
    monkeypatch.setattr(
        fla,
        "transcribe_remote_audio",
        lambda *_a, **_kw: {
            "text": "alpha beta",
            "duration": 2.0,
            "words": [
                {"text": "alpha", "start": 0.1, "end": 0.4},
                {"text": "beta", "start": 0.5, "end": 0.9},
            ],
        },
    )
    monkeypatch.setattr(
        fla,
        "align_remote_audio",
        lambda *_a, **_kw: [
            {"text": "alpha", "start": 0.12, "end": 0.38, "aligned": True},
            {"text": "beta", "start": 0.52, "end": 0.88, "aligned": True},
        ],
    )

    analysis = LocalMovieAnalysis(
        ffmpeg=Path("ffmpeg"),
        timing_python=None,
        remote_asr_url="http://127.0.0.1:11438",
        stop=threading.Event(),
    )
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    words = analysis.transcribe(wav_stub, attempt, duration=2000, audio_index=1)
    assert [w.text for w in words] == ["alpha", "beta"]

    aligned = analysis.align_spans(
        wav_stub,
        attempt,
        duration=2000,
        audio_index=1,
        words=words,
        spans=[(100, 900)],
        padding_ms=500,
    )
    assert all(w.aligned for w in aligned)

    # Fallback path raises clear error when no local runtime is configured.
    def fail_align(*_a, **_kw):
        raise ExternalAIError("down")

    monkeypatch.setattr(fla, "align_remote_audio", fail_align)
    with pytest.raises(Exception, match="local fallback is unavailable"):
        analysis.align_spans(
            wav_stub,
            attempt,
            duration=2000,
            audio_index=1,
            words=[TimedWord("alpha", 100, 400, False)],
            spans=[(100, 400)],
            padding_ms=200,
        )


def test_external_ai_check_route_rejects_public_url():
    result = system_router.check_external_ai_servers(
        system_router.ExternalAICheckRequest(
            external_asr_url="https://public.example.org"
        )
    )
    assert result["asr"] is not None
    assert result["asr"]["reachable"] is False
    assert "private LAN" in result["asr"]["error"]
    assert result["ollama"] is None
    assert result["llm"] is None
