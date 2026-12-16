"""OpenAI-compatible SSE providers for OpenRouter, NVIDIA NIM, and Cloudflare Workers AI."""

from __future__ import annotations

import asyncio
import json
import os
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
from champo.providers.quota import parse_rate_limit_headers
from champo.security.secrets import SecretStore

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "openrouter/free"
_OPENROUTER_MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(id="openrouter/free", supported_thinking_levels=(), omit_sampling_params=False),
    ModelSpec(
        id="meta-llama/llama-3.3-70b-instruct:free",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
    ModelSpec(
        id="deepseek/deepseek-r1-0528:free",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
    ModelSpec(id="openrouter/auto", supported_thinking_levels=(), omit_sampling_params=False),
)

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
_NVIDIA_MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="nvidia/nemotron-3.5-lightning-30b-a3b",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
    ModelSpec(
        id="nvidia/nemotron-3.5-super-vl-120b-a12b",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
    ModelSpec(
        id="nvidia/nemotron-3.5-bolt-e4b",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
)

CLOUDFLARE_DEFAULT_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
_CLOUDFLARE_MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
    ModelSpec(
        id="@cf/meta/llama-3.1-8b-instruct-fast",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
    ModelSpec(
        id="@cf/qwen/qwen2.5-coder-32b-instruct",
        supported_thinking_levels=(),
        omit_sampling_params=False,
    ),
)


class OpenAICompatibleProvider(BaseAIProvider):
    """Shared async SSE adapter for OpenAI ``/chat/completions``-compatible APIs."""

    provider_id: str = "openai_compat"
    label: str = "OpenAI Compatible"
    default_model: str = ""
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
        base_url: str,
        default_model: str,
        specs: Sequence[ModelSpec],
        api_key: str | None = None,
        extra_headers: dict[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        first_content_timeout_sec: float = 12.0,
    ) -> None:
        self._secret_store = secret_store
        self._base_url = base_url.rstrip("/")
        self.default_model = default_model
        self._first_content_timeout_sec = max(0.0, float(first_content_timeout_sec))
        initial_specs = list(specs)
        if not any(s.id == default_model for s in initial_specs):
            initial_specs.insert(
                0,
                ModelSpec(
                    id=default_model,
                    supported_thinking_levels=(),
                    omit_sampling_params=False,
                ),
            )
        self._specs: list[ModelSpec] = initial_specs
        self._api_key = api_key
        self._extra_headers = dict(extra_headers or {})
        self._client: httpx.AsyncClient | None = http_client
        self._owns_client: bool = http_client is None
        self.last_rate_limit: dict[str, Any] | None = None

    def model_specs(self) -> list[ModelSpec]:
        return list(self._specs)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
            )
            self._owns_client = True
        return self._client

    def _chat_completions_url(self) -> str:
        return f"{self._base_url}/chat/completions"

    async def _resolve_api_key(self) -> str:
        key: str | None = self._api_key
        if not key and self._secret_store is not None:
            key = await self._secret_store.get_key(self.provider_id)
        if not key or not key.strip():
            env_name = f"CHAMPO_{self.provider_id.upper()}_API_KEY"
            raise ProviderError(
                code=ErrorCode.AUTH,
                message=(
                    f"Missing {self.label} API key. Configure keyring or {env_name}."
                ),
                provider=self.provider_id,
                retryable=False,
            )
        return key.strip()

    async def is_ready(self) -> bool:
        """Return True if this provider has all credentials/config required to serve turns."""
        if self._api_key and self._api_key.strip():
            return True
        if self._secret_store is not None:
            return await self._secret_store.has_key(self.provider_id)
        return False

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
                    "content": msg.content or "",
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

    def _extra_body(
        self, model: str, options: GenerationOptions | None
    ) -> dict[str, Any]:
        return {}

    def _normalize_http_error(self, status: int, body: str) -> ProviderError:
        msg = body.strip() or f"{self.label} API error (HTTP {status})."
        lower = msg.lower()
        if status in (401, 403):
            return ProviderError(
                code=ErrorCode.AUTH,
                message=msg,
                provider=self.provider_id,
                retryable=False,
                status_code=status,
            )
        if status == 429:
            return ProviderError(
                code=ErrorCode.RATE_LIMIT,
                message=msg,
                provider=self.provider_id,
                retryable=True,
                status_code=status,
            )
        if status >= 500:
            return ProviderError(
                code=ErrorCode.NETWORK,
                message=msg,
                provider=self.provider_id,
                retryable=True,
                status_code=status,
            )
        if status in (400, 422):
            if "degraded" in lower and "cannot be invoked" in lower:
                return ProviderError(
                    code=ErrorCode.NETWORK,
                    message=msg,
                    provider=self.provider_id,
                    retryable=True,
                    status_code=status,
                )
            if "context" in lower and any(
                tok in lower for tok in ("length", "token", "limit", "exceed", "too long")
            ):
                code = ErrorCode.CONTEXT_LENGTH
            elif any(tok in lower for tok in ("tool", "function schema")):
                code = ErrorCode.TOOL_SCHEMA
            else:
                code = ErrorCode.BAD_REQUEST
            return ProviderError(
                code=code,
                message=msg,
                provider=self.provider_id,
                retryable=False,
                status_code=status,
            )
        return ProviderError(
            code=ErrorCode.UNKNOWN,
            message=msg,
            provider=self.provider_id,
            retryable=False,
            status_code=status,
        )

    def _normalize_error(self, exc: Exception) -> ProviderError:
        if isinstance(exc, ProviderError):
            return exc
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return ProviderError(
                code=ErrorCode.TIMEOUT,
                message=str(exc) or f"{self.label} request timed out.",
                provider=self.provider_id,
                retryable=True,
            )
        if isinstance(exc, (ConnectionError, httpx.TransportError, httpx.StreamError)):
            return ProviderError(
                code=ErrorCode.NETWORK,
                message=str(exc) or f"{self.label} network connection error.",
                provider=self.provider_id,
                retryable=True,
            )
        return ProviderError(
            code=ErrorCode.UNKNOWN,
            message=str(exc) or f"Unexpected {self.label} provider error.",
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
        api_key = await self._resolve_api_key()
        url = self._chat_completions_url()

        body: dict[str, Any] = {
            "model": model,
            "messages": self._serialize_messages(messages, system_prompt),
            "stream": True,
        }
        if tools and self.capabilities.tool_calling:
            body["tools"] = self._serialize_tools(tools)
        if options is not None and options.temperature is not None:
            body["temperature"] = options.temperature
        body.update(self._extra_body(model, options))

        headers: dict[str, str] = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **self._extra_headers,
        }

        pending_tool_calls: dict[int, dict[str, str]] = {}
        raw_finish_reason: str | None = None
        usage = Usage()
        client = self._get_client()
        got_output = False
        first_token_deadline = (
            time.monotonic() + self._first_content_timeout_sec
            if self._first_content_timeout_sec > 0
            else None
        )

        try:
            async with client.stream("POST", url, headers=headers, json=body) as resp:
                parsed_rl = parse_rate_limit_headers(resp.headers)
                if parsed_rl is not None:
                    self.last_rate_limit = parsed_rl
                if resp.status_code >= 400:
                    raw_body = (await resp.aread()).decode("utf-8", errors="replace")
                    raise self._normalize_http_error(resp.status_code, raw_body)

                lines_iter = resp.aiter_lines().__aiter__()
                while True:
                    if not got_output and first_token_deadline is not None:
                        remaining = first_token_deadline - time.monotonic()
                        if remaining <= 0:
                            raise ProviderError(
                                code=ErrorCode.TIMEOUT,
                                message=(
                                    f"{self.label} timed out after "
                                    f"{self._first_content_timeout_sec:.0f}s waiting for response."
                                ),
                                provider=self.provider_id,
                                retryable=True,
                            )
                        try:
                            raw_line = await asyncio.wait_for(
                                lines_iter.__anext__(), timeout=remaining
                            )
                        except StopAsyncIteration:
                            break
                        except TimeoutError as exc:
                            raise ProviderError(
                                code=ErrorCode.TIMEOUT,
                                message=(
                                    f"{self.label} timed out after "
                                    f"{self._first_content_timeout_sec:.0f}s waiting for response."
                                ),
                                provider=self.provider_id,
                                retryable=True,
                            ) from exc
                    else:
                        try:
                            raw_line = await lines_iter.__anext__()
                        except StopAsyncIteration:
                            break

                    line = raw_line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue

                    chunk_usage = chunk.get("usage")
                    if isinstance(chunk_usage, dict):
                        usage = Usage(
                            prompt_tokens=int(chunk_usage.get("prompt_tokens") or 0),
                            completion_tokens=int(chunk_usage.get("completion_tokens") or 0),
                        )

                    choices = chunk.get("choices") or []
                    if not isinstance(choices, list):
                        continue
                    for choice in choices:
                        if not isinstance(choice, dict):
                            continue
                        delta = choice.get("delta")
                        if isinstance(delta, dict):
                            content = delta.get("content")
                            if isinstance(content, str):
                                if content:
                                    got_output = True
                                    yield TextDeltaEvent(delta=content)
                            elif isinstance(content, (int, float)) and not isinstance(
                                content, bool
                            ):
                                # Cloudflare Workers AI occasionally serializes numeric tokens
                                # (e.g. "3" or "0") as JSON numbers in SSE delta.content.
                                got_output = True
                                yield TextDeltaEvent(delta=str(content))

                            delta_tool_calls = delta.get("tool_calls") or []
                            if isinstance(delta_tool_calls, list):
                                for tc_delta in delta_tool_calls:
                                    if not isinstance(tc_delta, dict):
                                        continue
                                    got_output = True
                                    idx = int(tc_delta.get("index") or 0)
                                    buf = pending_tool_calls.setdefault(
                                        idx, {"id": "", "name": "", "arguments": ""}
                                    )
                                    tc_id = tc_delta.get("id")
                                    if tc_id:
                                        buf["id"] = str(tc_id)
                                    fn = tc_delta.get("function")
                                    if isinstance(fn, dict):
                                        fn_name = fn.get("name")
                                        if fn_name:
                                            buf["name"] += str(fn_name)
                                        fn_args = fn.get("arguments")
                                        if fn_args is not None and fn_args != "":
                                            buf["arguments"] += str(fn_args)

                        finish = choice.get("finish_reason")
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
                        message=(
                            f"{self.label} emitted invalid JSON arguments for tool '{buf['name']}'."
                        ),
                        provider=self.provider_id,
                        retryable=False,
                    ) from exc
                if not isinstance(loaded, dict):
                    raise ProviderError(
                        code=ErrorCode.TOOL_SCHEMA,
                        message=(
                            f"{self.label} tool '{buf['name']}' arguments must be a JSON object."
                        ),
                        provider=self.provider_id,
                        retryable=False,
                    )
                parsed_args = loaded

            call_id = buf["id"] or f"{self.provider_id}_call_{uuid4().hex[:12]}"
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
        if client is not None and self._owns_client:
            await client.aclose()


