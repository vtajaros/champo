"""Local Ollama AI provider adapter using httpx async streaming over /api/chat."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import uuid4

import httpx

from champo.core.errors import ErrorCode, ProviderError
from champo.core.models import (
    FinishReason,
    GenerationOptions,
    Message,
    ModelSpec,
    Role,
    StreamEvent,
    TextDeltaEvent,
    ToolCall,
    ToolCallEvent,
    ToolDefinition,
    TurnCompleteEvent,
    Usage,
)
from champo.providers.base import BaseAIProvider, ProviderCapabilities

OLLAMA_DEFAULT_BASE_URL = "http://127.0.0.1:11434"
OLLAMA_DEFAULT_MODEL = "qwen3:4b"
_OLLAMA_DEFAULT_MODELS: tuple[str, ...] = (
    "qwen3:4b",
    "llama3.2:3b",
    "gemma3:4b",
    "qwen3:8b",
)


class OllamaProvider(BaseAIProvider):
    """Local Ollama provider speaking NDJSON over ``/api/chat`` and ``/api/tags``."""

    provider_id: str = "ollama"
    label: str = "Ollama"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        streaming=True,
        tool_calling=True,
        vision=False,
        max_context_tokens=32_768,
    )

    def __init__(
        self,
        *,
        base_url: str = OLLAMA_DEFAULT_BASE_URL,
        default_model: str = OLLAMA_DEFAULT_MODEL,
        models: Sequence[str] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self.default_model = default_model
        initial_models = list(models) if models is not None else list(_OLLAMA_DEFAULT_MODELS)
        if default_model not in initial_models:
            initial_models.insert(0, default_model)
        self._models: list[str] = initial_models
        self._client: httpx.AsyncClient | None = http_client
        self._injected_client: bool = http_client is not None
        self._start_lock = asyncio.Lock()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(connect=5.0, read=120.0, write=30.0, pool=5.0),
            )
        return self._client

    def model_specs(self) -> list[ModelSpec]:
        return [
            ModelSpec(id=m, supported_thinking_levels=(), omit_sampling_params=False)
            for m in self._models
        ]

    async def is_reachable(self) -> bool:
        """Probe local Ollama daemon via GET /api/tags with a 0.5s timeout."""
        try:
            resp = await self._get_client().get("/api/tags", timeout=0.5)
            return resp.status_code == 200
        except (httpx.HTTPError, OSError, TimeoutError):
            return False

    async def ensure_running(self, timeout_sec: float = 8.0) -> bool:
        """Auto-start local `ollama serve` on demand when targeting localhost."""
        if self._injected_client:
            return True
        if await self.is_reachable():
            return True
        if not (
            "127.0.0.1" in self._base_url
            or "localhost" in self._base_url
            or "[::1]" in self._base_url
        ):
            return False
        ollama_bin = shutil.which("ollama")
        if ollama_bin is None:
            return False

        async with self._start_lock:
            if await self.is_reachable():
                return True
            try:
                await asyncio.create_subprocess_exec(
                    ollama_bin,
                    "serve",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                return False

            deadline = time.monotonic() + timeout_sec
            while time.monotonic() < deadline:
                if await self.is_reachable():
                    return True
                await asyncio.sleep(0.25)
            return False

    async def refresh_models(self) -> list[str]:
        """Refresh installed model catalog from GET /api/tags when reachable."""
        try:
            resp = await self._get_client().get("/api/tags", timeout=2.0)
            if resp.status_code != 200:
                return list(self._models)
            payload = resp.json()
        except (httpx.HTTPError, OSError, TimeoutError, ValueError):
            return list(self._models)

        raw_models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(raw_models, list):
            return list(self._models)

        discovered: list[str] = []
        for entry in raw_models:
            if isinstance(entry, dict):
                name = entry.get("name")
                if isinstance(name, str) and name.strip() and name not in discovered:
                    discovered.append(name.strip())

        if discovered:
            self._models = discovered
        return list(self._models)

    def _serialize_messages(
        self, messages: list[Message], system_prompt: str
    ) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = []
        if system_prompt:
            payload.append({"role": "system", "content": system_prompt})

        for msg in messages:
            if msg.role is Role.SYSTEM:
                payload.append({"role": "system", "content": msg.content})
            elif msg.role is Role.USER:
                payload.append({"role": "user", "content": msg.rendered_user_text()})
            elif msg.role is Role.ASSISTANT:
                entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.content,
                }
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": tc.arguments,
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                payload.append(entry)
            elif msg.role is Role.TOOL:
                tr = msg.tool_result
                if tr is not None:
                    payload.append(
                        {
                            "role": "tool",
                            "tool_call_id": tr.call_id,
                            "name": tr.name,
                            "content": tr.content,
                        }
                    )
                else:
                    payload.append({"role": "tool", "content": msg.content})
        return payload

    def _serialize_tools(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters_schema,
                },
            }
            for tool in tools
        ]

    def _normalize_error(self, exc: Exception) -> ProviderError:
        if isinstance(exc, ProviderError):
            return exc
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            return ProviderError(
                code=ErrorCode.TIMEOUT,
                message=str(exc) or "Ollama request timed out.",
                provider=self.provider_id,
                retryable=True,
            )
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return ProviderError(
                code=ErrorCode.NETWORK,
                message=str(exc) or f"Ollama HTTP error {status}.",
                provider=self.provider_id,
                retryable=True,
                status_code=status,
            )
        if isinstance(exc, (httpx.HTTPError, ConnectionError, OSError)):
            return ProviderError(
                code=ErrorCode.NETWORK,
                message=str(exc) or "Unable to connect to local Ollama server.",
                provider=self.provider_id,
                retryable=True,
            )
        return ProviderError(
            code=ErrorCode.UNKNOWN,
            message=str(exc) or "Unexpected Ollama provider error.",
            provider=self.provider_id,
            retryable=True,
        )

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        system_prompt: str,
        model: str,
        tools: list[ToolDefinition],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[StreamEvent]:
        await self.ensure_running()
        client = self._get_client()
        serialized_msgs = self._serialize_messages(messages, system_prompt)
        if (
            "qwen3" in model.lower()
            and serialized_msgs
            and serialized_msgs[0].get("role") == "system"
        ):
            serialized_msgs[0]["content"] = "/no_think\n" + str(serialized_msgs[0]["content"])
        payload: dict[str, Any] = {
            "model": model,
            "messages": serialized_msgs,
            "stream": True,
            # Disable Qwen3 hidden thinking monologue by default for fast CPU responsiveness.
            "think": False,
        }
        if tools:
            payload["tools"] = self._serialize_tools(tools)
        if options is not None and options.temperature is not None:
            payload["options"] = {"temperature": options.temperature}

        emitted_tool_calls = False
        done_reason = ""
        usage = Usage()

        try:
            async with client.stream("POST", "/api/chat", json=payload) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace").strip()
                    raise ProviderError(
                        code=ErrorCode.NETWORK,
                        message=body or f"Ollama returned HTTP {response.status_code}.",
                        provider=self.provider_id,
                        retryable=True,
                        status_code=response.status_code,
                    )

                async for raw_line in response.aiter_lines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ProviderError(
                            code=ErrorCode.NETWORK,
                            message=f"Malformed NDJSON chunk from Ollama: {exc}",
                            provider=self.provider_id,
                            retryable=True,
                        ) from exc

                    if not isinstance(chunk, dict):
                        continue

                    if "error" in chunk and chunk["error"]:
                        raise ProviderError(
                            code=ErrorCode.NETWORK,
                            message=str(chunk["error"]),
                            provider=self.provider_id,
                            retryable=True,
                        )

                    message = chunk.get("message")
                    if isinstance(message, dict):
                        content = message.get("content")
                        if isinstance(content, str) and content:
                            yield TextDeltaEvent(delta=content)

                        raw_tool_calls = message.get("tool_calls")
                        if isinstance(raw_tool_calls, list):
                            for tc in raw_tool_calls:
                                if not isinstance(tc, dict):
                                    continue
                                fn = tc.get("function")
                                if not isinstance(fn, dict):
                                    continue
                                name = str(fn.get("name") or "").strip()
                                if not name:
                                    continue
                                raw_args = fn.get("arguments")
                                parsed_args: dict[str, Any]
                                if isinstance(raw_args, dict):
                                    parsed_args = raw_args
                                elif isinstance(raw_args, str) and raw_args.strip():
                                    try:
                                        loaded = json.loads(raw_args)
                                    except json.JSONDecodeError as exc:
                                        raise ProviderError(
                                            code=ErrorCode.TOOL_SCHEMA,
                                            message=(
                                                f"Ollama emitted invalid JSON arguments "
                                                f"for tool '{name}'."
                                            ),
                                            provider=self.provider_id,
                                            retryable=False,
                                        ) from exc
                                    parsed_args = loaded if isinstance(loaded, dict) else {}
                                else:
                                    parsed_args = {}

                                raw_id = tc.get("id")
                                call_id = (
                                    str(raw_id)
                                    if isinstance(raw_id, str) and raw_id.strip()
                                    else f"ollama_call_{uuid4().hex[:12]}"
                                )
                                emitted_tool_calls = True
                                yield ToolCallEvent(
                                    tool_call=ToolCall(
                                        id=call_id,
                                        name=name,
                                        arguments=parsed_args,
                                    )
                                )

                    if chunk.get("done"):
                        prompt_tokens = int(chunk.get("prompt_eval_count") or 0)
                        completion_tokens = int(chunk.get("eval_count") or 0)
                        usage = Usage(
                            prompt_tokens=prompt_tokens,
                            completion_tokens=completion_tokens,
                        )
                        raw_reason = chunk.get("done_reason")
                        if isinstance(raw_reason, str):
                            done_reason = raw_reason
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise self._normalize_error(exc) from exc

        finish_reason: FinishReason
        if emitted_tool_calls:
            finish_reason = "tool_calls"
        elif done_reason == "length":
            finish_reason = "length"
        else:
            finish_reason = "stop"

        yield TurnCompleteEvent(finish_reason=finish_reason, usage=usage)

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()
