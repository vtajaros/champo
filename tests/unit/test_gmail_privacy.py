"""Unit tests for read-only Gmail IMAP tools and strict local-Ollama privacy routing."""

from __future__ import annotations

import pytest

from champo.core.models import PermissionTier, RoutingMode
from champo.providers.router import ProviderRouter, is_email_privacy_prompt
from champo.tools.desktop.gmail_tools import (
    GmailListMessagesTool,
    GmailReadMessageTool,
    GmailSearchTool,
    _decode_mime_header,
    _strip_html,
    is_gmail_tool,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Check my unread emails", True),
        ("Search my Gmail for GCash receipts", True),
        ("Anything new in my inbox?", True),
        ("Read my latest email from GitHub", True),
        ("What is the weather in Imus?", False),
        ("Combine 4 videos using ffmpeg", False),
    ],
)
def test_email_privacy_prompt_detection(text: str, expected: bool) -> None:
    assert is_email_privacy_prompt(text) is expected


@pytest.mark.parametrize("mode", [RoutingMode.AUTO, RoutingMode.MANUAL])
def test_router_hard_locks_email_turns_to_google_gemini_with_no_third_party_fallback(
    mode: RoutingMode,
) -> None:
    router = ProviderRouter()
    decision = router.decide(
        "Summarize my unread Gmail messages",
        active_provider="groq",
        active_model="openai/gpt-oss-120b",
        routing_mode=mode,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-120b",
        default_gemini_model="gemini-3.5-flash-lite",
        default_ollama_model="qwen3:4b",
        available_keys={"groq": True, "gemini": True, "ollama": True},
    )
    assert decision.provider_id == "gemini"
    assert decision.model == "gemini-3.5-flash-lite"
    assert decision.fallback_provider_id is None
    assert decision.fallback_model is None
    assert decision.fallback_chain == ()
    assert decision.reason == "privacy_google_only"


def test_gmail_tools_are_readonly_and_tagged() -> None:
    for tool in (GmailListMessagesTool(), GmailSearchTool(), GmailReadMessageTool()):
        assert tool.tier is PermissionTier.READ_ONLY
        assert is_gmail_tool(tool.name)
    assert not is_gmail_tool("get_weather")


def test_gmail_html_strip_and_header_decode() -> None:
    raw = (
        "<html><head><style>p{color:red}</style></head>"
        "<body><p>Hello &amp; welcome!</p></body></html>"
    )
    assert _strip_html(raw) == "Hello & welcome!"
    assert _decode_mime_header("=?utf-8?q?Receipt_=23123?=") == "Receipt #123"