class OpenRouterProvider(OpenAICompatibleProvider):
    """OpenRouter provider adapter using the OpenAI-compatible SSE endpoint."""

    provider_id: str = "openrouter"
    label: str = "OpenRouter"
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
        default_model: str = OPENROUTER_DEFAULT_MODEL,
        api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            secret_store=secret_store,
            base_url=OPENROUTER_BASE_URL,
            default_model=default_model,
            specs=_OPENROUTER_MODEL_SPECS,
            api_key=api_key,
            extra_headers={
                "HTTP-Referer": "https://github.com/champo",
                "X-Title": "CHAMPO",
            },
            http_client=http_client,
        )


class NvidiaProvider(OpenAICompatibleProvider):
    """NVIDIA NIM provider adapter (default: nvidia/nemotron-3.5-bolt-e4b)."""

    provider_id: str = "nvidia"
    label: str = "NVIDIA"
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
        default_model: str = NVIDIA_DEFAULT_MODEL,
        api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            secret_store=secret_store,
            base_url=NVIDIA_BASE_URL,
            default_model=default_model,
            specs=_NVIDIA_MODEL_SPECS,
            api_key=api_key,
            http_client=http_client,
        )

    def _extra_body(
        self, model: str, options: GenerationOptions | None
    ) -> dict[str, Any]:
        if model in (
            "nvidia/nemotron-3.5-bolt-e4b",
            "nvidia/nemotron-3.5-lightning-30b-a3b",
        ):
            return {
                "parallel_tool_calls": True,
                "chat_template_kwargs": {"enable_thinking": True},
            }
        return {}


