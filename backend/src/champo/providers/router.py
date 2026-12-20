"""Deterministic local provider routing heuristics (Manual & Auto modes)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from champo.core.models import RoutingMode

_GEMINI_DEEP_REASONING_MODEL = "gemini-4-hydrogen"
_LONG_PROMPT_THRESHOLD_CHARS = 600
_FAST_PRIMARY_PROVIDERS: frozenset[str] = frozenset({"groq", "gemini"})

# Fast-first coding capability ranking: tries strong fast coding models first,
# then cascades down through available providers (Ollama is appended as offline fallback).
_CODING_MODEL_RANKING: tuple[tuple[str, str], ...] = (
    ("groq", "openai/gpt-oss-120b"),
    ("gemini", "gemini-4-hydrogen"),
    ("gemini", "gemini-3.8-flash"),
    ("cloudflare", "@cf/qwen/qwen2.5-coder-32b-instruct"),
    ("openrouter", "deepseek/deepseek-r1-0528:free"),
    ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
)

_CODING_WORD_RE = re.compile(
    r"(?i)\b("
    r"python|py|javascript|typescript|tsx|jsx|rust|golang|java|kotlin|swift|"
    r"ruby|php|perl|lua|zig|elixir|haskell|scala|dart|bash|zsh|powershell|"
    r"qml|qtquick|sql|sqlite|postgres|postgresql|mysql|mongodb|graphql|"
    r"html|css|scss|tailwind|react|vue|svelte|nextjs|django|fastapi|flask|"
    r"regex|regexp|dockerfile|docker|kubernetes|terraform|cmake|makefile|"
    r"pytest|unittest|mypy|ruff|eslint|cargo|npm|pnpm|pip|uv|git|"
    r"code|coding|program|programming|script|scripting|function|method|"
    r"class|struct|enum|interface|algorithm|leetcode|snippet|boilerplate|"
    r"debug|debugging|traceback|stacktrace|exception|segfault|syntax\s+error|"
    r"compile|compiler|linker|refactor|refactoring|unit\s+test|api\s+endpoint|"
    r"json|yaml|toml|xml|csv|cli|cron|systemd|hyprland"
    r")\b"
)

_CODING_SYMBOL_CUES: tuple[str, ...] = (
    "```",
    "c++",
    "c#",
    ".py",
    ".js",
    ".ts",
    ".rs",
    ".go",
    ".qml",
    ".sh",
    ".sql",
    "def ",
    "async def ",
    "import ",
    "from ",
    "const ",
    "let ",
    "fn ",
    "#!/",
    "SELECT ",
    "select ",
    "CREATE TABLE",
    "Traceback (most recent call last)",
)


def is_programming_prompt(text: str) -> bool:
    """Return True if user_text looks like a programming/coding request."""
    if not text:
        return False
    if any(cue in text for cue in _CODING_SYMBOL_CUES):
        return True
    return _CODING_WORD_RE.search(text) is not None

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


_EMAIL_PRIVACY_RE = re.compile(
    r"\b(?:gmail|e-?mails?|inbox|unread\s+mail|my\s+mail|check\s+mail)\b",
    re.IGNORECASE,
)


def is_email_privacy_prompt(user_text: str) -> bool:
    """Return True when a user prompt touches personal email and must stay local-only."""
    return bool(_EMAIL_PRIVACY_RE.search(user_text or ""))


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
        default_ollama_model: str = "qwen3:4b",
        has_attachments: bool = False,
        force_local_only: bool = False,
        available_keys: dict[str, bool] | None = None,
        balance_turn_index: int | None = None,
        balanced_pool: Sequence[tuple[str, str]] | None = None,
        previous_turn_had_code: bool = False,
        sticky_provider: str | None = None,
        sticky_model: str | None = None,
    ) -> RouteDecision:
        """Select primary and fallback (provider_id, model) for a single user turn."""
        # Hard privacy lock: email turns stay strictly on Google Gemini (no third-party fallback).
        if force_local_only or is_email_privacy_prompt(user_text):
            return RouteDecision(
                provider_id="gemini",
                model=default_gemini_model,
                fallback_provider_id=None,
                fallback_model=None,
                reason="privacy_google_only",
                fallback_chain=(),
            )
        ready_pool: list[tuple[str, str]] = (
            [
                (pid, model)
                for pid, model in balanced_pool
                if _key_available(available_keys, pid)
            ]
            if balanced_pool
            else []
        )
        # Prioritize low-latency providers (Groq, Gemini) ahead of slower free-tier fallbacks.
        ready_pool.sort(key=lambda item: 0 if item[0] in _FAST_PRIMARY_PROVIDERS else 1)
        fast_pool = [item for item in ready_pool if item[0] in _FAST_PRIMARY_PROVIDERS]
        primary_pool = fast_pool if fast_pool else ready_pool

        if routing_mode is RoutingMode.MANUAL:
            if (
                has_attachments
                and active_provider != "gemini"
                and _key_available(available_keys, "gemini")
            ):
                return RouteDecision(
                    provider_id="gemini",
                    model=default_gemini_model,
                    fallback_provider_id=None,
                    fallback_model=None,
                    reason="vision_auto_route",
                    fallback_chain=(),
                )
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
        is_coding_prompt = is_programming_prompt(user_text)
        if has_attachments:
            primary_id = "gemini"
            primary_model = (
                _GEMINI_DEEP_REASONING_MODEL
                if any(cue in lower_text for cue in _DEEP_REASONING_CUES)
                else default_gemini_model
            )
            reason = "auto_attachments"
        elif any(cue in lower_text for cue in _DEEP_REASONING_CUES):
            primary_id = "gemini"
            primary_model = _GEMINI_DEEP_REASONING_MODEL
            reason = "auto_deep_reasoning"
        elif (
            sticky_provider is not None
            and _key_available(available_keys, sticky_provider)
        ):
            primary_id = sticky_provider
            if sticky_model:
                primary_model = sticky_model
            else:
                matched_model = next(
                    (m for pid, m in ready_pool if pid == sticky_provider),
                    None,
                )
                if matched_model is not None:
                    primary_model = matched_model
                elif sticky_provider == "gemini":
                    primary_model = default_gemini_model
                elif sticky_provider == "ollama":
                    primary_model = default_ollama_model
                else:
                    primary_model = default_groq_model
            reason = "auto_thread_sticky"
        elif is_coding_prompt or previous_turn_had_code:
            if available_keys is not None:
                allowed_providers = {pid for pid, ok in available_keys.items() if ok}
            elif balanced_pool:
                allowed_providers = {pid for pid, _ in balanced_pool}
            else:
                allowed_providers = {"groq", "gemini"}

            coding_candidates: list[tuple[str, str]] = [
                (pid, model)
                for pid, model in _CODING_MODEL_RANKING
                if pid in allowed_providers
            ]
            if coding_candidates:
                primary_id, primary_model = coding_candidates[0]
                fb_list: list[tuple[str, str]] = []
                if fallback_enabled:
                    fb_list.extend(coding_candidates[1:])
                    for pid, model in ready_pool:
                        if (pid, model) != (primary_id, primary_model) and all(
                            existing != (pid, model) for existing in fb_list
                        ):
                            fb_list.append((pid, model))
                fb_chain = tuple(fb_list)
                return RouteDecision(
                    provider_id=primary_id,
                    model=primary_model,
                    fallback_provider_id=fb_chain[0][0] if fb_chain else None,
                    fallback_model=fb_chain[0][1] if fb_chain else None,
                    reason="auto_coding" if is_coding_prompt else "auto_coding_sticky",
                    fallback_chain=fb_chain,
                )
            # No cloud coding providers available; fall through to general routing.
            primary_id = "groq"
            primary_model = default_groq_model
            reason = "auto_fast_default"
        elif len(user_text) >= _LONG_PROMPT_THRESHOLD_CHARS:
            primary_id = "gemini"
            primary_model = default_gemini_model
            reason = "auto_long_prompt"
        elif any(cue in lower_text for cue in _ANALYSIS_CUES):
            primary_id = "gemini"
            primary_model = default_gemini_model
            reason = "auto_analysis_cue"
        elif balance_turn_index is not None and len(primary_pool) >= 2:
            primary_id, primary_model = primary_pool[balance_turn_index % len(primary_pool)]
            reason = f"auto_balanced_{primary_id}"
        elif balance_turn_index is not None and len(primary_pool) == 1:
            primary_id, primary_model = primary_pool[0]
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
