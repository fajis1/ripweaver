import abc
import re
from pathlib import Path
from typing import Any

from loguru import logger
from rapidfuzz import fuzz

from mkv_episode_matcher.asr_models import (
    ASRModel as _NativeASRModel,
)
from mkv_episode_matcher.asr_models import (
    create_asr_model as _create_native_model,
)
from mkv_episode_matcher.core.external_ai import (
    ExternalAIError,
    probe_external_asr_server,
    transcribe_remote_audio,
)


def _clean_transcription_text(text: str) -> str:
    if not text:
        return ""
    cleaned = text.lower().strip()
    cleaned = re.sub(r"\[.*?\]|\<.*?\>", "", cleaned)
    cleaned = re.sub(r"([A-Za-z])-\1+", r"\1", cleaned)
    return " ".join(cleaned.split())


def _match_score(transcription: str, reference: str) -> float:
    return (
        fuzz.token_sort_ratio(transcription, reference) * 0.7
        + fuzz.partial_ratio(transcription, reference) * 0.3
    ) / 100.0


class ASRProvider(abc.ABC):
    """Abstract base class for ASR providers."""

    @abc.abstractmethod
    def transcribe(self, audio_path: Path) -> str:
        """Transcribe the given audio file to text."""
        pass

    @abc.abstractmethod
    def load(self):
        """Prepare/Load the model."""
        pass

    @abc.abstractmethod
    def calculate_match_score(self, transcription: str, reference: str) -> float:
        """Calculate similarity score."""
        pass


class NativeASRProvider(ASRProvider):
    """Wrapper around the existing native ASR models (Whisper, Parakeet)."""

    def __init__(self, model_config: dict[str, Any]):
        self._model: _NativeASRModel = _create_native_model(model_config)
        self._loaded = False

    def _ensure_loaded(self):
        if not self._loaded:
            logger.info(f"Loading ASR model: {self._model.model_name}")
            self._model.load()
            self._loaded = True

    def load(self):
        self._ensure_loaded()

    def transcribe(self, audio_path: Path) -> str:
        self._ensure_loaded()
        result = self._model.transcribe(audio_path)
        return result.get("text", "")  # type: ignore

    def calculate_match_score(self, transcription: str, reference: str) -> float:
        return self._model.calculate_match_score(transcription, reference)


class RemoteASRProvider(ASRProvider):
    """OpenAI-compatible remote GPU ASR provider with automatic local fallback."""

    def __init__(
        self,
        *,
        remote_url: str,
        remote_model: str,
        local_model_config: dict[str, Any],
        fallback_local: bool = True,
        project_id: str = "ripweaver",
        timeout: float = 300.0,
    ):
        self.remote_url = remote_url
        self.remote_model = remote_model
        self._local_model_config = dict(local_model_config)
        self.fallback_local = fallback_local
        self.project_id = project_id
        self.timeout = timeout
        self._remote_ready = False
        self._fallback: NativeASRProvider | None = None

    def _get_fallback(self) -> NativeASRProvider:
        if self._fallback is None:
            self._fallback = NativeASRProvider(self._local_model_config)
        return self._fallback

    def load(self):
        status = probe_external_asr_server(
            self.remote_url, project_id=self.project_id, timeout=3.0
        )
        if status["reachable"]:
            self._remote_ready = True
            logger.info(
                "External ASR server reachable for model '{}'", self.remote_model
            )
            return
        self._remote_ready = False
        if self.fallback_local:
            logger.warning(
                "External ASR server unavailable ({}); falling back to local model",
                status.get("error") or "unreachable",
            )
            self._get_fallback().load()
            return
        raise RuntimeError(
            f"External ASR server unavailable ({status.get('error') or 'unreachable'})"
        )

    def transcribe(self, audio_path: Path) -> str:
        try:
            result = transcribe_remote_audio(
                self.remote_url,
                audio_path,
                model=self.remote_model,
                language="en",
                verbose_words=False,
                project_id=self.project_id,
                timeout=self.timeout,
            )
            self._remote_ready = True
            return _clean_transcription_text(result.get("text", ""))
        except (ExternalAIError, OSError) as exc:
            self._remote_ready = False
            if self.fallback_local:
                logger.warning(
                    "External ASR transcription failed ({}); falling back to local model",
                    type(exc).__name__,
                )
                return self._get_fallback().transcribe(audio_path)
            raise

    def calculate_match_score(self, transcription: str, reference: str) -> float:
        return _match_score(transcription, reference)


factory_memo: dict[tuple[Any, ...], ASRProvider] = {}


def clear_asr_provider_cache() -> None:
    """Clear memoized ASR providers so updated settings take effect immediately."""
    factory_memo.clear()


def get_asr_provider(
    model_type: str = "whisper",
    model_name: str | None = None,
    device: str | None = None,
    *,
    remote_url: str | None = None,
    remote_model: str | None = None,
    fallback_local: bool = True,
) -> ASRProvider:
    """Factory to get or create an ASR provider."""
    if not model_name:
        if model_type in ("whisper", "faster-whisper", "openai-whisper"):
            model_name = "small"
        elif model_type == "parakeet":
            model_type = "whisper"
            model_name = "small"

    clean_remote_url = (remote_url or "").strip() or None
    clean_remote_model = (remote_model or "whisper-small").strip() or "whisper-small"
    key = (
        model_type,
        model_name,
        device,
        clean_remote_url,
        clean_remote_model if clean_remote_url else None,
        bool(fallback_local) if clean_remote_url else None,
    )
    if key in factory_memo:
        return factory_memo[key]

    config: dict[str, Any] = {"type": model_type, "name": model_name}
    if device:
        config["device"] = device

    provider: ASRProvider
    if clean_remote_url:
        provider = RemoteASRProvider(
            remote_url=clean_remote_url,
            remote_model=clean_remote_model,
            local_model_config=config,
            fallback_local=fallback_local,
        )
    else:
        provider = NativeASRProvider(config)
    factory_memo[key] = provider
    return provider
