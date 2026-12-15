"""Unit tests for the local Ollama AI provider adapter."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from champo.core.errors import ErrorCode, ProviderError
from champo.core.models import (
    GenerationOptions,
    Message,
    Role,
    TextDeltaEvent,
    ToolCallEvent,
    ToolDefinition,
    TurnCompleteEvent,
)
from champo.providers.manager import ProviderManager
from champo.providers.ollama_provider import OllamaProvider
from champo.security.secrets import SecretStore


def _make_user_message(content: str, seq: int = 1) -> Message:
    return Message(
        id=f"msg_{seq}",
        session_id="sess_01",
        seq=seq,
        role=Role.USER,
        content=content,
        created_at_ms=1_797_125_000_000 + seq,
    )


async def test_ollama_stream_text_and_usage() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/chat"
        captured["body"] = json.loads(request.content.decode("utf-8"))
        lines = [
            json.dumps(
                {
                    "model": "qwen3:8b",
                    "message": {"role": "assistant", "content": "Hello "},
                    "done": False,
                }
            ),
            json.dumps(
                {
                    "model": "qwen3:8b",
                    "message": {"role": "assistant", "content": "world!"},
                    "done": False,
                }
            ),
            json.dumps(
                {
                    "model": "qwen3:8b",
                    "message": {"role": "assistant", "content": ""},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 42,
                    "eval_count": 17,
                }
            ),
        ]
        return httpx.Response(200, content=("\n".join(lines) + "\n").encode("utf-8"))

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://127.0.0.1:11434",
    )
    provider = OllamaProvider(http_client=client)

    events = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_user_message("Say hello")],
            system_prompt="Be concise.",
            model="qwen3:8b",
            tools=[],
            options=GenerationOptions(temperature=0.3),
        )
    ]

    assert captured["body"]["model"] == "qwen3:8b"
    assert captured["body"]["stream"] is True
    assert captured["body"]["messages"][0] == {
        "role": "system",
        "content": "/no_think\nBe concise.",
    }
    assert captured["body"]["messages"][1] == {"role": "user", "content": "Say hello"}
    assert captured["body"]["options"]["temperature"] == pytest.approx(0.3)

    text_deltas = [e.delta for e in events if isinstance(e, TextDeltaEvent)]
    assert "".join(text_deltas) == "Hello world!"

    complete = [e for e in events if isinstance(e, TurnCompleteEvent)]
    assert len(complete) == 1
    assert complete[0].finish_reason == "stop"
    assert complete[0].usage.prompt_tokens == 42
    assert complete[0].usage.completion_tokens == 17

    await provider.close()


async def test_ollama_stream_tool_calls_synthesizes_unique_ids() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode("utf-8"))
        lines = [
            json.dumps(
                {
                    "model": "qwen3:8b",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "get_current_time",
                                    "arguments": {"tz": "UTC"},
                                }
                            },
                            {
                                "function": {
                                    "name": "search_notes",
                                    "arguments": {"query": "hyprland"},
                                }
                            },
                        ],
                    },
                    "done": False,
                }
            ),
            json.dumps(
                {
                    "model": "qwen3:8b",
                    "message": {"role": "assistant", "content": ""},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 100,
                    "eval_count": 25,
                }
            ),
        ]
        return httpx.Response(200, content=("\n".join(lines) + "\n").encode("utf-8"))

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://127.0.0.1:11434",
    )
    provider = OllamaProvider(http_client=client)
    tools = [
        ToolDefinition(
            name="get_current_time",
            description="Get time",
            parameters_schema={"type": "object", "properties": {"tz": {"type": "string"}}},
        )
    ]

    events = [
        ev
        async for ev in provider.stream_turn(
            messages=[_make_user_message("What time is it?")],
            system_prompt="",
            model="qwen3:8b",
            tools=tools,
        )
    ]

    assert len(captured["body"]["tools"]) == 1
    assert captured["body"]["tools"][0]["function"]["name"] == "get_current_time"

    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert len(tool_events) == 2
    assert tool_events[0].tool_call.name == "get_current_time"
    assert tool_events[0].tool_call.arguments == {"tz": "UTC"}
    assert tool_events[1].tool_call.name == "search_notes"
    assert tool_events[1].tool_call.arguments == {"query": "hyprland"}
    assert tool_events[0].tool_call.id != ""
    assert tool_events[0].tool_call.id != tool_events[1].tool_call.id

    complete = [e for e in events if isinstance(e, TurnCompleteEvent)]
    assert len(complete) == 1
    assert complete[0].finish_reason == "tool_calls"

    await provider.close()


async def test_ollama_is_reachable_and_refresh_models() -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/tags"
        return httpx.Response(
            200,
            json={"models": [{"name": "qwen3:8b"}, {"name": "mistral-nemo:latest"}]},
        )

    client_ok = httpx.AsyncClient(
        transport=httpx.MockTransport(ok_handler),
        base_url="http://127.0.0.1:11434",
    )
    provider_ok = OllamaProvider(http_client=client_ok)
    assert await provider_ok.is_reachable() is True

    refreshed = await provider_ok.refresh_models()
    assert refreshed == ["qwen3:8b", "mistral-nemo:latest"]
    assert provider_ok.available_models() == ["qwen3:8b", "mistral-nemo:latest"]
    await provider_ok.close()

    def down_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    client_down = httpx.AsyncClient(
        transport=httpx.MockTransport(down_handler),
        base_url="http://127.0.0.1:11434",
    )
    provider_down = OllamaProvider(http_client=client_down)
    assert await provider_down.is_reachable() is False
    # Default models remain intact when unreachable
    assert "qwen3:8b" in provider_down.available_models()
    await provider_down.close()


async def test_ollama_normalizes_connection_and_http_errors_as_retryable() -> None:
    def conn_err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    client_conn = httpx.AsyncClient(
        transport=httpx.MockTransport(conn_err_handler),
        base_url="http://127.0.0.1:11434",
    )
    provider_conn = OllamaProvider(http_client=client_conn)

    with pytest.raises(ProviderError) as exc_info:
        async for _ in provider_conn.stream_turn(
            messages=[_make_user_message("hi")],
            system_prompt="",
            model="qwen3:8b",
            tools=[],
        ):
            pass

    assert exc_info.value.provider == "ollama"
    assert exc_info.value.retryable is True
    assert exc_info.value.code == ErrorCode.NETWORK
    await provider_conn.close()

    def http_err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="model loading failed")

    client_http = httpx.AsyncClient(
        transport=httpx.MockTransport(http_err_handler),
        base_url="http://127.0.0.1:11434",
    )
    provider_http = OllamaProvider(http_client=client_http)

    with pytest.raises(ProviderError) as exc_info_http:
        async for _ in provider_http.stream_turn(
            messages=[_make_user_message("hi")],
            system_prompt="",
            model="qwen3:8b",
            tools=[],
        ):
            pass

    assert exc_info_http.value.provider == "ollama"
    assert exc_info_http.value.retryable is True
    assert exc_info_http.value.status_code == 503
    await provider_http.close()


async def test_provider_manager_catalog_reports_ollama_reachability_as_has_key() -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]})

    ollama = OllamaProvider(
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(ok_handler),
            base_url="http://127.0.0.1:11434",
        )
    )
    secret_store = SecretStore(keyring_get=lambda _s, _u: None, env={})
    manager = ProviderManager(
        providers={"ollama": ollama},
        secret_store=secret_store,
        active_provider="ollama",
    )

    snapshot = await manager.provider_catalog_snapshot()
    assert len(snapshot) == 1
    assert snapshot[0]["id"] == "ollama"
    assert snapshot[0]["has_key"] is True
    await manager.close()
