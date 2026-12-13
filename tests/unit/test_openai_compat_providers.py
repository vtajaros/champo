"""Unit tests for OpenRouter, NVIDIA, and Cloudflare providers + multi-provider load balancing."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from champo.core.errors import ErrorCode, ProviderError
from champo.core.models import (
    Message,
    ModelSpec,
    Role,
    RoutingMode,
    TextDeltaEvent,
    ToolCallEvent,
    ToolDefinition,
    TurnCompleteEvent,
    Usage,
)
from champo.providers.manager import ProviderManager
from champo.providers.openai_compat_provider import (
    CloudflareProvider,
    NvidiaProvider,
    OpenRouterProvider,
)
from champo.security.secrets import SecretStore


def _make_secret_store(keys: dict[str, str]) -> SecretStore:
    def _get(service: str, username: str) -> str | None:
        return keys.get(username)

    return SecretStore(keyring_get=_get, env={})


def _make_user_msg(content: str = "Hello") -> Message:
    return Message(
        id="msg_1",
        session_id="sess_1",
        seq=1,
        role=Role.USER,
        content=content,
        created_at_ms=1_797_125_000_000,
    )


def _sse_body(*events: dict[str, Any]) -> bytes:
    lines = [f"data: {json.dumps(ev)}\n\n" for ev in events]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_nvidia_provider_streams_text_and_sends_thinking_kwargs() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            content=_sse_body(
                {
                    "choices": [
                        {"delta": {"reasoning_content": "thinking..."}, "finish_reason": None}
                    ]
                },
                {"choices": [{"delta": {"content": "9.8 is "}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": "larger."}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 5}},
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = NvidiaProvider(api_key="nvapi-test", http_client=client)

    events = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_user_msg("Which number is larger, 9.11 or 9.8?")],
            system_prompt="Be concise.",
            model="nvidia/nemotron-3.5-bolt-e4b",
            tools=[],
        )
    ]
    await client.aclose()

    assert captured["url"] == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert captured["auth"] == "Bearer nvapi-test"
    assert captured["body"]["parallel_tool_calls"] is True
    assert captured["body"]["chat_template_kwargs"] == {"enable_thinking": True}

    text = "".join(ev.delta for ev in events if isinstance(ev, TextDeltaEvent))
    assert text == "9.8 is larger."
    complete = [ev for ev in events if isinstance(ev, TurnCompleteEvent)]
    assert len(complete) == 1
    assert complete[0].usage == Usage(prompt_tokens=12, completion_tokens=5)


@pytest.mark.asyncio
async def test_openrouter_provider_streams_tool_call() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["title"] = request.headers.get("x-title")
        return httpx.Response(
            200,
            content=_sse_body(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_or_1",
                                        "function": {"name": "get_time", "arguments": '{"tz":'},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {"arguments": '"UTC"}'},
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenRouterProvider(api_key="sk-or-test", http_client=client)
    tool = ToolDefinition(
        name="get_time",
        description="Get time",
        parameters_schema={"type": "object", "properties": {"tz": {"type": "string"}}},
    )

    events = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_user_msg("What time is it?")],
            system_prompt="",
            model="openrouter/free",
            tools=[tool],
        )
    ]
    await client.aclose()

    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["title"] == "CHAMPO"
    tool_events = [ev for ev in events if isinstance(ev, ToolCallEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].tool_call.id == "call_or_1"
    assert tool_events[0].tool_call.name == "get_time"
    assert tool_events[0].tool_call.arguments == {"tz": "UTC"}


@pytest.mark.asyncio
async def test_cloudflare_provider_requires_account_id_and_streams() -> None:
    store = _make_secret_store({"cloudflare_api_key": "cf-token"})
    unready = CloudflareProvider(secret_store=store, account_id=None)
    assert await unready.is_ready() is False

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            content=_sse_body(
                {
                    "choices": [
                        {"delta": {"content": "Hi from Workers AI!"}, "finish_reason": "stop"}
                    ]
                }
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ready = CloudflareProvider(
        secret_store=store,
        account_id="acc123",
        http_client=client,
    )
    assert await ready.is_ready() is True

    events = [
        ev
        async for ev in ready.stream_turn(
            messages=[_make_user_msg("Hi")],
            system_prompt="",
            model="@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            tools=[],
        )
    ]
    await client.aclose()

    assert (
        captured["url"]
        == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1/chat/completions"
    )
    assert "".join(ev.delta for ev in events if isinstance(ev, TextDeltaEvent)) == (
        "Hi from Workers AI!"
    )


@pytest.mark.asyncio
async def test_cloudflare_provider_preserves_numeric_delta_content() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse_body(
                {
                    "choices": [
                        {"delta": {"content": "There are typically "}, "finish_reason": None}
                    ]
                },
                {"choices": [{"delta": {"content": 3}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": " holes, or "}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": 0}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": " if sealed ("}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": 3.5}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": True}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": ")."}, "finish_reason": "stop"}]},
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = CloudflareProvider(api_key="cf-token", account_id="acc123", http_client=client)

    events = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_user_msg("how many holes in a polo")],
            system_prompt="",
            model="@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            tools=[],
        )
    ]
    await client.aclose()

    assert "".join(ev.delta for ev in events if isinstance(ev, TextDeltaEvent)) == (
        "There are typically 3 holes, or 0 if sealed (3.5)."
    )


@pytest.mark.asyncio
async def test_openrouter_times_out_when_stalled_without_content() -> None:
    import asyncio

    class _SlowReasoningStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(10):
                yield b": OPENROUTER PROCESSING\n\n"
                await asyncio.sleep(0.05)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=_SlowReasoningStream(),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenRouterProvider(api_key="sk-or-test", http_client=client)
    provider._first_content_timeout_sec = 0.08

    with pytest.raises(ProviderError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[_make_user_msg("Marunong ka ba mag-Tagalog?")],
            system_prompt="",
            model="openrouter/free",
            tools=[],
        ):
            pass
    await client.aclose()

    assert exc_info.value.code is ErrorCode.TIMEOUT
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_openai_compat_rate_limit_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limit exceeded")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenRouterProvider(api_key="sk-or-test", http_client=client)

    with pytest.raises(ProviderError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[_make_user_msg("Hi")],
            system_prompt="",
            model="openrouter/free",
            tools=[],
        ):
            pass
    await client.aclose()

    assert exc_info.value.code is ErrorCode.RATE_LIMIT
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_nvidia_degraded_function_400_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            text='{"status":400,"detail":"Function id X: DEGRADED function cannot be invoked"}',
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = NvidiaProvider(api_key="nvapi-test", http_client=client)

    with pytest.raises(ProviderError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[_make_user_msg("Hi")],
            system_prompt="",
            model="nvidia/nemotron-3.5-bolt-e4b",
            tools=[],
        ):
            pass
    await client.aclose()

    assert exc_info.value.code is ErrorCode.NETWORK
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_provider_manager_round_robins_across_all_ready_providers() -> None:
    store = _make_secret_store(
        {
            "openrouter_api_key": "sk-or-test",
            "nvidia_api_key": "nvapi-test",
            "cloudflare_api_key": "cf-token",
        }
    )
    openrouter = OpenRouterProvider(secret_store=store)
    nvidia = NvidiaProvider(secret_store=store)
    cloudflare_ready = CloudflareProvider(secret_store=store, account_id="acc123")
    cloudflare_unready = CloudflareProvider(secret_store=store, account_id=None)

    manager = ProviderManager(
        providers={
            "openrouter": openrouter,
            "nvidia": nvidia,
            "cloudflare": cloudflare_ready,
        },
        secret_store=store,
        active_provider="openrouter",
        routing_mode=RoutingMode.AUTO,
    )

    picked = []
    for _ in range(6):
        decision = await manager.decide_route("What is 2+2?")
        picked.append(decision.provider_id)

    assert picked == [
        "openrouter",
        "nvidia",
        "cloudflare",
        "openrouter",
        "nvidia",
        "cloudflare",
    ]

    # When Cloudflare has no account_id, it is skipped from balancing.
    manager_no_cf = ProviderManager(
        providers={
            "openrouter": openrouter,
            "nvidia": nvidia,
            "cloudflare": cloudflare_unready,
        },
        secret_store=store,
        active_provider="openrouter",
        routing_mode=RoutingMode.AUTO,
    )
    picked_no_cf = [
        (await manager_no_cf.decide_route("Hi")).provider_id for _ in range(4)
    ]
    assert picked_no_cf == ["openrouter", "nvidia", "openrouter", "nvidia"]
    # Verify ModelSpec catalog is exposed in snapshot
    snapshot = await manager_no_cf.provider_catalog_snapshot()
    by_id = {entry["id"]: entry for entry in snapshot}
    assert by_id["openrouter"]["has_key"] is True
    assert by_id["nvidia"]["has_key"] is True
    assert by_id["cloudflare"]["has_key"] is False
    assert isinstance(nvidia.model_specs()[0], ModelSpec)
