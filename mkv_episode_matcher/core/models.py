from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from mkv_episode_matcher.core.datetime_compat import UTC


class EpisodeInfo(BaseModel):
    """Data model for episode information."""

    series_name: str
    season: int
    episode: int
    title: str | None = None

    @property
    def s_e_format(self) -> str:
        return f"S{self.season:02d}E{self.episode:02d}"


class SubtitleFile(BaseModel):
    """Data model for a subtitle file."""

    path: Path
    language: str = "en"
    episode_info: EpisodeInfo | None = None
    content: str | None = None  # Loaded content (optional)
    release_name: str | None = None
    release_match: Literal["exact", "compatible", "generic", "unresolved"] = (
        "unresolved"
    )
    release_profile: str | None = None


class AudioChunk(BaseModel):
    """Data model for an extracted audio chunk."""

    path: Path
    start_time: float
    duration: float


class MatchResult(BaseModel):
    """Data model for a matching result."""

    episode_info: EpisodeInfo
    confidence: float
    matched_file: Path
    matched_time: float
    chunk_index: int = 0
    model_name: str
    original_file: Path | None = None  # Store original filename for display
    subtitle_release_name: str | None = None
    subtitle_release_match: Literal["exact", "compatible", "generic", "unresolved"] = (
        "unresolved"
    )
    decision_trace: dict[str, object] = Field(default_factory=dict)


class FailedMatch(BaseModel):
    """Data model for a failed match."""

    original_file: Path
    reason: str
    confidence: float = 0.0
    series_name: str | None = None
    season: int | None = None
    decision_trace: dict[str, object] = Field(default_factory=dict)


class MatchCandidate(BaseModel):
    """A candidate match from a single chunk."""

    episode_info: EpisodeInfo
    confidence: float
    reference_file: Path
    subtitle_release_name: str | None = None
    subtitle_release_match: Literal["exact", "compatible", "generic", "unresolved"] = (
        "unresolved"
    )


