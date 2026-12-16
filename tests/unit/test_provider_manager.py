"""Unit tests for ProviderRouter and ProviderManager."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from champo.core.errors import ChampoError, ErrorCode, ProviderError
from champo.core.models import (
    ContextTransferPolicy,
    GenerationOptions,
    Message,
    ModelSpec,
    Role,
    RoutingMode,
    StreamEvent,
    TextDeltaEvent,
    ThinkingLevel,
    ToolCall,
    ToolCallEvent,
    ToolDefinition,
    TurnCompleteEvent,
    Usage,
)
from champo.providers.base import BaseAIProvider, ProviderCapabilities
from champo.providers.gemini_provider import GeminiProvider
from champo.providers.groq_provider import GroqProvider
from champo.providers.manager import ProviderManager
from champo.providers.quota import parse_rate_limit_headers, parse_reset_duration_sec
from champo.providers.router import ProviderRouter, RouteDecision, is_programming_prompt
from champo.security.secrets import SecretStore


def _make_secret_store(keys: dict[str, str]) -> SecretStore:
    def _get(service: str, username: str) -> str | None:
        return keys.get(username)

    return SecretStore(keyring_get=_get, env={})


def _make_message(
    role: Role,
    content: str,
    *,
    seq: int = 1,
    provider_metadata: dict[str, Any] | None = None,
    tool_calls: list[ToolCall] | None = None,
) -> Message:
    return Message(
        id=f"msg_{seq}",
        session_id="sess_01",
        seq=seq,
        role=role,
        content=content,
        tool_calls=tool_calls or [],
        created_at_ms=1_797_125_000_000 + seq,
        provider_metadata=provider_metadata or {},
    )


class _StubProvider(BaseAIProvider):
    """Deterministic fake provider for testing ProviderManager orchestration."""

    def __init__(
        self,
        provider_id: str,
        label: str,
        specs: list[ModelSpec],
        *,
        scripted_events: list[StreamEvent | Exception] | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.label = label
        self._specs = specs
        self.default_model = specs[0].id
        self.capabilities = ProviderCapabilities()
        self._scripted = list(scripted_events or [])
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def model_specs(self) -> list[ModelSpec]:
        return list(self._specs)

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        system_prompt: str,
        model: str,
        tools: list[ToolDefinition],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append(
            {
                "messages": messages,
                "system_prompt": system_prompt,
                "model": model,
                "tools": tools,
                "options": options,
            }
        )
        for item in self._scripted:
            if isinstance(item, Exception):
                raise item
            yield item

    async def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# ProviderRouter tests
# ---------------------------------------------------------------------------


def test_router_manual_mode_respects_active_selection_and_fallback_flag() -> None:
    router = ProviderRouter()

    decision = router.decide(
        "Please perform a deep architecture analysis of this system.",
        active_provider="groq",
        active_model="openai/gpt-oss-120b",
        routing_mode=RoutingMode.MANUAL,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
    )
    assert decision.provider_id == "groq"
    assert decision.model == "openai/gpt-oss-120b"
    assert decision.fallback_provider_id == "gemini"
    assert decision.fallback_model == "gemini-3.5-flash-lite"

    no_fb = router.decide(
        "Hi",
        active_provider="gemini",
        active_model="gemini-4-hydrogen",
        routing_mode=RoutingMode.MANUAL,
        fallback_enabled=False,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
    )
    assert no_fb.provider_id == "gemini"
    assert no_fb.model == "gemini-4-hydrogen"
    assert no_fb.fallback_provider_id is None
    assert no_fb.fallback_model is None


def test_router_auto_mode_heuristics_and_key_availability() -> None:
    router = ProviderRouter()

    # Fast everyday/tool turn -> Groq
    fast = router.decide(
        "What time is it?",
        active_provider="gemini",
        active_model="gemini-3.5-flash-lite",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
    )
    assert fast.provider_id == "groq"
    assert fast.model == "openai/gpt-oss-20b"
    assert fast.fallback_provider_id == "gemini"
    assert fast.fallback_model == "gemini-3.5-flash-lite"

    # Attachments -> Gemini flash-lite
    attached = router.decide(
        "What is in this screenshot?",
        active_provider="groq",
        active_model="openai/gpt-oss-20b",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
        has_attachments=True,
    )
    assert attached.provider_id == "gemini"
    assert attached.model == "gemini-3.5-flash-lite"

    # Long prompt (>= 600 chars) -> Gemini flash-lite
    long_prompt = router.decide(
        "x" * 600,
        active_provider="groq",
        active_model="openai/gpt-oss-20b",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
    )
    assert long_prompt.provider_id == "gemini"
    assert long_prompt.model == "gemini-3.5-flash-lite"

    # Deep reasoning cue -> Gemini 4 Hydrogen
    deep = router.decide(
        "Do a deep analysis of the architecture trade-offs between SQLite and Postgres.",
        active_provider="groq",
        active_model="openai/gpt-oss-20b",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
    )
    assert deep.provider_id == "gemini"
    assert deep.model == "gemini-4-hydrogen"

    # Missing Groq key forces Auto mode to route to Gemini with no Groq fallback
    gemini_only = router.decide(
        "What time is it?",
        active_provider="groq",
        active_model="openai/gpt-oss-20b",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
        available_keys={"groq": False, "gemini": True},
    )
    assert gemini_only.provider_id == "gemini"
    assert gemini_only.model == "gemini-3.5-flash-lite"
    assert gemini_only.fallback_provider_id is None


# ---------------------------------------------------------------------------
# ProviderManager validation, context policy, and snapshot tests
# ---------------------------------------------------------------------------


def test_manager_validate_selection_enforces_catalog_and_thinking_level() -> None:
    store = _make_secret_store({})
    manager = ProviderManager(
        providers={
            "groq": GroqProvider(secret_store=store),
            "gemini": GeminiProvider(secret_store=store),
        },
        secret_store=store,
    )

    assert manager.validate_selection("groq", "openai/gpt-oss-20b", None) == (
        "groq",
        "openai/gpt-oss-20b",
        None,
    )
    assert manager.validate_selection(
        "gemini", "gemini-3.5-flash-lite", ThinkingLevel.MINIMAL
    ) == ("gemini", "gemini-3.5-flash-lite", ThinkingLevel.MINIMAL)
    assert manager.validate_selection(
        "gemini", "gemini-4-hydrogen", ThinkingLevel.HIGH
    ) == ("gemini", "gemini-4-hydrogen", ThinkingLevel.HIGH)

    with pytest.raises(ChampoError) as bad_provider:
        manager.validate_selection("unknown", "foo", None)
    assert bad_provider.value.code is ErrorCode.INVALID_REQUEST

    with pytest.raises(ChampoError) as bad_model:
        manager.validate_selection("groq", "llama-3.3-70b-versatile", None)
    assert bad_model.value.code is ErrorCode.INVALID_REQUEST

    for restricted_model in ("gemini-4-hydrogen", "gemini-3.8-flash"):
        with pytest.raises(ChampoError) as bad_thinking:
            manager.validate_selection("gemini", restricted_model, ThinkingLevel.MINIMAL)
        assert bad_thinking.value.code is ErrorCode.INVALID_REQUEST

    with pytest.raises(ChampoError) as groq_thinking:
        manager.validate_selection("groq", "openai/gpt-oss-20b", ThinkingLevel.LOW)
    assert groq_thinking.value.code is ErrorCode.INVALID_REQUEST


def test_manager_context_transfer_policies_and_explicit_decisions() -> None:
    store = _make_secret_store({})
    providers: dict[str, BaseAIProvider] = {
        "groq": GroqProvider(secret_store=store),
        "gemini": GeminiProvider(secret_store=store),
    }

    mgr_ask = ProviderManager(
        providers=providers,
        secret_store=store,
        context_transfer_policy=ContextTransferPolicy.ASK,
    )
    assert mgr_ask.check_context_transfer("groq", "gemini", False, None) == "proceed_carry"
    assert mgr_ask.check_context_transfer("groq", "groq", True, None) == "proceed_carry"
    assert mgr_ask.check_context_transfer("groq", "gemini", True, None) == "ask_user"
    assert mgr_ask.check_context_transfer("groq", "gemini", True, "carry_over") == "proceed_carry"
    assert mgr_ask.check_context_transfer("groq", "gemini", True, "isolated") == "proceed_isolated"

    mgr_isolated = ProviderManager(
        providers=providers,
        secret_store=store,
        context_transfer_policy=ContextTransferPolicy.ISOLATED,
    )
    assert mgr_isolated.check_context_transfer("groq", "gemini", True, None) == "proceed_isolated"

    mgr_carry = ProviderManager(
        providers=providers,
        secret_store=store,
        context_transfer_policy=ContextTransferPolicy.CARRY_OVER,
    )
    assert mgr_carry.check_context_transfer("groq", "gemini", True, None) == "proceed_carry"


async def test_manager_provider_catalog_snapshot_exposes_has_key_only() -> None:
    secret_groq = "gsk_super_secret_do_not_leak"
    store = _make_secret_store({"groq_api_key": secret_groq})
    manager = ProviderManager(
        providers={
            "groq": GroqProvider(secret_store=store),
            "gemini": GeminiProvider(secret_store=store),
        },
        secret_store=store,
    )

    snapshot = await manager.provider_catalog_snapshot()
    serialized = json.dumps(snapshot)
    assert secret_groq not in serialized
    assert "gsk_" not in serialized

    assert snapshot == [
        {
            "id": "groq",
            "label": "Groq",
            "has_key": True,
            "default_model": "openai/gpt-oss-120b",
            "models": [
                {"id": "openai/gpt-oss-20b", "supported_thinking_levels": []},
                {"id": "openai/gpt-oss-120b", "supported_thinking_levels": []},
                {"id": "qwen/qwen3.8-27b", "supported_thinking_levels": []},
            ],
        },
        {
            "id": "gemini",
            "label": "Google Gemini",
            "has_key": False,
            "default_model": "gemini-3.5-flash-lite",
            "models": [
                {
                    "id": "gemini-3.5-flash-lite",
                    "supported_thinking_levels": ["minimal", "low", "medium", "high"],
                },
                {
                    "id": "gemini-4-hydrogen",
                    "supported_thinking_levels": ["low", "medium", "high"],
                },
                {
                    "id": "gemini-3.8-flash",
                    "supported_thinking_levels": ["low", "medium", "high"],
                },
            ],
        },
    ]


# ---------------------------------------------------------------------------
# ProviderManager fallback, metadata stripping & usage tests
# ---------------------------------------------------------------------------


async def test_manager_pre_token_429_fallback_with_single_turn_isolation_and_usage() -> None:
    groq_stub = _StubProvider(
        "groq",
        "Groq",
        [ModelSpec(id="openai/gpt-oss-20b")],
        scripted_events=[
            ProviderError(
                code=ErrorCode.RATE_LIMIT,
                message="429 rate limited",
                provider="groq",
                retryable=True,
                status_code=429,
            )
        ],
    )
    gemini_stub = _StubProvider(
        "gemini",
        "Google Gemini",
        [ModelSpec(id="gemini-3.5-flash-lite", omit_sampling_params=True)],
        scripted_events=[
            TextDeltaEvent(delta="Fallback reply."),
            TurnCompleteEvent(
                finish_reason="stop",
                usage=Usage(prompt_tokens=15, completion_tokens=5),
            ),
        ],
    )
    manager = ProviderManager(
        providers={"groq": groq_stub, "gemini": gemini_stub},
        secret_store=_make_secret_store({}),
    )

    prior_msg = _make_message(
        Role.USER,
        "Earlier secret context",
        seq=1,
        provider_metadata={"groq": {"trace": "1"}, "gemini": {"thought_signature": "abc"}},
    )
    current_msg = _make_message(
        Role.USER,
        "Current turn question",
        seq=2,
        provider_metadata={"groq": {"trace": "2"}, "gemini": {"thought_signature": "def"}},
    )
    route = RouteDecision(
        provider_id="groq",
        model="openai/gpt-oss-20b",
        fallback_provider_id="gemini",
        fallback_model="gemini-3.5-flash-lite",
        reason="manual_selection",
    )

    envelopes = [
        env
        async for env in manager.stream_with_fallback(
            messages=[prior_msg, current_msg],
            current_turn_message=current_msg,
            system_prompt="Sys",
            tools=[],
            route=route,
            allow_history_on_fallback=False,
        )
    ]

    assert len(envelopes) == 2
    assert all(e.provider_id == "gemini" for e in envelopes)
    assert all(e.model == "gemini-3.5-flash-lite" for e in envelopes)
    assert all(e.fallback_used is True for e in envelopes)
    assert all(e.context_isolated is True for e in envelopes)
    assert envelopes[0].fallback_error is not None
    assert envelopes[0].fallback_error.code is ErrorCode.RATE_LIMIT

    # Primary saw both messages stripped of gemini metadata.
    assert len(groq_stub.calls) == 1
    assert len(groq_stub.calls[0]["messages"]) == 2
    assert groq_stub.calls[0]["messages"][0].provider_metadata == {"groq": {"trace": "1"}}

    # Fallback received ONLY the current turn message (isolated), stripped of groq metadata.
    assert len(gemini_stub.calls) == 1
    fb_msgs = gemini_stub.calls[0]["messages"]
    assert len(fb_msgs) == 1
    assert fb_msgs[0].content == "Current turn question"
    assert fb_msgs[0].provider_metadata == {"gemini": {"thought_signature": "def"}}

    # Original stored message was never mutated.
    assert current_msg.provider_metadata == {
        "groq": {"trace": "2"},
        "gemini": {"thought_signature": "def"},
    }

    usage_snap = manager.usage_snapshot()
    assert {k: v for k, v in usage_snap.items() if k != "quotas"} == {
        "requests": 1,
        "prompt_tokens": 15,
        "completion_tokens": 5,
        "by_provider": {
            "groq": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
            "gemini": {"requests": 1, "prompt_tokens": 15, "completion_tokens": 5},
        },
    }
    assert usage_snap["quotas"]["groq"]["status"] == "limited"
    assert usage_snap["quotas"]["gemini"]["status"] == "ready"


async def test_manager_pre_token_429_fallback_with_carry_over_passes_stripped_history() -> None:
    groq_stub = _StubProvider(
        "groq",
        "Groq",
        [ModelSpec(id="openai/gpt-oss-20b")],
        scripted_events=[
            ProviderError(
                code=ErrorCode.RATE_LIMIT,
                message="429 rate limited",
                provider="groq",
                retryable=True,
                status_code=429,
            )
        ],
    )
    gemini_stub = _StubProvider(
        "gemini",
        "Google Gemini",
        [ModelSpec(id="gemini-3.5-flash-lite", omit_sampling_params=True)],
        scripted_events=[
            TextDeltaEvent(delta="Carried over."),
            TurnCompleteEvent(
                finish_reason="stop",
                usage=Usage(prompt_tokens=40, completion_tokens=10),
            ),
        ],
    )
    manager = ProviderManager(
        providers={"groq": groq_stub, "gemini": gemini_stub},
        secret_store=_make_secret_store({}),
        context_transfer_policy=ContextTransferPolicy.CARRY_OVER,
    )

    msg1 = _make_message(Role.USER, "Turn 1", seq=1, provider_metadata={"groq": {"id": "g1"}})
    msg2 = _make_message(Role.USER, "Turn 2", seq=2, provider_metadata={"groq": {"id": "g2"}})
    route = RouteDecision(
        provider_id="groq",
        model="openai/gpt-oss-20b",
        fallback_provider_id="gemini",
        fallback_model="gemini-3.5-flash-lite",
        reason="manual_selection",
    )

    envelopes = [
        env
        async for env in manager.stream_with_fallback(
            messages=[msg1, msg2],
            current_turn_message=msg2,
            system_prompt="Sys",
            tools=[],
            route=route,
            allow_history_on_fallback=True,
        )
    ]

    assert all(e.fallback_used is True for e in envelopes)
    assert all(e.context_isolated is False for e in envelopes)
    fb_msgs = gemini_stub.calls[0]["messages"]
    assert [m.content for m in fb_msgs] == ["Turn 1", "Turn 2"]
    assert all(m.provider_metadata == {} for m in fb_msgs)


async def test_manager_mid_stream_text_falls_back_with_reset_but_tool_call_does_not() -> None:
    # 1) Mid-stream text interruption -> cleanly retries fallback with stream_reset=True
    groq_text = _StubProvider(
        "groq",
        "Groq",
        [ModelSpec(id="openai/gpt-oss-20b")],
        scripted_events=[
            TextDeltaEvent(delta="Partial "),
            ProviderError(
                code=ErrorCode.NETWORK,
                message="Stream interrupted mid-turn",
                provider="groq",
                retryable=True,
                status_code=503,
            ),
        ],
    )
    gemini_text = _StubProvider(
        "gemini",
        "Google Gemini",
        [ModelSpec(id="gemini-3.5-flash-lite", omit_sampling_params=True)],
        scripted_events=[TextDeltaEvent(delta="Fresh fallback answer")],
    )
    manager_text = ProviderManager(
        providers={"groq": groq_text, "gemini": gemini_text},
        secret_store=_make_secret_store({}),
    )
    msg = _make_message(Role.USER, "Hello", seq=1)
    route = RouteDecision(
        provider_id="groq",
        model="openai/gpt-oss-20b",
        fallback_provider_id="gemini",
        fallback_model="gemini-3.5-flash-lite",
        reason="manual_selection",
    )
    envelopes = [
        env
        async for env in manager_text.stream_with_fallback(
            messages=[msg],
            current_turn_message=msg,
            system_prompt="Sys",
            tools=[],
            route=route,
            allow_history_on_fallback=False,
        )
    ]
    assert len(envelopes) == 2
    assert envelopes[0].provider_id == "groq"
    assert envelopes[0].stream_reset is False
    assert envelopes[1].provider_id == "gemini"
    assert envelopes[1].fallback_used is True
    assert envelopes[1].stream_reset is True
    assert len(gemini_text.calls) == 1

    # 2) ToolCallEvent already emitted -> never falls back
    groq_tool = _StubProvider(
        "groq",
        "Groq",
        [ModelSpec(id="openai/gpt-oss-20b")],
        scripted_events=[
            ToolCallEvent(tool_call=ToolCall(id="c1", name="get_time", arguments={})),
            ProviderError(
                code=ErrorCode.NETWORK,
                message="Stream interrupted mid-turn",
                provider="groq",
                retryable=True,
            ),
        ],
    )
    gemini_tool = _StubProvider(
        "gemini",
        "Google Gemini",
        [ModelSpec(id="gemini-3.5-flash-lite", omit_sampling_params=True)],
        scripted_events=[TextDeltaEvent(delta="Should never run")],
    )
    manager_tool = ProviderManager(
        providers={"groq": groq_tool, "gemini": gemini_tool},
        secret_store=_make_secret_store({}),
    )
    emitted: list[StreamEvent] = []
    with pytest.raises(ProviderError) as exc_info:
        async for env in manager_tool.stream_with_fallback(
            messages=[msg],
            current_turn_message=msg,
            system_prompt="Sys",
            tools=[],
            route=route,
            allow_history_on_fallback=False,
        ):
            emitted.append(env.event)

    assert exc_info.value.code is ErrorCode.NETWORK
    assert len(emitted) == 1
    assert len(gemini_tool.calls) == 0


async def test_manager_does_not_fallback_on_non_retryable_error_and_closes_providers() -> None:
    groq_stub = _StubProvider(
        "groq",
        "Groq",
        [ModelSpec(id="openai/gpt-oss-20b")],
        scripted_events=[
            ProviderError(
                code=ErrorCode.AUTH,
                message="Invalid Groq API key",
                provider="groq",
                retryable=False,
                status_code=401,
            )
        ],
    )
    gemini_stub = _StubProvider(
        "gemini",
        "Google Gemini",
        [ModelSpec(id="gemini-3.5-flash-lite", omit_sampling_params=True)],
        scripted_events=[TextDeltaEvent(delta="Should not be called")],
    )
    manager = ProviderManager(
        providers={"groq": groq_stub, "gemini": gemini_stub},
        secret_store=_make_secret_store({"groq_api_key": "gsk_x", "gemini_api_key": "AIza_x"}),
        routing_mode=RoutingMode.AUTO,
    )

    decision = await manager.decide_route("What time is it?")
    assert decision.provider_id == "groq"
    assert decision.fallback_provider_id == "gemini"

    msg = _make_message(Role.USER, "What time is it?", seq=1)
    with pytest.raises(ProviderError) as exc_info:
        async for _ in manager.stream_with_fallback(
            messages=[msg],
            current_turn_message=msg,
            system_prompt="Sys",
            tools=[],
            route=decision,
            allow_history_on_fallback=False,
        ):
            pass

    assert exc_info.value.code is ErrorCode.AUTH
    assert len(gemini_stub.calls) == 0

    await manager.close()
    assert groq_stub.closed is True
    assert gemini_stub.closed is True


def test_manager_usage_snapshot_tracks_per_provider_breakdown() -> None:
    store = _make_secret_store({})
    manager = ProviderManager(
        providers={
            "groq": GroqProvider(secret_store=store),
            "gemini": GeminiProvider(secret_store=store),
        },
        secret_store=store,
    )
    manager.record_usage(Usage(prompt_tokens=100, completion_tokens=25), provider_id="groq")
    manager.record_usage(Usage(prompt_tokens=300, completion_tokens=80), provider_id="gemini")

    snap = manager.usage_snapshot()
    assert snap["requests"] == 2
    assert snap["prompt_tokens"] == 400
    assert snap["completion_tokens"] == 105
    assert snap["by_provider"]["groq"] == {
        "requests": 1,
        "prompt_tokens": 100,
        "completion_tokens": 25,
    }
    assert snap["by_provider"]["gemini"] == {
        "requests": 1,
        "prompt_tokens": 300,
        "completion_tokens": 80,
    }


def test_is_programming_prompt_detects_coding_without_false_positives() -> None:
    assert is_programming_prompt("Write a Python script to check leap years")
    assert is_programming_prompt("Fix this Traceback (most recent call last): KeyError")
    assert is_programming_prompt("Here is my snippet:\n```js\nconst x = 1;\n```")
    assert is_programming_prompt("How do I write a regex for emails?")
    assert is_programming_prompt("simple input output script that asks year")
    assert not is_programming_prompt("What time is it?")
    assert not is_programming_prompt("Go to sleep, Champo")
    assert not is_programming_prompt("Tell me a joke about cats")


def test_router_auto_coding_fast_first_chain_and_sticky_followup() -> None:
    router = ProviderRouter()
    keys = {
        "groq": True,
        "gemini": True,
        "cloudflare": True,
        "openrouter": True,
        "nvidia": True,
    }

    coding = router.decide(
        "Write a Python leap year checker script",
        active_provider="gemini",
        active_model="gemini-3.5-flash-lite",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-120b",
        default_gemini_model="gemini-3.5-flash-lite",
        available_keys=keys,
    )
    assert coding.reason == "auto_coding"
    assert coding.provider_id == "groq"
    assert coding.model == "openai/gpt-oss-120b"
    assert coding.fallback_chain[:5] == (
        ("gemini", "gemini-4-hydrogen"),
        ("gemini", "gemini-3.8-flash"),
        ("cloudflare", "@cf/qwen/qwen2.5-coder-32b-instruct"),
        ("openrouter", "deepseek/deepseek-r1-0528:free"),
        ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
    )

    # Without Groq key, starts at Gemini's strongest coding model and cascades to 3.8-flash
    no_groq = router.decide(
        "Debug this Rust borrow checker error",
        active_provider="gemini",
        active_model="gemini-3.5-flash-lite",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-120b",
        default_gemini_model="gemini-3.5-flash-lite",
        available_keys={"groq": False, "gemini": True, "cloudflare": True},
    )
    assert no_groq.reason == "auto_coding"
    assert no_groq.provider_id == "gemini"
    assert no_groq.model == "gemini-4-hydrogen"
    assert no_groq.fallback_chain == (
        ("gemini", "gemini-3.8-flash"),
        ("cloudflare", "@cf/qwen/qwen2.5-coder-32b-instruct"),
    )

    # Short non-keyword follow-up stays on coding chain when previous turn had code
    sticky = router.decide(
        "Now add input validation for negative numbers",
        active_provider="gemini",
        active_model="gemini-3.5-flash-lite",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-120b",
        default_gemini_model="gemini-3.5-flash-lite",
        available_keys={"groq": True, "gemini": True},
        previous_turn_had_code=True,
    )
    assert sticky.reason == "auto_coding_sticky"
    assert sticky.provider_id == "groq"
    assert sticky.model == "openai/gpt-oss-120b"
    assert sticky.fallback_chain == (
        ("gemini", "gemini-4-hydrogen"),
        ("gemini", "gemini-3.8-flash"),
    )


@pytest.mark.asyncio
async def test_manager_stream_with_fallback_supports_intra_provider_model_cascade() -> None:
    class _ModelAwareGeminiStub(_StubProvider):
        async def stream_turn(
            self,
            *,
            messages: list[Message],
            system_prompt: str,
            model: str,
            tools: list[ToolDefinition],
            options: GenerationOptions | None = None,
        ) -> AsyncIterator[StreamEvent]:
            self.calls.append({"model": model, "messages": messages})
            if model == "gemini-4-hydrogen":
                raise ProviderError(
                    code=ErrorCode.RATE_LIMIT,
                    message="429 on hydrogen",
                    provider="gemini",
                    retryable=True,
                )
            yield TextDeltaEvent(delta="print('ok')")
            yield TurnCompleteEvent(usage=Usage(prompt_tokens=10, completion_tokens=5))

    gemini_stub = _ModelAwareGeminiStub(
        "gemini",
        "Google Gemini",
        [
            ModelSpec(id="gemini-4-hydrogen", omit_sampling_params=True),
            ModelSpec(id="gemini-3.8-flash", omit_sampling_params=True),
        ],
    )
    manager = ProviderManager(
        providers={"gemini": gemini_stub},
        secret_store=_make_secret_store({"gemini_api_key": "AIza_x"}),
        active_provider="gemini",
        routing_mode=RoutingMode.AUTO,
    )

    decision = await manager.decide_route("Write a Python function")
    assert decision.provider_id == "gemini"
    assert decision.model == "gemini-4-hydrogen"
    assert decision.fallback_chain == (("gemini", "gemini-3.8-flash"),)

    history = [
        _make_message(Role.USER, "Earlier question", seq=1),
        _make_message(Role.ASSISTANT, "Earlier answer", seq=2),
        _make_message(Role.USER, "Write a Python function", seq=3),
    ]
    chunks = [
        env
        async for env in manager.stream_with_fallback(
            messages=history,
            current_turn_message=history[-1],
            system_prompt="Sys",
            tools=[],
            route=decision,
            allow_history_on_fallback=False,
        )
    ]
    assert [c["model"] for c in gemini_stub.calls] == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    # Same-provider fallback keeps full history instead of isolating context
    assert len(gemini_stub.calls[1]["messages"]) == 3
    assert chunks[0].model == "gemini-3.8-flash"
    assert chunks[0].fallback_used is True
    assert chunks[0].context_isolated is False


def test_parse_rate_limit_headers_and_duration() -> None:
    assert parse_reset_duration_sec("2m30s") == pytest.approx(150.0)
    assert parse_reset_duration_sec("1h5m10s") == pytest.approx(3910.0)
    assert parse_reset_duration_sec("500ms") == pytest.approx(0.5)
    assert parse_reset_duration_sec("45") == pytest.approx(45.0)

    now = 1_797_245_000_000
    parsed = parse_rate_limit_headers(
        {
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-remaining-requests": "980",
            "x-ratelimit-reset-requests": "10m",
            "x-ratelimit-limit-tokens": "200000",
            "x-ratelimit-remaining-tokens": "150000",
            "x-ratelimit-reset-tokens": "45s",
        },
        now_ms=now,
    )
    assert parsed is not None
    assert parsed["requests_limit"] == 1000
    assert parsed["requests_remaining"] == 980
    assert parsed["tokens_limit"] == 200000
    assert parsed["tokens_remaining"] == 150000
    assert parsed["reset_at_ms"] == now + 600_000


def test_manager_usage_snapshot_exposes_live_and_estimated_quotas() -> None:
    store = _make_secret_store({})
    groq_stub = _StubProvider(
        "groq",
        "Groq",
        [ModelSpec(id="openai/gpt-oss-120b")],
    )
    groq_stub.last_rate_limit = {
        "requests_limit": 1000,
        "requests_remaining": 150,
        "tokens_limit": 100000,
        "tokens_remaining": 80000,
        "reset_at_ms": 9_999_999_999_000,
        "retry_after_sec": None,
        "observed_at_ms": 1_797_245_000_000,
    }
    gemini_stub = _StubProvider(
        "gemini",
        "Google Gemini",
        [ModelSpec(id="gemini-3.5-flash-lite", omit_sampling_params=True)],
    )
    manager = ProviderManager(
        providers={"groq": groq_stub, "gemini": gemini_stub},
        secret_store=store,
    )
    manager._capture_provider_rate_limit("groq", groq_stub)
    manager.record_usage(Usage(prompt_tokens=1000, completion_tokens=500), provider_id="gemini")

    snap = manager.usage_snapshot()
    assert "quotas" in snap
    groq_q = snap["quotas"]["groq"]
    assert groq_q["source"] == "live"
    assert groq_q["requests_remaining"] == 150
    assert groq_q["remaining_pct"] == 15.0
    assert groq_q["status"] == "low"
    assert groq_q["reset_at_ms"] == 9_999_999_999_000

    gem_q = snap["quotas"]["gemini"]
    assert gem_q["source"] == "estimated"
    assert gem_q["requests_used"] == 1
    assert gem_q["requests_remaining"] == 999
    assert gem_q["status"] == "ready"
    assert isinstance(gem_q["reset_at_ms"], int)


@pytest.mark.asyncio
async def test_manager_privacy_google_only_falls_back_within_gemini_on_mid_stream_drop() -> None:
    class _MidStreamDropGeminiStub(_StubProvider):
        async def stream_turn(
            self,
            *,
            messages: list[Message],
            system_prompt: str,
            model: str,
            tools: list[ToolDefinition],
            options: GenerationOptions | None = None,
        ) -> AsyncIterator[StreamEvent]:
            self.calls.append({"model": model, "messages": messages})
            if model == "gemini-3.5-flash-lite":
                yield TextDeltaEvent(delta="Evening, Boss. Here is the digest:\n")
                raise ProviderError(
                    code=ErrorCode.NETWORK,
                    message="peer closed connection without sending complete message body",
                    provider="gemini",
                    retryable=True,
                )
            yield TextDeltaEvent(delta="Complete email digest.")
            yield TurnCompleteEvent(usage=Usage(prompt_tokens=20, completion_tokens=10))

    gemini_stub = _MidStreamDropGeminiStub(
        "gemini",
        "Google Gemini",
        [
            ModelSpec(id="gemini-3.5-flash-lite", omit_sampling_params=True),
            ModelSpec(id="gemini-4-hydrogen", omit_sampling_params=True),
            ModelSpec(id="gemini-3.8-flash", omit_sampling_params=True),
        ],
    )
    groq_stub = _StubProvider(
        "groq",
        "Groq Cloud",
        [ModelSpec(id="openai/gpt-oss-120b")],
    )
    manager = ProviderManager(
        providers={"groq": groq_stub, "gemini": gemini_stub},
        secret_store=_make_secret_store({"groq_api_key": "gsk_x", "gemini_api_key": "AIza_x"}),
        active_provider="groq",
        routing_mode=RoutingMode.AUTO,
    )

    decision = await manager.decide_route("summarize my emails for the past week")
    assert decision.reason == "privacy_google_only"
    assert decision.provider_id == "gemini"
    assert decision.model == "gemini-3.5-flash-lite"

    user_msg = _make_message(Role.USER, "summarize my emails for the past week", seq=1)
    chunks = [
        env
        async for env in manager.stream_with_fallback(
            messages=[user_msg],
            current_turn_message=user_msg,
            system_prompt="Sys",
            tools=[],
            route=decision,
            allow_history_on_fallback=True,
        )
    ]

    # Must stay strictly on Google Gemini (never call Groq) and prefer flash fallback first.
    assert groq_stub.calls == []
    assert [c["model"] for c in gemini_stub.calls] == [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]
    fallback_chunks = [c for c in chunks if c.fallback_used]
    assert len(fallback_chunks) == 2
    assert fallback_chunks[0].model == "gemini-3.8-flash"
    assert fallback_chunks[0].stream_reset is True
    assert isinstance(fallback_chunks[0].event, TextDeltaEvent)
    assert fallback_chunks[0].event.delta == "Complete email digest."
