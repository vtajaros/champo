"""ProviderManager orchestrating selection, context isolation, fallback, and usage."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from champo.core.errors import ChampoError, ErrorCode, ProviderError
from champo.core.models import (
    ContextTransferPolicy,
    GenerationOptions,
    Message,
    RoutingMode,
    StreamEvent,
    TextDeltaEvent,
    ThinkingLevel,
    ToolCallEvent,
    ToolDefinition,
    TurnCompleteEvent,
    Usage,
)
from champo.providers.base import BaseAIProvider
from champo.providers.quota import get_quota_baseline, next_daily_reset_ms
from champo.providers.router import ProviderRouter, RouteDecision
from champo.security.secrets import SecretStore

ContextTransferAction = Literal["proceed_carry", "proceed_isolated", "ask_user"]
TransferDecision = Literal["carry_over", "isolated"]


@runtime_checkable
class _ReachableProvider(Protocol):
    """Optional reachability probe interface for keyless local providers like Ollama."""

    async def is_reachable(self) -> bool: ...


@runtime_checkable
class _ReadyProvider(Protocol):
    """Optional readiness probe for providers requiring extra config (e.g. account_id)."""

    async def is_ready(self) -> bool: ...


@dataclass(frozen=True)
class StreamChunkEnvelope:
    """Provider-annotated stream event yielded by ProviderManager.stream_with_fallback."""

    event: StreamEvent
    provider_id: str
    model: str
    fallback_used: bool = False
    context_isolated: bool = False
    fallback_error: ProviderError | None = None
    stream_reset: bool = False


class ProviderManager:
    """Manages registered AI providers, active state, routing, fallback, and usage."""

    def __init__(
        self,
        providers: dict[str, BaseAIProvider],
        secret_store: SecretStore,
        *,
        active_provider: str = "groq",
        active_model: str | None = None,
        routing_mode: RoutingMode = RoutingMode.MANUAL,
        fallback_enabled: bool = True,
        context_transfer_policy: ContextTransferPolicy = ContextTransferPolicy.CARRY_OVER,
        thinking_level: ThinkingLevel | None = None,
        router: ProviderRouter | None = None,
    ) -> None:
        self.providers: dict[str, BaseAIProvider] = dict(providers)
        self.secret_store = secret_store
        self.router = router if router is not None else ProviderRouter()

        self.active_provider = active_provider
        if active_model is not None:
            self.active_model = active_model
        elif active_provider in self.providers:
            self.active_model = self.providers[active_provider].default_model
        else:
            self.active_model = ""

        self.routing_mode = routing_mode
        self.fallback_enabled = fallback_enabled
        self.context_transfer_policy = context_transfer_policy
        self.thinking_level = thinking_level

        self.usage_requests: int = 0
        self.usage_prompt_tokens: int = 0
        self.usage_completion_tokens: int = 0
        self.usage_by_provider: dict[str, dict[str, int]] = {
            pid: {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0}
            for pid in self.providers
        }
        self._rate_limit_info: dict[str, dict[str, Any]] = {}
        self._rate_limited_until_ms: dict[str, int] = {}
        self._auto_turn_counter: int = 0

    def get_provider(self, provider_id: str) -> BaseAIProvider:
        """Return a registered provider adapter or raise INVALID_REQUEST."""
        provider = self.providers.get(provider_id)
        if provider is None:
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message=f"Unknown provider: '{provider_id}'.",
                recoverable=True,
            )
        return provider

    def validate_selection(
        self,
        provider_id: str,
        model: str | None = None,
        thinking_level: ThinkingLevel | None = None,
    ) -> tuple[str, str, ThinkingLevel | None]:
        """Validate provider, model catalog membership, and thinking_level compatibility."""
        provider = self.get_provider(provider_id)
        resolved_model = model if model is not None else provider.default_model
        spec = provider.get_model_spec(resolved_model)
        if spec is None:
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message=(
                    f"Model '{resolved_model}' is not available on provider '{provider_id}'."
                ),
                recoverable=True,
            )
        if thinking_level is not None and thinking_level not in spec.supported_thinking_levels:
            supported = (
                ", ".join(lvl.value for lvl in spec.supported_thinking_levels) or "none"
            )
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message=(
                    f"Thinking level '{thinking_level.value}' is not supported by "
                    f"model '{resolved_model}' (supported: {supported})."
                ),
                recoverable=True,
            )
        return (provider_id, resolved_model, thinking_level)

    def check_context_transfer(
        self,
        current_provider: str | None,
        target_provider: str,
        session_has_messages: bool,
        transfer_decision: TransferDecision | None = None,
    ) -> ContextTransferAction:
        """Determine whether a provider switch should carry over, isolate, or ask the user."""
        if not session_has_messages or current_provider is None:
            return "proceed_carry"
        if current_provider == target_provider:
            return "proceed_carry"

        if transfer_decision == "carry_over":
            return "proceed_carry"
        if transfer_decision == "isolated":
            return "proceed_isolated"

        if self.context_transfer_policy is ContextTransferPolicy.CARRY_OVER:
            return "proceed_carry"
        if self.context_transfer_policy is ContextTransferPolicy.ISOLATED:
            return "proceed_isolated"
        return "ask_user"

    async def _provider_availability(self) -> dict[str, bool]:
        """Compute live availability per registered provider without exposing secrets."""
        key_status = await self.secret_store.status_map(self.providers.keys())
        availability: dict[str, bool] = {}
        for pid, provider in self.providers.items():
            if pid == "ollama" and isinstance(provider, _ReachableProvider):
                availability[pid] = bool(await provider.is_reachable())
            elif isinstance(provider, _ReadyProvider):
                availability[pid] = bool(await provider.is_ready())
            else:
                availability[pid] = bool(key_status.get(pid, False))
        return availability

    async def provider_catalog_snapshot(self) -> list[dict[str, Any]]:
        """Return SOCKET_CONTRACT.md §3.1 providers payload exposing has_key: bool ONLY."""
        availability = await self._provider_availability()
        snapshot: list[dict[str, Any]] = []
        for provider in self.providers.values():
            has_key = bool(availability.get(provider.provider_id, False))
            snapshot.append(
                {
                    "id": provider.provider_id,
                    "label": provider.label,
                    "has_key": has_key,
                    "default_model": provider.default_model,
                    "models": [
                        {
                            "id": spec.id,
                            "supported_thinking_levels": [
                                lvl.value for lvl in spec.supported_thinking_levels
                            ],
                        }
                        for spec in provider.model_specs()
                    ],
                }
            )
        return snapshot

    async def decide_route(
        self,
        user_text: str,
        *,
        has_attachments: bool = False,
        force_local_only: bool = False,
        provider_override: str | None = None,
        model_override: str | None = None,
        force_auto: bool = False,
        previous_turn_had_code: bool = False,
        sticky_provider: str | None = None,
        sticky_model: str | None = None,
    ) -> RouteDecision:
        """Resolve a RouteDecision using current manager state and live key availability."""
        available_keys = await self._provider_availability()
        # Temporarily avoid providers in active 429/503 cooldown if another provider is ready.
        now_ms = int(time.time() * 1000)
        active_cooldowns = {
            pid
            for pid, until in list(self._rate_limited_until_ms.items())
            if isinstance(until, int) and until > now_ms
        }
        if active_cooldowns:
            non_cooled_ready = [
                pid
                for pid, ok in available_keys.items()
                if ok and pid != "ollama" and pid not in active_cooldowns
            ]
            if non_cooled_ready:
                for pid in active_cooldowns:
                    if pid in available_keys:
                        available_keys[pid] = False
        groq_provider = self.providers.get("groq")
        gemini_provider = self.providers.get("gemini")
        ollama_provider = self.providers.get("ollama")
        default_groq = (
            groq_provider.default_model if groq_provider is not None else "openai/gpt-oss-120b"
        )
        default_gemini = (
            gemini_provider.default_model
            if gemini_provider is not None
            else "gemini-3.5-flash-lite"
        )
        default_ollama = (
            ollama_provider.default_model if ollama_provider is not None else "qwen3:4b"
        )
        balanced_pool: list[tuple[str, str]] = [
            (pid, prov.default_model)
            for pid, prov in self.providers.items()
            if pid != "ollama" and available_keys.get(pid, False)
        ]

        if provider_override is not None and not force_auto:
            resolved_provider, resolved_model, _ = self.validate_selection(
                provider_override, model_override, None
            )
            return self.router.decide(
                user_text,
                active_provider=resolved_provider,
                active_model=resolved_model,
                routing_mode=RoutingMode.MANUAL,
                fallback_enabled=self.fallback_enabled,
                default_groq_model=default_groq,
                default_gemini_model=default_gemini,
                default_ollama_model=default_ollama,
                has_attachments=has_attachments,
                force_local_only=force_local_only,
                available_keys=available_keys,
                balanced_pool=balanced_pool,
            )

        effective_mode = RoutingMode.AUTO if force_auto else self.routing_mode
        balance_idx: int | None = None
        if effective_mode is RoutingMode.AUTO and sticky_provider is None:
            balance_idx = self._auto_turn_counter
            self._auto_turn_counter += 1

        resolved_sticky_provider = (
            sticky_provider
            if (sticky_provider is not None and sticky_provider in self.providers)
            else None
        )
        resolved_sticky_model: str | None = None
        if resolved_sticky_provider is not None:
            prov_obj = self.providers[resolved_sticky_provider]
            if sticky_model is not None and prov_obj.get_model_spec(sticky_model) is not None:
                resolved_sticky_model = sticky_model
            else:
                resolved_sticky_model = prov_obj.default_model

        return self.router.decide(
            user_text,
            active_provider=self.active_provider,
            active_model=self.active_model,
            routing_mode=effective_mode,
            fallback_enabled=self.fallback_enabled,
            default_groq_model=default_groq,
            default_gemini_model=default_gemini,
            default_ollama_model=default_ollama,
            has_attachments=has_attachments,
            force_local_only=force_local_only,
            available_keys=available_keys,
            balance_turn_index=balance_idx,
            balanced_pool=balanced_pool,
            previous_turn_had_code=previous_turn_had_code,
            sticky_provider=resolved_sticky_provider,
            sticky_model=resolved_sticky_model,
        )

    def record_usage(self, usage: Usage, *, provider_id: str | None = None) -> None:
        """Accumulate session and per-provider request/token usage counters."""
        self.usage_requests += 1
        self.usage_prompt_tokens += usage.prompt_tokens
        self.usage_completion_tokens += usage.completion_tokens
        if provider_id is not None:
            bucket = self.usage_by_provider.setdefault(
                provider_id,
                {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
            )
            bucket["requests"] += 1
            bucket["prompt_tokens"] += usage.prompt_tokens
            bucket["completion_tokens"] += usage.completion_tokens

    def _capture_provider_rate_limit(self, provider_id: str, provider: BaseAIProvider) -> None:
        """Pull latest parsed HTTP rate-limit headers from a provider instance if present."""
        rl = getattr(provider, "last_rate_limit", None)
        if isinstance(rl, dict) and rl:
            self._rate_limit_info[provider_id] = dict(rl)

    def _record_rate_limit_error(
        self,
        provider_id: str,
        provider: BaseAIProvider,
        *,
        default_cooldown_ms: int = 60_000,
    ) -> None:
        """Mark provider as temporarily rate-limited/overloaded with cooldown."""
        self._capture_provider_rate_limit(provider_id, provider)
        now_ms = int(time.time() * 1000)
        rl = self._rate_limit_info.get(provider_id) or {}
        retry_sec = rl.get("retry_after_sec")
        reset_ms = rl.get("reset_at_ms")
        if isinstance(retry_sec, (int, float)) and retry_sec > 0:
            until_ms = now_ms + int(retry_sec * 1000)
        elif isinstance(reset_ms, int) and reset_ms > now_ms:
            until_ms = reset_ms
        else:
            until_ms = now_ms + default_cooldown_ms
        self._rate_limited_until_ms[provider_id] = until_ms

    def _quota_snapshot(self) -> dict[str, dict[str, Any]]:
        """Build per-provider quota headroom and reset timestamps for UI consumption."""
        now_ms = int(time.time() * 1000)
        quotas: dict[str, dict[str, Any]] = {}
        for pid, prov in self.providers.items():
            baseline = get_quota_baseline(pid)
            stats = self.usage_by_provider.get(pid, {})
            req_used = int(stats.get("requests", 0))
            tok_used = int(stats.get("prompt_tokens", 0)) + int(stats.get("completion_tokens", 0))

            if baseline.unlimited:
                quotas[pid] = {
                    "label": getattr(prov, "label", baseline.label),
                    "source": "unlimited",
                    "unlimited": True,
                    "requests_used": req_used,
                    "requests_limit": None,
                    "requests_remaining": None,
                    "tokens_used": tok_used,
                    "tokens_limit": None,
                    "tokens_remaining": None,
                    "remaining_pct": 100.0,
                    "reset_at_ms": None,
                    "rate_limited_until_ms": None,
                    "status": "unlimited",
                }
                continue

            rl = self._rate_limit_info.get(pid)
            has_live = rl is not None and (
                rl.get("requests_remaining") is not None
                or rl.get("tokens_remaining") is not None
            )

            req_limit = (
                rl.get("requests_limit")
                if has_live and rl is not None and rl.get("requests_limit") is not None
                else baseline.requests_limit
            )
            tok_limit = (
                rl.get("tokens_limit")
                if has_live and rl is not None and rl.get("tokens_limit") is not None
                else baseline.tokens_limit
            )

            if has_live and rl is not None and rl.get("requests_remaining") is not None:
                req_rem: int | None = max(0, int(rl["requests_remaining"]))
            elif req_limit is not None:
                req_rem = max(0, req_limit - req_used)
            else:
                req_rem = None

            if has_live and rl is not None and rl.get("tokens_remaining") is not None:
                tok_rem: int | None = max(0, int(rl["tokens_remaining"]))
            elif tok_limit is not None:
                tok_rem = max(0, tok_limit - tok_used)
            else:
                tok_rem = None

            pcts: list[float] = []
            if req_limit and req_rem is not None:
                pcts.append(max(0.0, min(100.0, (req_rem / req_limit) * 100.0)))
            if tok_limit and tok_rem is not None:
                pcts.append(max(0.0, min(100.0, (tok_rem / tok_limit) * 100.0)))
            remaining_pct = round(min(pcts), 1) if pcts else 100.0

            live_reset = rl.get("reset_at_ms") if rl is not None else None
            if isinstance(live_reset, int) and live_reset > now_ms:
                reset_at_ms = live_reset
            else:
                reset_at_ms = next_daily_reset_ms(baseline.reset_utc_hour, now_ms=now_ms)

            limited_until = self._rate_limited_until_ms.get(pid)
            is_limited = isinstance(limited_until, int) and limited_until > now_ms
            if not is_limited and pid in self._rate_limited_until_ms:
                self._rate_limited_until_ms.pop(pid, None)
                limited_until = None

            if is_limited or remaining_pct <= 0.0:
                status = "limited"
            elif remaining_pct <= 20.0:
                status = "low"
            else:
                status = "ready"

            quotas[pid] = {
                "label": getattr(prov, "label", baseline.label),
                "source": "live" if has_live else "estimated",
                "unlimited": False,
                "requests_used": req_used,
                "requests_limit": req_limit,
                "requests_remaining": req_rem,
                "tokens_used": tok_used,
                "tokens_limit": tok_limit,
                "tokens_remaining": tok_rem,
                "remaining_pct": 0.0 if is_limited else remaining_pct,
                "reset_at_ms": limited_until if is_limited else reset_at_ms,
                "rate_limited_until_ms": limited_until if is_limited else None,
                "status": status,
            }
        return quotas

    def usage_snapshot(self) -> dict[str, Any]:
        """Return SOCKET_CONTRACT.md §3.1 usage_session shape with per-provider breakdown."""
        return {
            "requests": self.usage_requests,
            "prompt_tokens": self.usage_prompt_tokens,
            "completion_tokens": self.usage_completion_tokens,
            "by_provider": {
                pid: dict(stats) for pid, stats in self.usage_by_provider.items()
            },
            "quotas": self._quota_snapshot(),
        }

    def _sanitize_options_for_target(
        self,
        provider: BaseAIProvider,
        model: str,
        options: GenerationOptions | None,
    ) -> GenerationOptions | None:
        if options is None or options.thinking_level is None:
            return options
        spec = provider.get_model_spec(model)
        if spec is None or options.thinking_level not in spec.supported_thinking_levels:
            return options.model_copy(update={"thinking_level": None})
        return options

    async def stream_with_fallback(
        self,
        *,
        messages: list[Message],
        current_turn_message: Message,
        current_turn_messages: list[Message] | None = None,
        system_prompt: str,
        tools: list[ToolDefinition],
        route: RouteDecision,
        allow_history_on_fallback: bool,
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[StreamChunkEnvelope]:
        """Stream from primary provider with pre-token retryable fallback and metadata isolation."""
        primary = self.get_provider(route.provider_id)
        projected_primary = [m.without_foreign_metadata(route.provider_id) for m in messages]
        emitted_text = False
        emitted_tool = False

        try:
            async for event in primary.stream_turn(
                messages=projected_primary,
                system_prompt=system_prompt,
                model=route.model,
                tools=tools,
                options=options,
            ):
                if isinstance(event, TextDeltaEvent):
                    emitted_text = True
                elif isinstance(event, ToolCallEvent):
                    emitted_tool = True
                if isinstance(event, TurnCompleteEvent):
                    self._capture_provider_rate_limit(route.provider_id, primary)
                    self.record_usage(event.usage, provider_id=route.provider_id)
                yield StreamChunkEnvelope(
                    event=event,
                    provider_id=route.provider_id,
                    model=route.model,
                    fallback_used=False,
                    context_isolated=False,
                )
            return
        except ProviderError as primary_err:
            if primary_err.code is ErrorCode.RATE_LIMIT or primary_err.status_code == 503:
                self._record_rate_limit_error(
                    route.provider_id,
                    primary,
                    default_cooldown_ms=30_000 if primary_err.status_code == 503 else 60_000,
                )
            if emitted_tool or not primary_err.retryable:
                raise

            candidates: list[tuple[str, str]] = []
            if route.fallback_chain:
                for fb_id, fb_model in route.fallback_chain:
                    if (
                        fb_id in self.providers
                        and (fb_id, fb_model) != (route.provider_id, route.model)
                        and all((cid, cm) != (fb_id, fb_model) for cid, cm in candidates)
                    ):
                        candidates.append((fb_id, fb_model))
            elif (
                route.fallback_provider_id is not None
                and route.fallback_model is not None
                and route.fallback_provider_id in self.providers
            ):
                candidates.append((route.fallback_provider_id, route.fallback_model))

            # Intra-provider fallback for privacy-locked Gemini turns (stays strictly on Google).
            if route.reason == "privacy_google_only" and route.provider_id == "gemini":
                other_gemini = [
                    spec.id for spec in primary.model_specs() if spec.id != route.model
                ]
                other_gemini.sort(key=lambda mid: 0 if "flash" in mid else 1)
                for alt_model in other_gemini:
                    if all((cid, cm) != ("gemini", alt_model) for cid, cm in candidates):
                        candidates.append(("gemini", alt_model))

            # 3rd-tier local offline fallback: if both cloud providers are busy/rate-limited,
            # fall back to local Ollama whenever it is registered and reachable.
            ollama_prov = self.providers.get("ollama")
            if (
                self.fallback_enabled
                and ollama_prov is not None
                and route.provider_id != "ollama"
                and all(cid != "ollama" for cid, _ in candidates)
                and (
                    not isinstance(ollama_prov, _ReachableProvider)
                    or await ollama_prov.is_reachable()
                )
            ):
                candidates.append(("ollama", ollama_prov.default_model))

            if not candidates:
                raise

            last_err: ProviderError = primary_err
            needs_reset = emitted_text
            for fallback_id, fallback_model in candidates:
                fallback_provider = self.get_provider(fallback_id)
                if allow_history_on_fallback or fallback_id == route.provider_id:
                    fb_messages = [m.without_foreign_metadata(fallback_id) for m in messages]
                    context_isolated = False
                else:
                    turn_slice = (
                        current_turn_messages
                        if current_turn_messages
                        else [current_turn_message]
                    )
                    fb_messages = [m.without_foreign_metadata(fallback_id) for m in turn_slice]
                    context_isolated = True

                fb_options = self._sanitize_options_for_target(
                    fallback_provider, fallback_model, options
                )
                fb_emitted_text = False
                fb_emitted_tool = False
                try:
                    async for fb_event in fallback_provider.stream_turn(
                        messages=fb_messages,
                        system_prompt=system_prompt,
                        model=fallback_model,
                        tools=tools,
                        options=fb_options,
                    ):
                        if isinstance(fb_event, TextDeltaEvent):
                            fb_emitted_text = True
                        elif isinstance(fb_event, ToolCallEvent):
                            fb_emitted_tool = True
                        if isinstance(fb_event, TurnCompleteEvent):
                            self._capture_provider_rate_limit(fallback_id, fallback_provider)
                            self.record_usage(fb_event.usage, provider_id=fallback_id)
                        reset_now = needs_reset
                        if reset_now:
                            needs_reset = False
                        yield StreamChunkEnvelope(
                            event=fb_event,
                            provider_id=fallback_id,
                            model=fallback_model,
                            fallback_used=True,
                            context_isolated=context_isolated,
                            fallback_error=last_err,
                            stream_reset=reset_now,
                        )
                    return
                except ProviderError as fb_err:
                    if fb_err.code is ErrorCode.RATE_LIMIT or fb_err.status_code == 503:
                        self._record_rate_limit_error(
                            fallback_id,
                            fallback_provider,
                            default_cooldown_ms=30_000 if fb_err.status_code == 503 else 60_000,
                        )
                    if fb_emitted_text:
                        needs_reset = True
                    if fb_emitted_tool or not fb_err.retryable:
                        raise
                    last_err = fb_err
            raise last_err from primary_err

    async def close(self) -> None:
        """Close all registered provider adapters."""
        for provider in self.providers.values():
            await provider.close()
