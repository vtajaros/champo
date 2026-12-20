"""Configuration model and TOML/environment loader for CHAMPO."""

from __future__ import annotations

import os
import tomllib
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from champo.core.models import ContextTransferPolicy, RoutingMode, ThinkingLevel
from champo.tools.mcp_client import MCPServerConfig
from champo.voice.base import STTMode

_PENDING_TOML_DATA: ContextVar[dict[str, Any] | None] = ContextVar(
    "_PENDING_TOML_DATA",
    default=None,
)


def _default_socket_path() -> Path:
    """Resolve default Unix socket path under XDG_RUNTIME_DIR or /run/user/<uid>."""
    xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime_dir:
        return Path(xdg_runtime_dir) / "champo.sock"
    return Path(f"/run/user/{os.getuid()}/champo.sock")


def _default_db_path() -> Path:
    """Resolve default persistent SQLite memory database path."""
    return Path.home() / ".local" / "share" / "champo" / "champo.db"


def _default_knowledge_db_path() -> Path:
    """Resolve default persistent SQLite knowledge/RAG database path."""
    return Path.home() / ".local" / "share" / "champo" / "knowledge.db"


def _default_knowledge_dirs() -> list[Path]:
    """Resolve default local Markdown/Obsidian vault directories."""
    return [Path.home() / "Shared" / "Obsidian Vault"]


class _TomlDictSettingsSource(PydanticBaseSettingsSource):
    """Settings source backed by an already-parsed TOML mapping."""

    def __init__(self, settings_cls: type[BaseSettings], data: dict[str, Any]) -> None:
        super().__init__(settings_cls)
        self._data = data

    def get_field_value(
        self,
        field: FieldInfo,
        field_name: str,
    ) -> tuple[Any, str, bool]:
        return self._data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._data)


class ChampoConfig(BaseSettings):
    """Runtime settings for the CHAMPO daemon."""

    model_config = SettingsConfigDict(
        env_prefix="CHAMPO_",
        extra="ignore",
    )

    default_provider: str = "groq"
    default_groq_model: str = "openai/gpt-oss-120b"
    default_gemini_model: str = "gemini-3.5-flash-lite"
    default_openrouter_model: str = "openrouter/free"
    default_nvidia_model: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    default_cloudflare_model: str = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
    cloudflare_account_id: str | None = None
    ollama_base_url: str = "http://127.0.0.1:11434"
    default_ollama_model: str = "qwen3:4b"
    routing_mode: RoutingMode = RoutingMode.AUTO
    fallback_enabled: bool = True
    context_transfer_policy: ContextTransferPolicy = ContextTransferPolicy.CARRY_OVER
    context_max_tokens: int = 24_000
    context_recent_messages: int = 12
    context_tool_output_max_chars: int = 1_200
    thinking_level: ThinkingLevel | None = None
    enable_dev_tools: bool = False
    confirm_timeout_sec: float = 60.0
    max_tool_rounds: int = 6
    socket_path: Path = Field(default_factory=_default_socket_path)
    db_path: Path = Field(default_factory=_default_db_path)
    knowledge_db_path: Path = Field(default_factory=_default_knowledge_db_path)
    knowledge_dirs: list[Path] = Field(default_factory=_default_knowledge_dirs)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    tts_enabled: bool = True
    sfx_enabled: bool = True
    audio_input_target: str = "auto_internal"
    stt_mode: STTMode = STTMode.AUTO
    ducking_enabled: bool = False
    duck_factor: float = 0.45
    piper_model_path: Path | None = None
    kokoro_voice: str = "am_puck"
    kokoro_speed: float = 1.05
    edge_tts_voice: str = "en-US-AndrewMultilingualNeural"
    whisper_model_path: Path | None = None
    whisper_binary: str = "whisper-cli"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        toml_data = _PENDING_TOML_DATA.get()
        if toml_data is None:
            return (init_settings, env_settings, dotenv_settings, file_secret_settings)
        return (
            init_settings,
            env_settings,
            _TomlDictSettingsSource(settings_cls, toml_data),
            dotenv_settings,
            file_secret_settings,
        )

    @classmethod
    def load(cls, path: Path | None = None) -> ChampoConfig:
        """Load config from optional TOML file with CHAMPO_* env var precedence."""
        config_path = (
            path if path is not None else Path.home() / ".config" / "champo" / "config.toml"
        )
        toml_data: dict[str, Any] = {}
        if config_path.is_file():
            with config_path.open("rb") as fh:
                parsed = tomllib.load(fh)
            if isinstance(parsed, dict):
                toml_data = parsed

        token = _PENDING_TOML_DATA.set(toml_data)
        try:
            return cls()
        finally:
            _PENDING_TOML_DATA.reset(token)
