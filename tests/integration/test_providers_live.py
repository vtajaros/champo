"""Opt-in live parity tests verifying real Groq and Gemini tool calling via Orchestrator.

Run explicitly with:
    uv run pytest -m live
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from champo.config import ChampoConfig
from champo.core.errors import ErrorCode
from champo.core.fsm import AssistantFSM
from champo.core.models import AssistantState, Message, Usage
from champo.core.orchestrator import Orchestrator
from champo.providers.base import BaseAIProvider
from champo.providers.gemini_provider import GeminiProvider
from champo.providers.groq_provider import GroqProvider
from champo.providers.manager import ProviderManager
from champo.security.secrets import SecretStore
from champo.storage.session import InMemorySessionStore
from champo.tools.base import ConfirmationRequest, ToolStatusUpdate
from champo.tools.builtin import register_builtin_tools
from champo.tools.registry import ConfirmationGate, ToolRegistry


@dataclass
class _LiveEventRecorder:
    """Minimal OrchestratorEventSink recording tool executions, errors, and final turns."""

    tool_statuses: list[ToolStatusUpdate] = field(default_factory=list)
    turn_dones: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    async def on_state_changed(
        self,
        state: AssistantState,
        prev_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        return None

    async def on_text_chunk(
        self,
        turn_id: str,
        seq: int,
        delta: str,
        provider: str,
        model: str,
    ) -> None:
        return None

    async def on_tool_status(self, turn_id: str, update: ToolStatusUpdate) -> None:
        self.tool_statuses.append(update)

    async def on_confirm_request(self, turn_id: str, request: ConfirmationRequest) -> None:
        return None

    async def on_turn_done(
        self,
        turn_id: str,
        session_id: str,
        cancelled: bool,
        message: Message | None,
        provider: str,
        model: str,
        fallback_used: bool,
        context_isolated: bool,
        usage: Usage,
    ) -> None:
        self.turn_dones.append(
            {
                "turn_id": turn_id,
                "session_id": session_id,
                "cancelled": cancelled,
                "message": message,
                "provider": provider,
                "model": model,
                "fallback_used": fallback_used,
                "context_isolated": context_isolated,
                "usage": usage,
            }
        )

    async def on_error(
        self,
        code: ErrorCode,
        message: str,
        recoverable: bool,
        provider: str | None,
        turn_id: str | None,
    ) -> None:
        self.errors.append(
            {
                "code": code,
                "message": message,
                "recoverable": recoverable,
                "provider": provider,
                "turn_id": turn_id,
            }
        )


@pytest.mark.live
@pytest.mark.parametrize(
    ("provider_id", "model_id"),
    [
        ("groq", "openai/gpt-oss-20b"),
        ("gemini", "gemini-3.5-flash-lite"),
    ],
)
async def test_live_provider_tool_calling_parity(provider_id: str, model_id: str) -> None:
    """Verify real Groq and Gemini execute get_current_time and get_system_summary cleanly."""
    secret_store = SecretStore()
    api_key = await secret_store.get_key(provider_id)
    if not api_key:
        pytest.skip(
            f"API key for '{provider_id}' not configured in keyring or "
            f"CHAMPO_{provider_id.upper()}_API_KEY."
        )

    providers: dict[str, BaseAIProvider] = {
        "groq": GroqProvider(secret_store),
        "gemini": GeminiProvider(secret_store),
    }
    manager = ProviderManager(
        providers=providers,
        secret_store=secret_store,
        active_provider=provider_id,
        active_model=model_id,
        fallback_enabled=False,
    )
    registry = ToolRegistry()
    register_builtin_tools(registry)
    recorder = _LiveEventRecorder()
    fsm = AssistantFSM()
    orchestrator = Orchestrator(
        config=ChampoConfig(
            default_provider=provider_id,
            fallback_enabled=False,
            max_tool_rounds=6,
        ),
        fsm=fsm,
        provider_manager=manager,
        tool_registry=registry,
        session_store=InMemorySessionStore(),
        confirmation_gate=ConfirmationGate(),
        event_sink=recorder,
    )

    try:
        await orchestrator.start_turn(
            "Please call both the get_current_time tool and the get_system_summary tool, "
            "then give a concise one-sentence summary of the current time and system status."
        )
        await orchestrator.wait_for_active_turn()
    finally:
        await manager.close()

    assert fsm.state is AssistantState.IDLE
    assert recorder.errors == [], f"Unexpected live errors: {recorder.errors}"
    assert len(recorder.turn_dones) == 1
    done = recorder.turn_dones[0]
    assert done["cancelled"] is False
    assert done["fallback_used"] is False
    assert done["provider"] == provider_id
    assert done["model"] == model_id
    assert done["message"] is not None
    assert done["message"].content.strip() != ""

    succeeded_tools = {
        upd.tool_name for upd in recorder.tool_statuses if upd.status == "succeeded"
    }
    assert "get_current_time" in succeeded_tools
    assert "get_system_summary" in succeeded_tools
