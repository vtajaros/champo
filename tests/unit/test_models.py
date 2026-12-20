"""Unit tests for core domain models, errors, and configuration."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from champo.config import ChampoConfig
from champo.core.errors import (
    ChampoError,
    ErrorCode,
    InvalidStateTransitionError,
    ProviderError,
)
from champo.core.models import (
    AssistantState,
    ContextTransferPolicy,
    GenerationOptions,
    Message,
    ModelSpec,
    PermissionTier,
    Role,
    RoutingMode,
    Session,
    StreamEvent,
    TextDeltaEvent,
    ThinkingLevel,
    ToolCall,
    ToolCallEvent,
    ToolDefinition,
    ToolResult,
    TurnCompleteEvent,
    Usage,
)
from champo.voice.base import STTMode


def test_enums_match_contract_values() -> None:
    assert [s.value for s in AssistantState] == [
        "IDLE",
        "LISTENING",
        "PROCESSING",
        "SPEAKING",
        "EXECUTING",
        "ERROR",
    ]
    assert [r.value for r in Role] == ["system", "user", "assistant", "tool"]
    assert PermissionTier.READ_ONLY == 0
    assert PermissionTier.REVERSIBLE == 1
    assert PermissionTier.DESTRUCTIVE == 2
    assert PermissionTier.READ_ONLY < PermissionTier.REVERSIBLE < PermissionTier.DESTRUCTIVE
    assert [m.value for m in RoutingMode] == ["manual", "auto"]
    assert [p.value for p in ContextTransferPolicy] == ["ask", "isolated", "carry_over"]
    assert [t.value for t in ThinkingLevel] == ["minimal", "low", "medium", "high"]


def test_message_to_public_dict_omits_internal_and_provider_metadata() -> None:
    msg = Message(
        id="msg_01",
        session_id="sess_01",
        seq=3,
        role=Role.ASSISTANT,
        content="Good morning, sir.",
        tool_calls=[
            ToolCall(
                id="call_01",
                name="get_current_time",
                arguments={"tz": "UTC"},
                provider_metadata={"gemini": {"thought_signature": "c2ln"}},
            )
        ],
        provider="gemini",
        model="gemini-3.5-flash-lite",
        created_at_ms=1797125092400,
        attachments=[{"kind": "text", "name": "note.txt"}],
        provider_metadata={"gemini": {"thought_signature": "cm9vdA=="}},
    )

    public = msg.to_public_dict()
    assert public == {
        "id": "msg_01",
        "seq": 3,
        "role": "assistant",
        "content": "Good morning, sir.",
        "provider": "gemini",
        "model": "gemini-3.5-flash-lite",
        "created_at_ms": 1797125092400,
    }
    assert "provider_metadata" not in public
    assert "session_id" not in public


def test_message_without_foreign_metadata_projects_cleanly_without_mutation() -> None:
    original = Message(
        id="msg_02",
        session_id="sess_01",
        seq=4,
        role=Role.ASSISTANT,
        content="Checking time.",
        tool_calls=[
            ToolCall(
                id="call_01",
                name="get_current_time",
                arguments={"format": "iso"},
                provider_metadata={
                    "gemini": {"thought_signature": "sig_call_1"},
                    "groq": {"trace_id": "g_1"},
                },
            )
        ],
        provider="gemini",
        model="gemini-3.5-flash-lite",
        created_at_ms=1797125093000,
        provider_metadata={
            "gemini": {"thought_signature": "sig_msg_1"},
            "groq": {"request_id": "req_9"},
        },
    )

    gemini_view = original.without_foreign_metadata("gemini")
    groq_view = original.without_foreign_metadata("groq")
    unknown_view = original.without_foreign_metadata("ollama")

    assert gemini_view.provider_metadata == {"gemini": {"thought_signature": "sig_msg_1"}}
    assert gemini_view.tool_calls[0].provider_metadata == {
        "gemini": {"thought_signature": "sig_call_1"}
    }

    assert groq_view.provider_metadata == {"groq": {"request_id": "req_9"}}
    assert groq_view.tool_calls[0].provider_metadata == {"groq": {"trace_id": "g_1"}}

    assert unknown_view.provider_metadata == {}
    assert unknown_view.tool_calls[0].provider_metadata == {}

    # Mutating projected views must not affect the stored original row.
    gemini_view.provider_metadata["gemini"]["thought_signature"] = "mutated"
    gemini_view.tool_calls[0].provider_metadata["gemini"]["thought_signature"] = "mutated"
    gemini_view.tool_calls[0].arguments["format"] = "unix"

    assert original.provider_metadata == {
        "gemini": {"thought_signature": "sig_msg_1"},
        "groq": {"request_id": "req_9"},
    }
    assert original.tool_calls[0].provider_metadata == {
        "gemini": {"thought_signature": "sig_call_1"},
        "groq": {"trace_id": "g_1"},
    }
    assert original.tool_calls[0].arguments == {"format": "iso"}


def test_stream_event_discriminated_union_and_finish_reasons() -> None:
    adapter: TypeAdapter[StreamEvent] = TypeAdapter(StreamEvent)

    text_ev = adapter.validate_python({"kind": "text_delta", "delta": "Hello"})
    assert isinstance(text_ev, TextDeltaEvent)
    assert text_ev.delta == "Hello"

    tool_ev = adapter.validate_python(
        {
            "kind": "tool_call",
            "tool_call": {"id": "c1", "name": "get_current_time", "arguments": {}},
        }
    )
    assert isinstance(tool_ev, ToolCallEvent)
    assert tool_ev.tool_call.name == "get_current_time"

    for reason in ("stop", "tool_calls", "length", "cancelled"):
        done_ev = adapter.validate_python(
            {
                "kind": "turn_complete",
                "finish_reason": reason,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        )
        assert isinstance(done_ev, TurnCompleteEvent)
        assert done_ev.finish_reason == reason
        assert done_ev.usage == Usage(prompt_tokens=10, completion_tokens=5)

    with pytest.raises(ValidationError):
        adapter.validate_python({"kind": "turn_complete", "finish_reason": "bogus"})

    with pytest.raises(ValidationError):
        adapter.validate_python({"kind": "unknown_event"})


def test_core_value_models_avoid_shared_mutable_defaults() -> None:
    c1 = ToolCall(id="1", name="a")
    c2 = ToolCall(id="2", name="b")
    c1.arguments["k"] = "v"
    c1.provider_metadata["gemini"] = {"sig": "x"}
    assert c2.arguments == {}
    assert c2.provider_metadata == {}

    r1 = ToolResult(call_id="1", name="a", ok=True, content="ok")
    r2 = ToolResult(call_id="2", name="b", ok=False, content="err")
    r1.metadata["ms"] = 12
    assert r2.metadata == {}

    spec = ModelSpec(
        id="gemini-3.5-flash-lite",
        supported_thinking_levels=(
            ThinkingLevel.MINIMAL,
            ThinkingLevel.LOW,
            ThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH,
        ),
        omit_sampling_params=True,
    )
    assert spec.omit_sampling_params is True
    assert ThinkingLevel.MINIMAL in spec.supported_thinking_levels

    opts = GenerationOptions(temperature=0.2, thinking_level=ThinkingLevel.LOW)
    assert opts.temperature == 0.2
    assert opts.thinking_level is ThinkingLevel.LOW

    tool_def = ToolDefinition(
        name="get_current_time",
        description="Return local time",
        parameters_schema={"type": "object", "properties": {}},
    )
    assert tool_def.name == "get_current_time"

    session = Session(
        id="sess_01",
        provider_scope="groq",
        created_at_ms=100,
        updated_at_ms=200,
    )
    assert session.provider_scope == "groq"


def test_error_taxonomy_hierarchy_and_fields() -> None:
    expected_codes = {
        "AUTH",
        "RATE_LIMIT",
        "CONTEXT_LENGTH",
        "BAD_REQUEST",
        "TOOL_SCHEMA",
        "NETWORK",
        "TIMEOUT",
        "INVALID_REQUEST",
        "NOT_FOUND",
        "BUSY",
        "UNKNOWN",
    }
    assert {c.value for c in ErrorCode} == expected_codes

    base_err = ChampoError(ErrorCode.BUSY, "Turn already active", recoverable=True)
    assert str(base_err) == "Turn already active"
    assert base_err.code is ErrorCode.BUSY
    assert base_err.message == "Turn already active"
    assert base_err.recoverable is True

    prov_err = ProviderError(
        code=ErrorCode.RATE_LIMIT,
        message="429 Too Many Requests",
        provider="groq",
        retryable=True,
        status_code=429,
    )
    assert isinstance(prov_err, ChampoError)
    assert prov_err.provider == "groq"
    assert prov_err.retryable is True
    assert prov_err.status_code == 429
    assert prov_err.code is ErrorCode.RATE_LIMIT

    fsm_err = InvalidStateTransitionError(AssistantState.IDLE, AssistantState.EXECUTING)
    assert isinstance(fsm_err, ChampoError)
    assert fsm_err.code is ErrorCode.INVALID_REQUEST
    assert fsm_err.from_state is AssistantState.IDLE
    assert fsm_err.to_state is AssistantState.EXECUTING
    assert "IDLE" in str(fsm_err) and "EXECUTING" in str(fsm_err)


def test_config_defaults_and_socket_path_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("CHAMPO_"):
            monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/tmp/champo-xdg-test")
    cfg = ChampoConfig()
    assert cfg.default_provider == "groq"
    assert cfg.default_groq_model == "openai/gpt-oss-120b"
    assert cfg.default_gemini_model == "gemini-3.5-flash-lite"
    assert cfg.routing_mode is RoutingMode.AUTO
    assert cfg.fallback_enabled is True
    assert cfg.context_transfer_policy is ContextTransferPolicy.CARRY_OVER
    assert cfg.thinking_level is None
    assert cfg.enable_dev_tools is False
    assert cfg.confirm_timeout_sec == 60.0
    assert cfg.max_tool_rounds == 6
    assert cfg.socket_path == Path("/tmp/champo-xdg-test/champo.sock")

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    cfg_fallback = ChampoConfig()
    assert cfg_fallback.socket_path == Path(f"/run/user/{os.getuid()}/champo.sock")


def test_config_load_toml_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in list(os.environ):
        if key.startswith("CHAMPO_"):
            monkeypatch.delenv(key, raising=False)

    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        "\n".join(
            [
                'default_provider = "gemini"',
                'routing_mode = "auto"',
                "fallback_enabled = false",
                'context_transfer_policy = "isolated"',
                'thinking_level = "low"',
                "enable_dev_tools = true",
                "confirm_timeout_sec = 45.0",
                "max_tool_rounds = 4",
                f'socket_path = "{tmp_path / "custom.sock"}"',
            ]
        ),
        encoding="utf-8",
    )

    loaded = ChampoConfig.load(toml_file)
    assert loaded.default_provider == "gemini"
    assert loaded.routing_mode is RoutingMode.AUTO
    assert loaded.fallback_enabled is False
    assert loaded.context_transfer_policy is ContextTransferPolicy.ISOLATED
    assert loaded.thinking_level is ThinkingLevel.LOW
    assert loaded.enable_dev_tools is True
    assert loaded.confirm_timeout_sec == 45.0
    assert loaded.max_tool_rounds == 4
    assert loaded.socket_path == tmp_path / "custom.sock"

    # Environment variables must override TOML values.
    monkeypatch.setenv("CHAMPO_DEFAULT_PROVIDER", "groq")
    monkeypatch.setenv("CHAMPO_MAX_TOOL_ROUNDS", "8")
    overridden = ChampoConfig.load(toml_file)
    assert overridden.default_provider == "groq"
    assert overridden.max_tool_rounds == 8
    assert overridden.routing_mode is RoutingMode.AUTO

    # Missing config file falls back cleanly to defaults + env.
    missing = ChampoConfig.load(tmp_path / "does-not-exist.toml")
    assert missing.default_provider == "groq"
    assert missing.max_tool_rounds == 8
    assert missing.routing_mode is RoutingMode.AUTO


def test_config_voice_defaults_toml_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in list(os.environ):
        if key.startswith("CHAMPO_"):
            monkeypatch.delenv(key, raising=False)

    cfg = ChampoConfig()
    assert cfg.tts_enabled is True
    assert cfg.stt_mode is STTMode.AUTO
    assert cfg.ducking_enabled is False
    assert cfg.piper_model_path is None
    assert cfg.whisper_model_path is None
    assert cfg.whisper_binary == "whisper-cli"

    toml_file = tmp_path / "voice.toml"
    toml_file.write_text(
        "\n".join(
            [
                "tts_enabled = false",
                'stt_mode = "local"',
                "ducking_enabled = false",
                f'piper_model_path = "{tmp_path / "voice.onnx"}"',
                f'whisper_model_path = "{tmp_path / "ggml-base.bin"}"',
                'whisper_binary = "whisper-cpp"',
            ]
        ),
        encoding="utf-8",
    )
    loaded = ChampoConfig.load(toml_file)
    assert loaded.tts_enabled is False
    assert loaded.stt_mode is STTMode.LOCAL
    assert loaded.ducking_enabled is False
    assert loaded.piper_model_path == tmp_path / "voice.onnx"
    assert loaded.whisper_model_path == tmp_path / "ggml-base.bin"
    assert loaded.whisper_binary == "whisper-cpp"

    monkeypatch.setenv("CHAMPO_STT_MODE", "groq")
    monkeypatch.setenv("CHAMPO_TTS_ENABLED", "true")
    overridden = ChampoConfig.load(toml_file)
    assert overridden.stt_mode is STTMode.GROQ
    assert overridden.tts_enabled is True
