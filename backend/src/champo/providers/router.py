"""Deterministic local provider routing heuristics (Manual & Auto modes)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from champo.core.models import RoutingMode

_GEMINI_DEEP_REASONING_MODEL = "gemini-4-hydrogen"
_LONG_PROMPT_THRESHOLD_CHARS = 600

_DEEP_REASONING_CUES: tuple[str, ...] = (
    "deep analysis",
    "deep dive",
    "architecture",
    "architectural",
    "trade-off",
    "tradeoff",
    "root cause",
    "step by step",
    "comprehensive review",
    "design document",
    "refactor plan",
    "formal proof",
    "prove that",
    "compare in detail",
)

_ANALYSIS_CUES: tuple[str, ...] = (
    "analyze",
    "analyse",
    "summarize",
    "summarise",
    "explain in detail",
    "diagnose",
    "evaluate",
    "compare",
    "critique",
    "research",
    "essay",
)


@dataclass(frozen=True)
class RouteDecision:
    """Routing decision identifying primary and optional fallback provider/model."""

    provider_id: str
    model: str
    fallback_provider_id: str | None
    fallback_model: str | None
    reason: str
    fallback_chain: tuple[tuple[str, str], ...] = ()


def _secondary_target(
    primary_id: str,
    *,
    default_groq_model: str,
    default_gemini_model: str,
    balanced_pool: Sequence[tuple[str, str]] | None = None,
) -> tuple[str, str]:
    if balanced_pool:
        for pid, model in balanced_pool:
            if pid != primary_id:
                return (pid, model)
    if primary_id == "groq":
        return ("gemini", default_gemini_model)
    return ("groq", default_groq_model)


def _fallback_chain_for(
    primary_id: str,
    sec_id: str,
    sec_model: str,
    *,
    fallback_enabled: bool,
    available_keys: dict[str, bool] | None,
    balanced_pool: Sequence[tuple[str, str]] | None,
) -> tuple[str | None, str | None, tuple[tuple[str, str], ...]]:
    if not fallback_enabled:
        return (None, None, ())

    chain: list[tuple[str, str]] = []
    if _key_available(available_keys, sec_id) and sec_id != primary_id:
        chain.append((sec_id, sec_model))
    if balanced_pool:
        for pid, model in balanced_pool:
            if (
                pid != primary_id
                and all(existing_id != pid for existing_id, _ in chain)
                and _key_available(available_keys, pid)
            ):
                chain.append((pid, model))

    if not chain:
        return (None, None, ())
    return (chain[0][0], chain[0][1], tuple(chain))


def _key_available(available_keys: dict[str, bool] | None, provider_id: str) -> bool:
    if available_keys is None:
        return True
    return bool(available_keys.get(provider_id, True))


class ProviderRouter:
    """Zero-extra-LLM-call router supporting MANUAL and AUTO routing modes."""

    def decide(
        self,
        user_text: str,
        *,
        active_provider: str,
        active_model: str,
        routing_mode: RoutingMode,
        fallback_enabled: bool,
        default_groq_model: str,
        default_gemini_model: str,
        has_attachments: bool = False,
        available_keys: dict[str, bool] | None = None,
        balance_turn_index: int | None = None,
        balanced_pool: Sequence[tuple[str, str]] | None = None,
    ) -> RouteDecision:
        """Select primary and fallback (provider_id, model) for a single user turn."""
        ready_pool: list[tuple[str, str]] = (
            [
                (pid, model)
                for pid, model in balanced_pool
                if _key_available(available_keys, pid)
            ]
            if balanced_pool
            else []
        )

        if routing_mode is RoutingMode.MANUAL:
            sec_id, sec_model = _secondary_target(
                active_provider,
                default_groq_model=default_groq_model,
                default_gemini_model=default_gemini_model,
                balanced_pool=ready_pool,
            )
            fb_id, fb_model, fb_chain = _fallback_chain_for(
                active_provider,
                sec_id,
                sec_model,
                fallback_enabled=fallback_enabled,
                available_keys=available_keys,
                balanced_pool=ready_pool,
            )
            return RouteDecision(
                provider_id=active_provider,
                model=active_model,
                fallback_provider_id=fb_id,
                fallback_model=fb_model,
                reason="manual_selection",
                fallback_chain=fb_chain,
            )

        # AUTO mode: deterministic local heuristics.
        lower_text = user_text.lower()
        if any(cue in lower_text for cue in _DEEP_REASONING_CUES):
            primary_id = "gemini"
            primary_model = _GEMINI_DEEP_REASONING_MODEL
            reason = "auto_deep_reasoning"
        elif has_attachments:
            primary_id = "gemini"
            primary_model = default_gemini_model
            reason = "auto_attachments"
        elif len(user_text) >= _LONG_PROMPT_THRESHOLD_CHARS:
            primary_id = "gemini"
            primary_model = default_gemini_model
            reason = "auto_long_prompt"
        elif any(cue in lower_text for cue in _ANALYSIS_CUES):
            primary_id = "gemini"
            primary_model = default_gemini_model
            reason = "auto_analysis_cue"
        elif balance_turn_index is not None and len(ready_pool) >= 2:
            primary_id, primary_model = ready_pool[balance_turn_index % len(ready_pool)]
            reason = f"auto_balanced_{primary_id}"
        elif (
            balance_turn_index is not None
            and balance_turn_index % 2 == 1
            and _key_available(available_keys, "gemini")
        ):
            primary_id = "gemini"
            primary_model = default_gemini_model
            reason = "auto_balanced_gemini"
        else:
            primary_id = "groq"
            primary_model = default_groq_model
            reason = (
                "auto_balanced_groq" if balance_turn_index is not None else "auto_fast_default"
            )

        sec_id, sec_model = _secondary_target(
            primary_id,
            default_groq_model=default_groq_model,
            default_gemini_model=default_gemini_model,
            balanced_pool=ready_pool,
        )

        # Respect key availability if provided.
        if (
            available_keys is not None
            and not available_keys.get(primary_id, True)
            and available_keys.get(sec_id, False)
        ):
            remaining_pool = [(pid, m) for pid, m in ready_pool if pid != primary_id]
            next_id, next_model = _secondary_target(
                sec_id,
                default_groq_model=default_groq_model,
                default_gemini_model=default_gemini_model,
                balanced_pool=remaining_pool,
            )
            fb_id, fb_model, fb_chain = (
                _fallback_chain_for(
                    sec_id,
                    next_id,
                    next_model,
                    fallback_enabled=fallback_enabled,
                    available_keys=available_keys,
                    balanced_pool=remaining_pool,
                )
                if len(remaining_pool) >= 2
                else (None, None, ())
            )
            return RouteDecision(
                provider_id=sec_id,
                model=sec_model,
                fallback_provider_id=fb_id,
                fallback_model=fb_model,
                reason=f"{reason}_key_unavailable",
                fallback_chain=fb_chain,
            )

        fb_id, fb_model, fb_chain = _fallback_chain_for(
            primary_id,
            sec_id,
            sec_model,
            fallback_enabled=fallback_enabled,
            available_keys=available_keys,
            balanced_pool=ready_pool,
        )
        return RouteDecision(
            provider_id=primary_id,
            model=primary_model,
            fallback_provider_id=fb_id,
            fallback_model=fb_model,
            reason=reason,
            fallback_chain=fb_chain,
        )
