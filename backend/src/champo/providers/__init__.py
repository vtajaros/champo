"""AI provider abstractions, concrete adapters, router, and manager."""

from champo.providers.base import BaseAIProvider, ProviderCapabilities
from champo.providers.gemini_provider import (
    GEMINI_DEFAULT_MODEL,
    GeminiProvider,
    sanitize_schema_for_gemini,
)
from champo.providers.groq_provider import GROQ_DEFAULT_MODEL, GroqProvider
from champo.providers.manager import (
    ContextTransferAction,
    ProviderManager,
    StreamChunkEnvelope,
    TransferDecision,
)
from champo.providers.router import ProviderRouter, RouteDecision

__all__ = [
    "BaseAIProvider",
    "ContextTransferAction",
    "GEMINI_DEFAULT_MODEL",
    "GROQ_DEFAULT_MODEL",
    "GeminiProvider",
    "GroqProvider",
    "ProviderCapabilities",
    "ProviderManager",
    "ProviderRouter",
    "RouteDecision",
    "StreamChunkEnvelope",
    "TransferDecision",
    "sanitize_schema_for_gemini",
]