class Config(BaseModel):
    """Global configuration model."""

    tmdb_api_key: str | None = None
    show_dir: Path | None = None
    cache_dir: Path = Field(
        default_factory=lambda: Path.home() / ".mkv-episode-matcher" / "cache"
    )
    min_confidence: float = 0.7

    # Local pipeline locations and unattended-operation policy. These values
    # are non-secret and may be persisted in the local JSON configuration.
    rip_output_root: Path | None = None
    disc_image_root: Path | None = None
    transcode_output_root: Path | None = None
    deletion_staging_root: Path | None = None
    retained_source_ttl_days: int = 30
    short_title_review_seconds: int = 150
    auto_delete_short_rip_seconds: int = 60
    retained_source_cleanup_postponed_until: str | None = None
    jellyfin_tv_root: Path | None = None
    jellyfin_movie_root: Path | None = None
    media_triage_folder: Path | None = None
    makemkv_path: Path | None = None
    disc_image_creator_path: Path | None = None
    handbrake_path: Path | None = None
    ffmpeg_path: Path | None = None
    ffprobe_path: Path | None = None
    tesseract_path: Path | None = None
    mkvmerge_path: Path | None = None
    default_handbrake_profile: str = "balanced"
    default_handbrake_profile_480p: str | None = None
    default_handbrake_profile_720p: str | None = None
    default_handbrake_profile_1080p: str | None = None
    default_handbrake_profile_2160p: str | None = None
    remember_last_handbrake_profile: bool = True
    gemini_model: str = "gemini-3.6-flash"
    gemini_fallback_models: list[str] = Field(
        default_factory=lambda: ["gemini-3.5-flash", "gemini-2.5-flash"]
    )
    automatic_processing_enabled: bool = False
    downstream_processing_enabled: bool = True
    automatic_eject_after_rip: bool = False
    automatic_family_scan: bool = False
    family_scan_mode: Literal[
        "guided_vision",
        "coarse_to_fine",
        "split_dialogue_vision",
        "balanced",
        "fast_vision",
        "thorough",
        "audio_only",
    ] = "balanced"
    family_advisory_search_enabled: bool = False
    family_angelfin_enabled: bool = False
    family_dtdd_enabled: bool = False
    family_coarse_step_seconds: int = Field(default=12, ge=0, le=60)
    family_guided_window_pad_seconds: int = Field(default=150, ge=30, le=600)
    family_vision_scout_enabled: bool = True
    family_scout_step_seconds: int = Field(default=2, ge=1, le=10)
    family_scout_nudenet_threshold: float = Field(default=0.45, ge=0.1, le=0.95)
    family_scout_siglip_threshold: float = Field(default=0.22, ge=0.05, le=0.95)
    doesthedogdie_api_key: str | None = None
    family_vision_model: str = "qwen3-vl:4b-instruct"
    family_analyzer_path: Path | None = None
    family_timing_python: Path | None = None
    family_crisper_snapshot: Path | None = None
    automatic_gemini_ambiguity_fallback: bool = False
    automatic_ai_extra_titles: bool = Field(
        default=False,
        description=(
            "Allow Gemini to propose descriptive titles for unidentified extras; "
            "otherwise require manual feature naming"
        ),
    )
    automatic_organization_enabled: bool = False
    thediscdb_lookup_enabled: bool = False
    ripweaver_catalogue_enabled: bool = True
    ripweaver_catalogue_contributions_enabled: bool = False
    ripweaver_family_plan_sharing_enabled: bool = False
    ripweaver_catalogue_url: str = "https://api.ripweaver.com"

    # OpenSubtitles settings
    open_subtitles_api_key: str | None = None
    open_subtitles_username: str | None = None
    open_subtitles_password: str | None = None
    open_subtitles_user_agent: str = "Oz 1.0.0"

    # Provider settings
    asr_provider: Literal["whisper", "parakeet"] = (
        "whisper"  # parakeet kept for migration
    )
    asr_model_name: str = "small"
    sub_provider: Literal["opensubtitles", "local"] = "opensubtitles"

    # Optional trusted external GPU / AI server settings (non-secret URLs/IDs only)
    external_ai_enabled: bool = False
    external_ai_fallback_local: bool = True
    external_asr_url: str | None = None
    external_asr_matching_model: str = "whisper-small"
    external_asr_family_model: str = "crisperwhisper-2-small"
    external_asr_align_enabled: bool = True
    external_ollama_url: str | None = None
    external_ollama_vision_model: str = "qwen3-vl:8b-instruct"
    external_llm_url: str | None = None
    external_llm_model: str | None = None
    external_audio_sep_url: str | None = None
    external_audio_sep_model: str = "bs-roformer-v1"
    external_vision_scout_url: str | None = None
    external_speech_replace_url: str | None = None
    external_speech_replace_model: str = "f5-tts-v1"
    family_audio_mute_mode: Literal["full", "stem"] = "stem"
    family_surround_mute_mode: Literal["front_lcr", "full_mix", "center_only"] = "front_lcr"
    family_audio_fade_ms: int = Field(default=20, ge=10, le=50)
    family_skip_transition: Literal["cut", "dip_to_black", "dissolve"] = "cut"
    family_skip_transition_ms: int = Field(default=500, ge=100, le=2000)
    family_audio_sep_python: Path | None = None
    family_audio_sep_backend: Literal[
        "auto",
        "remote",
        "local_onnx_cpu",
        "local_directml",
        "local_cuda",
        "local_demucs",
    ] = "auto"
    family_audio_sep_model: str = "UVR-MDX-NET-Voc_FT.onnx"
    family_preview_stem_mute: bool = True
    family_word_replace_enabled: bool = False
    family_word_replace_mode: Literal["inpaint", "clone"] = "inpaint"
    family_speech_replace_python: Path | None = None

    @field_validator(
        "external_asr_url",
        "external_ollama_url",
        "external_llm_url",
        "external_audio_sep_url",
        "external_vision_scout_url",
        "external_speech_replace_url",
    )
    @classmethod
    def validate_external_urls(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        from mkv_episode_matcher.core.external_ai import (
            ExternalAIError,
            validate_trusted_ai_url,
        )

        try:
            return validate_trusted_ai_url(str(value))
        except ExternalAIError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator(
        "external_asr_matching_model",
        "external_asr_family_model",
        "external_llm_model",
        "external_audio_sep_model",
        "external_speech_replace_model",
        "family_audio_sep_model",
        "family_vision_model",
        "external_ollama_vision_model",
    )
    @classmethod
    def validate_external_models(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        from mkv_episode_matcher.core.external_ai import (
            ExternalAIError,
            validate_external_model_id,
        )

        try:
            return validate_external_model_id(str(value))
        except ExternalAIError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="before")
    @classmethod
    def migrate_asr_provider(cls, data: dict) -> dict:
        """Migrate legacy parakeet config to whisper.

        Parakeet model identifiers (e.g. "nvidia/parakeet-tdt-0.6b-v2") are not valid
        whisper model names, so we always reset to the whisper default on provider change.
        """
        if isinstance(data, dict):
            if data.get("asr_provider") == "parakeet":
                data["asr_provider"] = "whisper"
                data["asr_model_name"] = "small"
        return data

    @field_validator("show_dir")
    @classmethod
    def validate_show_dir(cls, v):
        if v and not v.exists():
            raise ValueError(f"Show directory does not exist: {v}")
        return v

    @field_validator(
        "rip_output_root",
        "disc_image_root",
        "transcode_output_root",
        "deletion_staging_root",
        "jellyfin_tv_root",
        "jellyfin_movie_root",
        "makemkv_path",
        "disc_image_creator_path",
        "handbrake_path",
        "ffmpeg_path",
        "ffprobe_path",
        "tesseract_path",
        "mkvmerge_path",
    )
    @classmethod
    def normalize_optional_path(cls, value):
        if value in (None, ""):
            return None
        return Path(value)

    @field_validator(
        "default_handbrake_profile",
        "default_handbrake_profile_480p",
        "default_handbrake_profile_720p",
        "default_handbrake_profile_1080p",
        "default_handbrake_profile_2160p",
    )
    @classmethod
    def validate_profile_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if len(cleaned) > 80:
            raise ValueError("HandBrake profile name is invalid")
        return cleaned

    @field_validator("retained_source_ttl_days")
    @classmethod
    def validate_retained_source_ttl_days(cls, value: int) -> int:
        if isinstance(value, bool) or value < 1:
            raise ValueError("Retained-source TTL must be at least 1 day")
        return value

    @field_validator("short_title_review_seconds")
    @classmethod
    def validate_short_title_review_seconds(cls, value: int) -> int:
        if isinstance(value, bool) or not 0 <= value <= 3600:
            raise ValueError("Short-title review cutoff must be 0 to 3600 seconds")
        return value

    @field_validator("auto_delete_short_rip_seconds", mode="before")
    @classmethod
    def validate_auto_delete_short_rip_seconds(cls, value: int) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 600
        ):
            raise ValueError("Auto-delete short-rip cutoff must be 0 to 600 seconds")
        return value

    @field_validator("retained_source_cleanup_postponed_until")
    @classmethod
    def validate_cleanup_postponement(cls, value: str | None) -> str | None:
        if value in (None, ""):
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("Cleanup postponement must be an ISO timestamp") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()

    @field_validator("gemini_model")
    @classmethod
    def validate_gemini_model(cls, value: str) -> str:
        cleaned = value.strip()
        if (
            not cleaned
            or len(cleaned) > 100
            or not all(
                character.isalnum() or character in "._-" for character in cleaned
            )
        ):
            raise ValueError("Gemini model ID is invalid")
        return cleaned

    @field_validator("gemini_fallback_models")
    @classmethod
    def validate_gemini_fallback_models(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            model = cls.validate_gemini_model(value)
            if model not in cleaned:
                cleaned.append(model)
        if len(cleaned) > 2:
            raise ValueError("At most two Gemini fallback models may be configured")
        return cleaned