class CloudflareProvider(OpenAICompatibleProvider):
    """Cloudflare Workers AI provider adapter (OpenAI-compatible /ai/v1 endpoint)."""

    provider_id: str = "cloudflare"
    label: str = "Cloudflare"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        streaming=True,
        tool_calling=False,
        vision=False,
        max_context_tokens=24_000,
    )

    def __init__(
        self,
        secret_store: SecretStore | None = None,
        *,
        account_id: str | None = None,
        default_model: str = CLOUDFLARE_DEFAULT_MODEL,
        api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._account_id = account_id.strip() if account_id else None
        super().__init__(
            secret_store=secret_store,
            base_url="https://api.cloudflare.com/client/v4",
            default_model=default_model,
            specs=_CLOUDFLARE_MODEL_SPECS,
            api_key=api_key,
            http_client=http_client,
        )

    def _resolve_account_id(self) -> str | None:
        if self._account_id:
            return self._account_id
        for var in ("CHAMPO_CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID"):
            val = os.environ.get(var, "").strip()
            if val:
                return val
        return None

    def _chat_completions_url(self) -> str:
        account_id = self._resolve_account_id()
        if not account_id:
            raise ProviderError(
                code=ErrorCode.AUTH,
                message=(
                    "Missing Cloudflare Account ID. Set CHAMPO_CLOUDFLARE_ACCOUNT_ID "
                    "or CLOUDFLARE_ACCOUNT_ID."
                ),
                provider=self.provider_id,
                retryable=False,
            )
        return (
            f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
            "/ai/v1/chat/completions"
        )

    async def _resolve_api_key(self) -> str:
        key: str | None = self._api_key
        if not key and self._secret_store is not None:
            key = await self._secret_store.get_key(self.provider_id)
        if not key:
            env_fallback = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
            key = env_fallback or None
        if not key or not key.strip():
            raise ProviderError(
                code=ErrorCode.AUTH,
                message=(
                    "Missing Cloudflare API key. Configure keyring, "
                    "CHAMPO_CLOUDFLARE_API_KEY, or CLOUDFLARE_API_TOKEN."
                ),
                provider=self.provider_id,
                retryable=False,
            )
        return key.strip()

    async def is_ready(self) -> bool:
        if not self._resolve_account_id():
            return False
        if self._api_key and self._api_key.strip():
            return True
        if self._secret_store is not None and await self._secret_store.has_key(self.provider_id):
            return True
        return bool(os.environ.get("CLOUDFLARE_API_TOKEN", "").strip())
