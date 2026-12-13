"""Abstract base interface and capability metadata for AI provider adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass

from champo.core.models import (
    GenerationOptions,
    Message,
    ModelSpec,
    StreamEvent,
    ToolDefinition,
)


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declarative capability flags for an AI provider adapter."""

    streaming: bool = True
    tool_calling: bool = True
    vision: bool = False
    max_context_tokens: int = 128_000


class BaseAIProvider(ABC):
    """Provider-agnostic interface implemented by Groq, Gemini, and future adapters."""

    provider_id: str
    label: str
    default_model: str
    capabilities: ProviderCapabilities

    @abstractmethod
    def model_specs(self) -> list[ModelSpec]:
        """Return ordered catalog of supported model specifications."""

    def available_models(self) -> list[str]:
        """Return model identifiers derived from model_specs()."""
        return [spec.id for spec in self.model_specs()]

    def get_model_spec(self, model_id: str) -> ModelSpec | None:
        """Return the ModelSpec for model_id if present in the catalog, else None."""
        for spec in self.model_specs():
            if spec.id == model_id:
                return spec
        return None

    @abstractmethod
    def stream_turn(
        self,
        *,
        messages: list[Message],
        system_prompt: str,
        model: str,
        tools: list[ToolDefinition],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream normalized events for a single model turn."""

    @abstractmethod
    async def close(self) -> None:
        """Release any underlying HTTP/SDK resources."""
