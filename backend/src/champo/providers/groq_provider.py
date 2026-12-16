"""Groq AI provider adapter using the official AsyncGroq SDK."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Callable
from typing import Any
from uuid import uuid4

import groq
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
from champo.providers.quota import parse_rate_limit_headers
from champo.security.secrets import SecretStore

GROQ_DEFAULT_MODEL = "openai/gpt-oss-120b"

_GROQ_MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(id="openai/gpt-oss-20b", supported_thinking_levels=(), omit_sampling_params=False),
    ModelSpec(id="openai/gpt-oss-120b", supported_thinking_levels=(), omit_sampling_params=False),
    ModelSpec(id="qwen/qwen3.8-27b", supported_thinking_levels=(), omit_sampling_params=False),
)


class GroqProvider(BaseAIProvider):
    """Groq adapter backed by ``groq.AsyncGroq``."""

    provider_id: str = "groq"
    label: str = "Groq"
    default_model: str = GROQ_DEFAULT_MODEL
    capabilities: ProviderCapabilities = ProviderCapabilities(
        streaming=True,
        tool_calling=True,
        vision=False,
        max_context_tokens=128_000,
    )

    def __init__(
        self,
        secret_store: SecretStore | None = None,
        *,
        api_key: str | None = None,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._api_key = api_key
        self._client_factory: Callable[[str], Any] = (
            client_factory
            if client_factory is not None
            else (lambda key: groq.AsyncGroq(api_key=key, max_retries=0))
        )
        self._client: Any | None = None
        self._client_key: str | None = None
        self.last_rate_limit: dict[str, Any] | None = None

    def model_specs(self) -> list[ModelSpec]:
        return list(_GROQ_MODEL_SPECS)

    async def _resolve_api_key(self) -> str:
        key: str | None = self._api_key
        if not key and self._secret_store is not None:
            key = await self._secret_store.get_key(self.provider_id)
        if not key or not key.strip():
            raise ProviderError(
                code=ErrorCode.AUTH,
                message="Missing Groq API key. Configure keyring or CHAMPO_GROQ_API_KEY.",
                provider=self.provider_id,
                retryable=False,
            )
        return key.strip()

    async def _get_client(self) -> Any:
        key = await self._resolve_api_key()
        if self._client is not None and self._client_key == key:
            return self._client
        if self._client is not None:
            await self.close()
        self._client = self._client_factory(key)
        self._client_key = key
        return self._client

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
                    "content": msg.content if msg.content or not msg.tool_calls else None,
                }
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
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
                    payload.append(
                        {
                            "role": "tool",
                            "tool_call_id": "",
                            "name": "",
                            "content": msg.content,
                        }
                    )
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

        if isinstance(exc, (groq.AuthenticationError, groq.PermissionDeniedError)):
            status = getattr(exc, "status_code", 401)
            return ProviderError(
                code=ErrorCode.AUTH,
                message=str(exc) or "Groq authentication failed.",
                provider=self.provider_id,
                retryable=False,
                status_code=status if isinstance(status, int) else 401,
            )

        if isinstance(exc, groq.RateLimitError):
            status = getattr(exc, "status_code", 429)
            return ProviderError(
                code=ErrorCode.RATE_LIMIT,
                message=str(exc) or "Groq rate limit reached.",
                provider=self.provider_id,
                retryable=True,
                status_code=status if isinstance(status, int) else 429,
            )

        if isinstance(exc, (groq.BadRequestError, groq.UnprocessableEntityError)):
            status = getattr(exc, "status_code", 400)
            msg = str(exc) or "Groq bad request."
            lower = msg.lower()
            retryable = False
            if "context" in lower and any(
                tok in lower for tok in ("length", "token", "limit", "exceed", "too long")
            ):
                code = ErrorCode.CONTEXT_LENGTH
            elif any(
                tok in lower
                for tok in (
                    "tool_use_failed",
                    "tool call validation failed",
                    "attempted to call tool",
                    "failed to call a function",
                )
            ):
                # Transient model tool-call generation glitch (e.g. leaked <|channel|> tokens):
                # mark retryable so ProviderManager seamlessly falls back to another provider.
                code = ErrorCode.TOOL_SCHEMA
                retryable = True
            elif any(tok in lower for tok in ("tool schema", "function schema")):
                code = ErrorCode.TOOL_SCHEMA
            else:
                code = ErrorCode.BAD_REQUEST
            return ProviderError(
                code=code,
                message=msg,
                provider=self.provider_id,
                retryable=retryable,
                status_code=status if isinstance(status, int) else 400,
            )

        if isinstance(exc, (groq.APITimeoutError, TimeoutError, httpx.TimeoutException)):
            return ProviderError(
                code=ErrorCode.TIMEOUT,
                message=str(exc) or "Groq request timed out.",
                provider=self.provider_id,
                retryable=True,
            )

        if isinstance(
            exc,
            (groq.APIConnectionError, ConnectionError, httpx.TransportError, httpx.StreamError),
        ):
            return ProviderError(
                code=ErrorCode.NETWORK,
                message=str(exc) or "Groq network connection error.",
                provider=self.provider_id,
                retryable=True,
            )

        if isinstance(exc, groq.InternalServerError):
            status = getattr(exc, "status_code", 500)
            return ProviderError(
                code=ErrorCode.NETWORK,
                message=str(exc) or "Groq upstream server error.",
                provider=self.provider_id,
                retryable=True,
                status_code=status if isinstance(status, int) else 500,
            )

        if isinstance(exc, groq.APIStatusError):
            status = getattr(exc, "status_code", None)
            if status in (401, 403):
                code = ErrorCode.AUTH
                retryable = False
            elif status == 429:
                code = ErrorCode.RATE_LIMIT
                retryable = True
            elif isinstance(status, int) and status >= 500:
                code = ErrorCode.NETWORK
                retryable = True
            elif status in (400, 422):
                code = ErrorCode.BAD_REQUEST
                retryable = False
            else:
                code = ErrorCode.UNKNOWN
                retryable = False
            return ProviderError(
                code=code,
                message=str(exc) or "Groq API status error.",
                provider=self.provider_id,
                retryable=retryable,
                status_code=status if isinstance(status, int) else None,
            )

        return ProviderError(
            code=ErrorCode.UNKNOWN,
            message=str(exc) or "Unexpected Groq provider error.",
            provider=self.provider_id,
            retryable=False,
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
        client = await self._get_client()

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": self._serialize_messages(messages, system_prompt),
            "stream": True,
        }
        if tools:
            kwargs["tools"] = self._serialize_tools(tools)
        if options is not None and options.temperature is not None:
            kwargs["temperature"] = options.temperature

        pending_tool_calls: dict[int, dict[str, str]] = {}
        raw_finish_reason: str | None = None
        usage = Usage()

        try:
            stream = await client.chat.completions.create(**kwargs)
            resp = getattr(stream, "response", None)
            if resp is not None:
                parsed_rl = parse_rate_limit_headers(getattr(resp, "headers", None))
                if parsed_rl is not None:
                    self.last_rate_limit = parsed_rl
            async for chunk in stream:
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is None:
                    x_groq = getattr(chunk, "x_groq", None)
                    if x_groq is not None:
                        chunk_usage = getattr(x_groq, "usage", None)
                if chunk_usage is not None:
                    prompt_tokens = getattr(chunk_usage, "prompt_tokens", None)
                    completion_tokens = getattr(chunk_usage, "completion_tokens", None)
                    usage = Usage(
                        prompt_tokens=int(prompt_tokens or 0),
                        completion_tokens=int(completion_tokens or 0),
                    )

                choices = getattr(chunk, "choices", None) or []
                for choice in choices:
                    delta = getattr(choice, "delta", None)
                    if delta is not None:
                        content = getattr(delta, "content", None)
                        if content:
                            yield TextDeltaEvent(delta=content)

                        delta_tool_calls = getattr(delta, "tool_calls", None) or []
                        for tc_delta in delta_tool_calls:
                            idx = int(getattr(tc_delta, "index", 0) or 0)
                            buf = pending_tool_calls.setdefault(
                                idx, {"id": "", "name": "", "arguments": ""}
                            )
                            tc_id = getattr(tc_delta, "id", None)
                            if tc_id:
                                buf["id"] = str(tc_id)
                            fn = getattr(tc_delta, "function", None)
                            if fn is not None:
                                fn_name = getattr(fn, "name", None)
                                if fn_name:
                                    buf["name"] += str(fn_name)
                                fn_args = getattr(fn, "arguments", None)
                                if fn_args:
                                    buf["arguments"] += str(fn_args)

                    finish = getattr(choice, "finish_reason", None)
                    if finish:
                        raw_finish_reason = str(finish)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise self._normalize_error(exc) from exc

        for idx in sorted(pending_tool_calls):
            buf = pending_tool_calls[idx]
            raw_args = buf["arguments"].strip()
            if not raw_args:
                parsed_args: dict[str, Any] = {}
            else:
                try:
                    loaded = json.loads(raw_args)
                except json.JSONDecodeError as exc:
                    raise ProviderError(
                        code=ErrorCode.TOOL_SCHEMA,
                        message=f"Groq emitted invalid JSON arguments for tool '{buf['name']}'.",
                        provider=self.provider_id,
                        retryable=False,
                    ) from exc
                if not isinstance(loaded, dict):
                    raise ProviderError(
                        code=ErrorCode.TOOL_SCHEMA,
                        message=f"Groq tool '{buf['name']}' arguments must be a JSON object.",
                        provider=self.provider_id,
                        retryable=False,
                    )
                parsed_args = loaded

            call_id = buf["id"] or f"groq_call_{uuid4().hex[:12]}"
            yield ToolCallEvent(
                tool_call=ToolCall(id=call_id, name=buf["name"], arguments=parsed_args)
            )

        finish_reason: FinishReason
        if pending_tool_calls or raw_finish_reason == "tool_calls":
            finish_reason = "tool_calls"
        elif raw_finish_reason == "length":
            finish_reason = "length"
        else:
            finish_reason = "stop"

        yield TurnCompleteEvent(finish_reason=finish_reason, usage=usage)

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._client_key = None
        if client is None:
            return
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            result = close_fn()
            if inspect.isawaitable(result):
                await result
