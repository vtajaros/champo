"""Shared pytest fixtures and reusable FakeAIProvider for CHAMPO tests."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from champo.core.models import (
    FinishReason,
    GenerationOptions,
    Message,
    ModelSpec,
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
from champo.security.secrets import SecretStore

_DEFAULT_GROQ_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(id="openai/gpt-oss-20b", supported_thinking_levels=(), omit_sampling_params=False),
    ModelSpec(id="openai/gpt-oss-120b", supported_thinking_levels=(), omit_sampling_params=False),
    ModelSpec(id="qwen/qwen3.8-27b", supported_thinking_levels=(), omit_sampling_params=False),
)

_DEFAULT_GEMINI_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="gemini-3.5-flash-lite",
        supported_thinking_levels=(
            ThinkingLevel.MINIMAL,
            ThinkingLevel.LOW,
            ThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH,
        ),
        omit_sampling_params=True,
    ),
    ModelSpec(
        id="gemini-4-hydrogen",
        supported_thinking_levels=(
            ThinkingLevel.LOW,
            ThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH,
        ),
        omit_sampling_params=True,
    ),
    ModelSpec(
        id="gemini-3.8-flash",
        supported_thinking_levels=(
            ThinkingLevel.LOW,
            ThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH,
        ),
        omit_sampling_params=True,
    ),
)


@dataclass(frozen=True)
class RecordedCall:
    """Snapshot of a single BaseAIProvider.stream_turn invocation."""

    messages: list[Message]
    system_prompt: str
    model: str
    tools: list[ToolDefinition]
    options: GenerationOptions | None


@dataclass
class ScriptedResponse:
    """Declarative script for a single FakeAIProvider.stream_turn call."""

    text_chunks: list[str] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    error: Exception | None = None
    error_after_deltas: int = 0
    chunk_delay_sec: float = 0.0
    usage: Usage = field(default_factory=lambda: Usage(prompt_tokens=12, completion_tokens=6))
    finish_reason: FinishReason | None = None
    provider_metadata: dict[str, Any] = field(default_factory=dict)
    events: list[StreamEvent | Exception] | None = None


class FakeAIProvider(BaseAIProvider):
    """Reusable deterministic BaseAIProvider double for unit and integration tests."""

    def __init__(
        self,
        provider_id: str = "groq",
        *,
        label: str | None = None,
        specs: list[ModelSpec] | None = None,
        responses: list[ScriptedResponse] | None = None,
    ) -> None:
        self.provider_id = provider_id
        if label is not None:
            self.label = label
        elif provider_id == "groq":
            self.label = "Groq"
        elif provider_id == "gemini":
            self.label = "Google Gemini"
        else:
            self.label = provider_id.title()

        if specs is not None:
            self._specs = list(specs)
        elif provider_id == "gemini":
            self._specs = list(_DEFAULT_GEMINI_SPECS)
        else:
            self._specs = list(_DEFAULT_GROQ_SPECS)

        self.default_model = self._specs[0].id
        self.capabilities = ProviderCapabilities(
            streaming=True,
            tool_calling=True,
            vision=(provider_id == "gemini"),
            max_context_tokens=1_000_000 if provider_id == "gemini" else 128_000,
        )
        self._responses: list[ScriptedResponse] = list(responses or [])
        self.calls: list[RecordedCall] = []
        self.closed = False

    def queue_response(self, response: ScriptedResponse) -> None:
        """Enqueue a scripted response to be consumed by a subsequent stream_turn call."""
        self._responses.append(response)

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
            RecordedCall(
                messages=[m.model_copy(deep=True) for m in messages],
                system_prompt=system_prompt,
                model=model,
                tools=[t.model_copy(deep=True) for t in tools],
                options=options.model_copy(deep=True) if options is not None else None,
            )
        )
        if not self._responses:
            raise RuntimeError(
                f"FakeAIProvider '{self.provider_id}' has no scripted response left "
                f"for call #{len(self.calls)}."
            )

        script = self._responses.pop(0)

        if script.events is not None:
            for item in script.events:
                if script.chunk_delay_sec > 0:
                    await asyncio.sleep(script.chunk_delay_sec)
                if isinstance(item, Exception):
                    raise item
                yield item
            return

        if script.error is not None and script.error_after_deltas <= 0:
            if script.chunk_delay_sec > 0:
                await asyncio.sleep(script.chunk_delay_sec)
            raise script.error

        for emitted_deltas, chunk in enumerate(script.text_chunks, start=1):
            if script.chunk_delay_sec > 0:
                await asyncio.sleep(script.chunk_delay_sec)
            yield TextDeltaEvent(delta=chunk)
            if script.error is not None and emitted_deltas >= script.error_after_deltas:
                if script.chunk_delay_sec > 0:
                    await asyncio.sleep(script.chunk_delay_sec)
                raise script.error

        if script.error is not None:
            raise script.error

        for tool_call in script.tool_calls:
            if script.chunk_delay_sec > 0:
                await asyncio.sleep(script.chunk_delay_sec)
            yield ToolCallEvent(tool_call=tool_call.model_copy(deep=True))

        resolved_finish: FinishReason = (
            script.finish_reason
            if script.finish_reason is not None
            else ("tool_calls" if script.tool_calls else "stop")
        )
        yield TurnCompleteEvent(
            finish_reason=resolved_finish,
            usage=script.usage.model_copy(deep=True),
            provider_metadata=copy.deepcopy(script.provider_metadata),
        )

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_secret_store() -> SecretStore:
    """In-memory SecretStore with non-empty fake keys for both groq and gemini."""
    keys = {
        "groq_api_key": "gsk_fake_groq_key_never_leak",
        "gemini_api_key": "AIza_fake_gemini_key_never_leak",
    }

    def _get(service: str, username: str) -> str | None:
        return keys.get(username)

    return SecretStore(keyring_get=_get, env={})
