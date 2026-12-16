"""Unit tests for GroqProvider and GeminiProvider adapters."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import groq
import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

from champo.core.errors import ErrorCode, ProviderError
from champo.core.models import (
    GenerationOptions,
    Message,
    Role,
    TextDeltaEvent,
    ThinkingLevel,
    ToolCall,
    ToolCallEvent,
    ToolDefinition,
    ToolResult,
    TurnCompleteEvent,
    Usage,
)
from champo.providers.gemini_provider import GeminiProvider
from champo.providers.groq_provider import GroqProvider
from champo.security.secrets import SecretStore


def _make_secret_store(keys: dict[str, str]) -> SecretStore:
    def _get(service: str, username: str) -> str | None:
        return keys.get(username)

    return SecretStore(keyring_get=_get, env={})


def _make_message(
    role: Role,
    content: str = "",
    *,
    seq: int = 1,
    tool_calls: list[ToolCall] | None = None,
    tool_result: ToolResult | None = None,
    provider_metadata: dict[str, Any] | None = None,
) -> Message:
    return Message(
        id=f"msg_{seq}",
        session_id="sess_01",
        seq=seq,
        role=role,
        content=content,
        tool_calls=tool_calls or [],
        tool_result=tool_result,
        created_at_ms=1_797_125_000_000 + seq,
        provider_metadata=provider_metadata or {},
    )


class _DummyToolArgs(BaseModel):
    city: str = Field(description="City name")
    units: str | None = Field(default=None, description="Units")


def _sample_tool_def() -> ToolDefinition:
    return ToolDefinition(
        name="get_weather",
        description="Get weather",
        parameters_schema=_DummyToolArgs.model_json_schema(),
    )


# ---------------------------------------------------------------------------
# GroqProvider tests
# ---------------------------------------------------------------------------


def test_groq_catalog_uses_late_2026_models_only() -> None:
    provider = GroqProvider(secret_store=_make_secret_store({}))
    assert provider.provider_id == "groq"
    assert provider.label == "Groq"
    assert provider.default_model == "openai/gpt-oss-120b"
    assert provider.available_models() == [
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
    ]
    assert provider.get_model_spec("llama-3.3-70b-versatile") is None
    assert provider.get_model_spec("llama-3.1-8b-instant") is None
    spec = provider.get_model_spec("openai/gpt-oss-20b")
    assert spec is not None
    assert spec.omit_sampling_params is False


async def test_groq_maps_messages_omits_provider_metadata_and_handles_temperature() -> None:
    captured_kwargs: list[dict[str, Any]] = []
    closed = False

    async def _fake_stream() -> AsyncIterator[Any]:
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="Hello ", tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
            x_groq=None,
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="sir.", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=None,
            x_groq=SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=42, completion_tokens=7)
            ),
        )

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> AsyncIterator[Any]:
            captured_kwargs.append(kwargs)
            return _fake_stream()

    class _FakeGroqClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_FakeCompletions())

        async def close(self) -> None:
            nonlocal closed
            closed = True

    store = _make_secret_store({"groq_api_key": "gsk_test_key"})
    provider = GroqProvider(secret_store=store, client_factory=lambda _key: _FakeGroqClient())

    history = [
        _make_message(Role.USER, "Check weather", seq=1),
        _make_message(
            Role.ASSISTANT,
            "",
            seq=2,
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="get_weather",
                    arguments={"city": "Tokyo"},
                    provider_metadata={"gemini": {"thought_signature": "c2ln"}},
                )
            ],
            provider_metadata={"gemini": {"thought_signatures": ["cm9vdA=="]}},
        ),
        _make_message(
            Role.TOOL,
            "Sunny 22C",
            seq=3,
            tool_result=ToolResult(
                call_id="call_1", name="get_weather", ok=True, content="Sunny 22C"
            ),
        ),
    ]

    events = [
        ev
        async for ev in provider.stream_turn(
            messages=history,
            system_prompt="You are Champo.",
            model="openai/gpt-oss-20b",
            tools=[_sample_tool_def()],
            options=None,
        )
    ]

    assert [e.delta for e in events if isinstance(e, TextDeltaEvent)] == ["Hello ", "sir."]
    assert isinstance(events[-1], TurnCompleteEvent)
    assert events[-1].finish_reason == "stop"
    assert events[-1].usage == Usage(prompt_tokens=42, completion_tokens=7)

    req = captured_kwargs[0]
    assert req["model"] == "openai/gpt-oss-20b"
    assert req["stream"] is True
    assert "temperature" not in req
    assert req["messages"][0] == {"role": "system", "content": "You are Champo."}
    assert req["messages"][1] == {"role": "user", "content": "Check weather"}
    assert req["messages"][2]["role"] == "assistant"
    assert req["messages"][2]["tool_calls"][0]["id"] == "call_1"
    assert req["messages"][2]["tool_calls"][0]["function"]["name"] == "get_weather"
    assert "provider_metadata" not in str(req)
    assert req["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "name": "get_weather",
        "content": "Sunny 22C",
    }

    # Explicit temperature is forwarded to Groq when provided.
    _ = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_message(Role.USER, "Hi")],
            system_prompt="Sys",
            model="openai/gpt-oss-20b",
            tools=[],
            options=GenerationOptions(temperature=0.35),
        )
    ]
    assert captured_kwargs[1]["temperature"] == 0.35
    assert "tools" not in captured_kwargs[1]

    await provider.close()
    assert closed is True


async def test_groq_assembles_incremental_streaming_tool_calls_before_turn_complete() -> None:
    async def _fake_stream() -> AsyncIterator[Any]:
        # Chunk 1: first fragment of tool call 0
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_a",
                                function=SimpleNamespace(name="get_time", arguments='{"tz":'),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
            x_groq=None,
        )
        # Chunk 2: second fragment of tool call 0 + start of tool call 1
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name=None, arguments=' "UTC"}'),
                            ),
                            SimpleNamespace(
                                index=1,
                                id="call_b",
                                function=SimpleNamespace(
                                    name="get_weather", arguments='{"city": "Arch"}'
                                ),
                            ),
                        ],
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
            x_groq=None,
        )
        # Chunk 3: finish_reason="tool_calls" + usage
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, tool_calls=None),
                    finish_reason="tool_calls",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=30, completion_tokens=15),
            x_groq=None,
        )

    class _FakeGroqClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        async def _create(self, **_kwargs: Any) -> AsyncIterator[Any]:
            return _fake_stream()

        async def close(self) -> None:
            return None

    store = _make_secret_store({"groq_api_key": "gsk_test"})
    provider = GroqProvider(secret_store=store, client_factory=lambda _k: _FakeGroqClient())

    events = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_message(Role.USER, "Time and weather?")],
            system_prompt="Sys",
            model="openai/gpt-oss-20b",
            tools=[_sample_tool_def()],
        )
    ]

    assert len(events) == 3
    assert isinstance(events[0], ToolCallEvent)
    assert events[0].tool_call == ToolCall(id="call_a", name="get_time", arguments={"tz": "UTC"})
    assert isinstance(events[1], ToolCallEvent)
    assert events[1].tool_call == ToolCall(
        id="call_b", name="get_weather", arguments={"city": "Arch"}
    )
    assert isinstance(events[2], TurnCompleteEvent)
    assert events[2].finish_reason == "tool_calls"
    assert events[2].usage == Usage(prompt_tokens=30, completion_tokens=15)


@pytest.mark.parametrize(
    ("raised_exc", "expected_code", "expected_retryable"),
    [
        (
            groq.AuthenticationError(
                "invalid key",
                response=httpx.Response(401, request=httpx.Request("POST", "https://api.groq.com")),
                body=None,
            ),
            ErrorCode.AUTH,
            False,
        ),
        (
            groq.RateLimitError(
                "rate limit exceeded",
                response=httpx.Response(429, request=httpx.Request("POST", "https://api.groq.com")),
                body=None,
            ),
            ErrorCode.RATE_LIMIT,
            True,
        ),
        (
            groq.BadRequestError(
                "maximum context length exceeded",
                response=httpx.Response(400, request=httpx.Request("POST", "https://api.groq.com")),
                body=None,
            ),
            ErrorCode.CONTEXT_LENGTH,
            False,
        ),
        (
            groq.BadRequestError(
                "invalid parameter",
                response=httpx.Response(400, request=httpx.Request("POST", "https://api.groq.com")),
                body=None,
            ),
            ErrorCode.BAD_REQUEST,
            False,
        ),
        (
            groq.APITimeoutError(request=httpx.Request("POST", "https://api.groq.com")),
            ErrorCode.TIMEOUT,
            True,
        ),
        (
            groq.APIConnectionError(request=httpx.Request("POST", "https://api.groq.com")),
            ErrorCode.NETWORK,
            True,
        ),
        (
            httpx.RemoteProtocolError(
                "peer closed connection without sending complete message body"
            ),
            ErrorCode.NETWORK,
            True,
        ),
        (
            httpx.StreamClosed(),
            ErrorCode.NETWORK,
            True,
        ),
    ],
)
async def test_groq_normalizes_sdk_exceptions(
    raised_exc: Exception,
    expected_code: ErrorCode,
    expected_retryable: bool,
) -> None:
    class _FailingGroqClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        async def _create(self, **_kwargs: Any) -> Any:
            raise raised_exc

        async def close(self) -> None:
            return None

    store = _make_secret_store({"groq_api_key": "gsk_test"})
    provider = GroqProvider(secret_store=store, client_factory=lambda _k: _FailingGroqClient())

    with pytest.raises(ProviderError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[_make_message(Role.USER, "hi")],
            system_prompt="Sys",
            model="openai/gpt-oss-20b",
            tools=[],
        ):
            pass

    err = exc_info.value
    assert err.provider == "groq"
    assert err.code is expected_code
    assert err.retryable is expected_retryable


async def test_groq_missing_api_key_raises_auth_provider_error() -> None:
    provider = GroqProvider(secret_store=_make_secret_store({}))
    with pytest.raises(ProviderError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[_make_message(Role.USER, "hi")],
            system_prompt="Sys",
            model="openai/gpt-oss-20b",
            tools=[],
        ):
            pass
    assert exc_info.value.code is ErrorCode.AUTH
    assert exc_info.value.provider == "groq"
    assert exc_info.value.retryable is False


# ---------------------------------------------------------------------------
# GeminiProvider tests
# ---------------------------------------------------------------------------


def test_gemini_catalog_uses_late_2026_models_and_thinking_level_specs() -> None:
    provider = GeminiProvider(secret_store=_make_secret_store({}))
    assert provider.provider_id == "gemini"
    assert provider.label == "Google Gemini"
    assert provider.default_model == "gemini-3.5-flash-lite"
    assert provider.available_models() == [
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ]
    assert provider.get_model_spec("gemini-2.5-flash") is None
    assert provider.get_model_spec("gemini-2.5-pro") is None

    lite = provider.get_model_spec("gemini-3.5-flash-lite")
    hydrogen = provider.get_model_spec("gemini-4-hydrogen")
    flash38 = provider.get_model_spec("gemini-3.8-flash")
    assert lite is not None and hydrogen is not None and flash38 is not None

    assert lite.omit_sampling_params is True
    assert hydrogen.omit_sampling_params is True
    assert flash38.omit_sampling_params is True

    assert lite.supported_thinking_levels == (
        ThinkingLevel.MINIMAL,
        ThinkingLevel.LOW,
        ThinkingLevel.MEDIUM,
        ThinkingLevel.HIGH,
    )
    assert hydrogen.supported_thinking_levels == (
        ThinkingLevel.LOW,
        ThinkingLevel.MEDIUM,
        ThinkingLevel.HIGH,
    )
    assert flash38.supported_thinking_levels == (
        ThinkingLevel.LOW,
        ThinkingLevel.MEDIUM,
        ThinkingLevel.HIGH,
    )


async def test_gemini_omits_sampling_params_and_validates_thinking_level() -> None:
    captured_calls: list[dict[str, Any]] = []

    async def _empty_stream() -> AsyncIterator[types.GenerateContentResponse]:
        yield types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(role="model", parts=[types.Part.from_text(text="Done")]),
                    finish_reason=types.FinishReason.STOP,
                )
            ],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=12,
                candidates_token_count=3,
            ),
        )

    class _FakeAioModels:
        async def generate_content_stream(
            self, *, model: str, contents: Any, config: types.GenerateContentConfig
        ) -> AsyncIterator[types.GenerateContentResponse]:
            captured_calls.append({"model": model, "contents": contents, "config": config})
            return _empty_stream()

    class _FakeGenAIClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(models=_FakeAioModels(), aclose=self._aclose)
            self.closed = False

        async def _aclose(self) -> None:
            self.closed = True

        def close(self) -> None:
            self.closed = True

    fake_client = _FakeGenAIClient()
    store = _make_secret_store({"gemini_api_key": "AIza_test_key"})
    provider = GeminiProvider(secret_store=store, client_factory=lambda _k: fake_client)

    # Even when temperature=0.8 is passed, Gemini 3.5+/4 must omit temperature/top_p/top_k.
    events = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_message(Role.USER, "Hello")],
            system_prompt="You are Champo.",
            model="gemini-3.5-flash-lite",
            tools=[_sample_tool_def()],
            options=GenerationOptions(temperature=0.8, thinking_level=ThinkingLevel.MINIMAL),
        )
    ]
    assert [e.delta for e in events if isinstance(e, TextDeltaEvent)] == ["Done"]
    assert isinstance(events[-1], TurnCompleteEvent)
    assert events[-1].usage == Usage(prompt_tokens=12, completion_tokens=3)

    cfg: types.GenerateContentConfig = captured_calls[0]["config"]
    dumped = cfg.model_dump(exclude_none=True)
    assert "temperature" not in dumped
    assert "top_p" not in dumped
    assert "top_k" not in dumped
    assert cfg.thinking_config is not None
    assert cfg.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert cfg.thinking_config.thinking_budget is None
    assert cfg.system_instruction == "You are Champo."
    assert cfg.tools is not None and len(cfg.tools) == 1

    # MINIMAL must be rejected on gemini-4-hydrogen and gemini-3.8-flash before hitting SDK.
    for restricted_model in ("gemini-4-hydrogen", "gemini-3.8-flash"):
        with pytest.raises(ProviderError) as exc_info:
            async for _ in provider.stream_turn(
                messages=[_make_message(Role.USER, "Think")],
                system_prompt="Sys",
                model=restricted_model,
                tools=[],
                options=GenerationOptions(thinking_level=ThinkingLevel.MINIMAL),
            ):
                pass
        assert exc_info.value.code is ErrorCode.INVALID_REQUEST
        assert exc_info.value.provider == "gemini"
        assert exc_info.value.retryable is False

    assert len(captured_calls) == 1

    await provider.close()
    assert fake_client.closed is True


async def test_gemini_thought_signature_round_trip_and_tool_response_mapping() -> None:
    sig_tool_bytes = b"\x00\x01\xffgemini-tool-thought-signature"
    sig_text_bytes = b"\x02\x03gemini-text-thought-signature"
    captured_contents: list[list[types.Content]] = []

    turn_counter = 0

    class _FakeAioModels:
        async def generate_content_stream(
            self, *, model: str, contents: list[types.Content], config: types.GenerateContentConfig
        ) -> AsyncIterator[types.GenerateContentResponse]:
            nonlocal turn_counter
            turn_counter += 1
            captured_contents.append(contents)

            if turn_counter == 1:
                async def _turn1() -> AsyncIterator[types.GenerateContentResponse]:
                    yield types.GenerateContentResponse(
                        candidates=[
                            types.Candidate(
                                content=types.Content(
                                    role="model",
                                    parts=[
                                        types.Part(
                                            function_call=types.FunctionCall(
                                                name="get_weather",
                                                args={"city": "Osaka"},
                                            ),
                                            thought_signature=sig_tool_bytes,
                                        )
                                    ],
                                ),
                                finish_reason=types.FinishReason.STOP,
                            )
                        ],
                        usage_metadata=types.GenerateContentResponseUsageMetadata(
                            prompt_token_count=20,
                            candidates_token_count=8,
                        ),
                    )

                return _turn1()

            async def _turn2() -> AsyncIterator[types.GenerateContentResponse]:
                yield types.GenerateContentResponse(
                    candidates=[
                        types.Candidate(
                            content=types.Content(
                                role="model",
                                parts=[
                                    types.Part(
                                        text="It is sunny in Osaka.",
                                        thought_signature=sig_text_bytes,
                                    )
                                ],
                            ),
                            finish_reason=types.FinishReason.STOP,
                        )
                    ],
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=35,
                        candidates_token_count=6,
                    ),
                )

            return _turn2()

    class _FakeGenAIClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(models=_FakeAioModels(), aclose=self._aclose)

        async def _aclose(self) -> None:
            return None

    store = _make_secret_store({"gemini_api_key": "AIza_test"})
    provider = GeminiProvider(secret_store=store, client_factory=lambda _k: _FakeGenAIClient())

    # Turn 1: Receive function_call with thought_signature (and no fc.id -> synthesized call_id).
    user_msg = _make_message(Role.USER, "Weather in Osaka?", seq=1)
    turn1_events = [
        ev
        async for ev in provider.stream_turn(
            messages=[user_msg],
            system_prompt="Sys",
            model="gemini-3.5-flash-lite",
            tools=[_sample_tool_def()],
        )
    ]

    tool_events = [e for e in turn1_events if isinstance(e, ToolCallEvent)]
    assert len(tool_events) == 1
    tc = tool_events[0].tool_call
    assert tc.id.startswith("gemini_call_")
    assert tc.name == "get_weather"
    assert tc.arguments == {"city": "Osaka"}
    assert tc.provider_metadata == {
        "gemini": {"thought_signature": base64.b64encode(sig_tool_bytes).decode("ascii")}
    }
    assert isinstance(turn1_events[-1], TurnCompleteEvent)
    assert turn1_events[-1].finish_reason == "tool_calls"

    # Turn 2: Replay assistant tool_call + tool result back to Gemini.
    assistant_tool_msg = _make_message(Role.ASSISTANT, "", seq=2, tool_calls=[tc])
    tool_result_msg = _make_message(
        Role.TOOL,
        "Sunny 24C",
        seq=3,
        tool_result=ToolResult(call_id=tc.id, name="get_weather", ok=True, content="Sunny 24C"),
    )

    turn2_events = [
        ev
        async for ev in provider.stream_turn(
            messages=[user_msg, assistant_tool_msg, tool_result_msg],
            system_prompt="Sys",
            model="gemini-3.5-flash-lite",
            tools=[_sample_tool_def()],
        )
    ]

    # Verify outgoing Turn 2 contents restored thought_signature bytes & mapped Role.TOOL properly.
    sent = captured_contents[1]
    assert len(sent) == 3
    assert sent[0].role == "user"
    assert sent[1].role == "model"
    assert sent[1].parts is not None
    fc_part = sent[1].parts[0]
    assert fc_part.function_call is not None
    assert fc_part.function_call.name == "get_weather"
    assert fc_part.function_call.args == {"city": "Osaka"}
    assert fc_part.thought_signature == sig_tool_bytes

    assert sent[2].role == "user"
    assert sent[2].parts is not None
    fr_part = sent[2].parts[0]
    assert fr_part.function_response is not None
    assert fr_part.function_response.name == "get_weather"
    assert fr_part.function_response.response == {"ok": True, "result": "Sunny 24C"}

    # Verify Turn 2 text thought_signature captured on TurnCompleteEvent.provider_metadata.
    assert [e.delta for e in turn2_events if isinstance(e, TextDeltaEvent)] == [
        "It is sunny in Osaka."
    ]
    done = turn2_events[-1]
    assert isinstance(done, TurnCompleteEvent)
    assert done.finish_reason == "stop"
    assert done.provider_metadata == {
        "gemini": {"thought_signatures": [base64.b64encode(sig_text_bytes).decode("ascii")]}
    }


@pytest.mark.parametrize(
    ("raised_exc", "expected_code", "expected_retryable"),
    [
        (
            genai_errors.ClientError(401, {"error": {"message": "API key invalid"}}),
            ErrorCode.AUTH,
            False,
        ),
        (
            genai_errors.ClientError(403, {"error": {"message": "Permission denied"}}),
            ErrorCode.AUTH,
            False,
        ),
        (
            genai_errors.ClientError(429, {"error": {"message": "Quota exceeded"}}),
            ErrorCode.RATE_LIMIT,
            True,
        ),
        (
            genai_errors.ClientError(
                400, {"error": {"message": "Invalid function_declaration schema"}}
            ),
            ErrorCode.TOOL_SCHEMA,
            False,
        ),
        (
            genai_errors.ClientError(400, {"error": {"message": "Malformed content"}}),
            ErrorCode.BAD_REQUEST,
            False,
        ),
        (
            genai_errors.ServerError(503, {"error": {"message": "Service unavailable"}}),
            ErrorCode.NETWORK,
            True,
        ),
        (
            TimeoutError("stream timed out"),
            ErrorCode.TIMEOUT,
            True,
        ),
        (
            httpx.RemoteProtocolError(
                "peer closed connection without sending complete message body"
            ),
            ErrorCode.NETWORK,
            True,
        ),
        (
            httpx.StreamClosed(),
            ErrorCode.NETWORK,
            True,
        ),
    ],
)
async def test_gemini_normalizes_api_errors(
    raised_exc: Exception,
    expected_code: ErrorCode,
    expected_retryable: bool,
) -> None:
    class _FailingAioModels:
        async def generate_content_stream(self, **_kwargs: Any) -> Any:
            raise raised_exc

    class _FailingClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(models=_FailingAioModels(), aclose=self._aclose)

        async def _aclose(self) -> None:
            return None

    store = _make_secret_store({"gemini_api_key": "AIza_test"})
    provider = GeminiProvider(secret_store=store, client_factory=lambda _k: _FailingClient())

    with pytest.raises(ProviderError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[_make_message(Role.USER, "hi")],
            system_prompt="Sys",
            model="gemini-3.5-flash-lite",
            tools=[],
        ):
            pass

    err = exc_info.value
    assert err.provider == "gemini"
    assert err.code is expected_code
    assert err.retryable is expected_retryable
