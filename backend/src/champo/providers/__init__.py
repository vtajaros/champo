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
from champo.providers.openai_compat_provider import (
    CLOUDFLARE_DEFAULT_MODEL,
    NVIDIA_DEFAULT_MODEL,
    OPENROUTER_DEFAULT_MODEL,
    CloudflareProvider,
    NvidiaProvider,
    OpenAICompatibleProvider,
    OpenRouterProvider,
)
from champo.providers.router import ProviderRouter, RouteDecision

__all__ = [
    "BaseAIProvider",
    "CLOUDFLARE_DEFAULT_MODEL",
    "CloudflareProvider",
    "ContextTransferAction",
    "GEMINI_DEFAULT_MODEL",
    "GROQ_DEFAULT_MODEL",
    "GeminiProvider",
    "GroqProvider",
    "NVIDIA_DEFAULT_MODEL",
    "NvidiaProvider",
    "OPENROUTER_DEFAULT_MODEL",
    "OpenAICompatibleProvider",
    "OpenRouterProvider",
    "ProviderCapabilities",
    "ProviderManager",
    "ProviderRouter",
    "RouteDecision",
    "StreamChunkEnvelope",
    "TransferDecision",
    "sanitize_schema_for_gemini",
]
