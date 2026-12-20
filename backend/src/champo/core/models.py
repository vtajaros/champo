"""Core domain models and enums for CHAMPO."""

from __future__ import annotations

import copy
from enum import IntEnum, StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field


class AssistantState(StrEnum):
    """Authoritative backend finite state machine states."""

    IDLE = "IDLE"
    LISTENING = "LISTENING"
    PROCESSING = "PROCESSING"
    SPEAKING = "SPEAKING"
    EXECUTING = "EXECUTING"
    ERROR = "ERROR"


class Role(StrEnum):
    """Normalized conversation message roles."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class PermissionTier(IntEnum):
    """Three-tier defense-in-depth tool permission levels."""

    READ_ONLY = 0
    REVERSIBLE = 1
    DESTRUCTIVE = 2


class RoutingMode(StrEnum):
    """Provider routing strategy."""

    MANUAL = "manual"
    AUTO = "auto"


class ContextTransferPolicy(StrEnum):
    """Cross-provider conversation history policy."""

    ASK = "ask"
    ISOLATED = "isolated"
    CARRY_OVER = "carry_over"


class ThinkingLevel(StrEnum):
    """Reasoning depth option for models supporting thinking_level."""

    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def _filter_provider_metadata(
    metadata: dict[str, Any], provider_id: str
) -> dict[str, Any]:
    """Return a deep-copied dict retaining only the specified provider namespace."""
    own = metadata.get(provider_id)
    if own is None:
        return {}
    return {provider_id: copy.deepcopy(own)}


class ToolCall(BaseModel):
    """Normalized tool invocation emitted by an AI provider."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    """Normalized outcome of executing a tool call."""

    call_id: str
    name: str
    ok: bool
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    """Provider-agnostic conversation message with monotonic per-session ordering."""

    id: str
    session_id: str
    seq: int = 0
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_result: ToolResult | None = None
    provider: str | None = None
    model: str | None = None
    created_at_ms: int
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    provider_metadata: dict[str, Any] = Field(default_factory=dict)

    def rendered_user_text(self) -> str:
        """Return user text expanded with any pasted_text attachments for model input."""
        parts: list[str] = []
        base = self.content.strip()
        if base:
            parts.append(base)
        for att in self.attachments:
            if not isinstance(att, dict) or att.get("type") != "pasted_text":
                continue
            body = str(att.get("content") or "").strip()
            if not body:
                continue
            title = str(att.get("title") or "Pasted text").strip() or "Pasted text"
            line_count = att.get("line_count")
            header = (
                f"--- {title} ({line_count} lines) ---"
                if isinstance(line_count, int) and line_count > 0
                else f"--- {title} ---"
            )
            parts.append(f"{header}\n{body}\n--- End {title} ---")
        return "\n\n".join(parts)

    def image_attachments(self) -> list[dict[str, Any]]:
        """Return image attachment dicts attached to this message."""
        return [
            att
            for att in self.attachments
            if isinstance(att, dict) and att.get("type") == "image"
        ]

    def to_public_dict(self) -> dict[str, Any]:
        """Project this message to the public NDJSON v1 contract shape."""
        payload: dict[str, Any] = {
            "id": self.id,
            "seq": self.seq,
            "role": self.role.value,
            "content": self.content,
            "provider": self.provider,
            "model": self.model,
            "created_at_ms": self.created_at_ms,
        }
        if self.role is Role.USER and self.attachments:
            payload["attachments"] = copy.deepcopy(self.attachments)
        return payload

    def without_foreign_metadata(self, provider_id: str) -> Message:
        """Return a deep copy keeping only provider_id metadata on message and tool calls."""
        projected_calls = [
            tc.model_copy(
                update={
                    "arguments": copy.deepcopy(tc.arguments),
                    "provider_metadata": _filter_provider_metadata(
                        tc.provider_metadata, provider_id
                    ),
                },
                deep=False,
            )
            for tc in self.tool_calls
        ]
        projected_result = (
            self.tool_result.model_copy(deep=True) if self.tool_result is not None else None
        )
        return self.model_copy(
            update={
                "tool_calls": projected_calls,
                "tool_result": projected_result,
                "attachments": copy.deepcopy(self.attachments),
                "provider_metadata": _filter_provider_metadata(
                    self.provider_metadata, provider_id
                ),
            },
            deep=False,
        )


class Session(BaseModel):
    """Conversation session metadata."""

    id: str
    provider_scope: str | None = None
    summary: str = ""
    summary_through_seq: int = 0
    created_at_ms: int
    updated_at_ms: int


class Usage(BaseModel):
    """Token usage accounting for a single turn or session."""

    prompt_tokens: int = 0
    completion_tokens: int = 0


class GenerationOptions(BaseModel):
    """Optional provider generation parameters."""

    temperature: float | None = None
    thinking_level: ThinkingLevel | None = None


class ModelSpec(BaseModel):
    """Catalog metadata describing capabilities of a single model."""

    id: str
    supported_thinking_levels: tuple[ThinkingLevel, ...] = ()
    omit_sampling_params: bool = False


class ToolDefinition(BaseModel):
    """Provider-agnostic tool schema passed to LLM adapters."""

    name: str
    description: str
    parameters_schema: dict[str, Any]


FinishReason = Literal["stop", "tool_calls", "length", "cancelled"]


class TextDeltaEvent(BaseModel):
    """Streamed text token delta emitted by a provider."""

    kind: Literal["text_delta"] = "text_delta"
    delta: str


class ToolCallEvent(BaseModel):
    """Normalized tool call emitted during a provider stream."""

    kind: Literal["tool_call"] = "tool_call"
    tool_call: ToolCall


class TurnCompleteEvent(BaseModel):
    """Terminal stream event summarizing turn completion and token usage."""

    kind: Literal["turn_complete"] = "turn_complete"
    finish_reason: FinishReason = "stop"
    usage: Usage = Field(default_factory=Usage)
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


StreamEvent = Annotated[
    TextDeltaEvent | ToolCallEvent | TurnCompleteEvent,
    Field(discriminator="kind"),
]
