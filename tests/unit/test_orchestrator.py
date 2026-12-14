"""Unit tests for Orchestrator turn lifecycle, tools, isolation, fallback, and snapshots."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from champo.config import ChampoConfig
from champo.core.errors import ChampoError, ErrorCode, ProviderError
from champo.core.fsm import AssistantFSM
from champo.core.models import (
    AssistantState,
    ContextTransferPolicy,
    Message,
    Role,
    ThinkingLevel,
    ToolCall,
    Usage,
)
from champo.core.orchestrator import Orchestrator
from champo.providers.manager import ProviderManager
from champo.security.secrets import SecretStore
from champo.storage.session import InMemorySessionStore
from champo.tools.base import ConfirmationRequest, ToolStatusUpdate
from champo.tools.builtin import register_builtin_tools
from champo.tools.registry import ConfirmationGate, ToolRegistry
from champo.voice.base import (
    AudioCaptureBackend,
    AudioDucker,
    BaseSTTEngine,
    BaseTTSEngine,
    STTMode,
    TranscriptResult,
)
from champo.voice.capture import pcm16_to_wav
from champo.voice.manager import VoiceController
from champo.voice.stt import STTManager
from tests.conftest import FakeAIProvider, ScriptedResponse


@dataclass
class RecordingEventSink:
    """Async OrchestratorEventSink capturing all emitted events and signaling hooks."""

    state_changes: list[dict[str, Any]] = field(default_factory=list)
    text_chunks: list[dict[str, Any]] = field(default_factory=list)
    tool_statuses: list[tuple[str, ToolStatusUpdate]] = field(default_factory=list)
    confirm_requests: list[tuple[str, ConfirmationRequest]] = field(default_factory=list)
    turn_dones: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    voice_transcripts: list[TranscriptResult] = field(default_factory=list)
    voice_wakes: list[dict[str, Any]] = field(default_factory=list)
    tts_speakings: list[dict[str, Any]] = field(default_factory=list)
    voice_updates: list[dict[str, Any]] = field(default_factory=list)

    first_chunk_event: asyncio.Event = field(default_factory=asyncio.Event)
    confirm_requested_event: asyncio.Event = field(default_factory=asyncio.Event)

    async def on_state_changed(
        self,
        state: AssistantState,
        prev_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        self.state_changes.append(
            {
                "state": state,
                "prev_state": prev_state,
                "turn_id": turn_id,
                "reason": reason,
            }
        )

    async def on_text_chunk(
        self,
        turn_id: str,
        seq: int,
        delta: str,
        provider: str,
        model: str,
    ) -> None:
        self.text_chunks.append(
            {
                "turn_id": turn_id,
                "seq": seq,
                "delta": delta,
                "provider": provider,
                "model": model,
            }
        )
        self.first_chunk_event.set()

    async def on_tool_status(
        self,
        turn_id: str,
        update: ToolStatusUpdate,
    ) -> None:
        self.tool_statuses.append((turn_id, update))

    async def on_confirm_request(
        self,
        turn_id: str,
        request: ConfirmationRequest,
    ) -> None:
        self.confirm_requests.append((turn_id, request))
        self.confirm_requested_event.set()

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

    async def on_voice_transcript(self, result: TranscriptResult) -> None:
        self.voice_transcripts.append(result)

    async def on_voice_wake(self, wake_word: str, confidence: float) -> None:
        self.voice_wakes.append({"wake_word": wake_word, "confidence": confidence})

    async def on_tts_speaking(
        self,
        turn_id: str | None,
        speaking: bool,
        sentence: str,
    ) -> None:
        self.tts_speakings.append(
            {
                "turn_id": turn_id,
                "speaking": speaking,
                "sentence": sentence,
            }
        )

    async def on_voice_updated(self, voice_status: dict[str, Any]) -> None:
        self.voice_updates.append(voice_status)


def _build_orchestrator(
    secret_store: SecretStore,
    *,
    groq: FakeAIProvider | None = None,
    gemini: FakeAIProvider | None = None,
    active_provider: str = "groq",
    context_transfer_policy: ContextTransferPolicy = ContextTransferPolicy.ASK,
    fallback_enabled: bool = True,
    enable_dev_tools: bool = False,
    confirm_timeout_sec: float = 60.0,
    max_tool_rounds: int = 6,
    voice_controller: VoiceController | None = None,
) -> tuple[
    Orchestrator,
    FakeAIProvider,
    FakeAIProvider,
    RecordingEventSink,
    InMemorySessionStore,
    AssistantFSM,
]:
    groq_prov = groq or FakeAIProvider("groq")
    gemini_prov = gemini or FakeAIProvider("gemini")
    config = ChampoConfig(
        default_provider=active_provider,
        fallback_enabled=fallback_enabled,
        context_transfer_policy=context_transfer_policy,
        enable_dev_tools=enable_dev_tools,
        confirm_timeout_sec=confirm_timeout_sec,
        max_tool_rounds=max_tool_rounds,
    )
    fsm = AssistantFSM()
    manager = ProviderManager(
        providers={"groq": groq_prov, "gemini": gemini_prov},
        secret_store=secret_store,
        active_provider=active_provider,
        fallback_enabled=fallback_enabled,
        context_transfer_policy=context_transfer_policy,
    )
    registry = ToolRegistry()
    register_builtin_tools(registry)
    store = InMemorySessionStore()
    gate = ConfirmationGate()
    sink = RecordingEventSink()
    orch = Orchestrator(
        config=config,
        fsm=fsm,
        provider_manager=manager,
        tool_registry=registry,
        session_store=store,
        confirmation_gate=gate,
        event_sink=sink,
        voice_controller=voice_controller,
    )
    return orch, groq_prov, gemini_prov, sink, store, fsm


# ---------------------------------------------------------------------------
# 1. Normal streaming turn & basic input validation
# ---------------------------------------------------------------------------


async def test_normal_streaming_turn_fsm_chunks_and_persistence(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                text_chunks=["Good morning, ", "sir. ", "All systems nominal."],
                usage=Usage(prompt_tokens=42, completion_tokens=9),
            )
        ],
    )
    orch, _, _, sink, store, fsm = _build_orchestrator(fake_secret_store, groq=groq)

    with pytest.raises(ChampoError) as exc_info:
        await orch.start_turn("   \n\t  ")
    assert exc_info.value.code is ErrorCode.INVALID_REQUEST

    turn_id, session_id = await orch.start_turn("Hello Champo")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    assert [(s["prev_state"], s["state"]) for s in sink.state_changes] == [
        (AssistantState.IDLE, AssistantState.PROCESSING),
        (AssistantState.PROCESSING, AssistantState.IDLE),
    ]

    assert [c["seq"] for c in sink.text_chunks] == [1, 2, 3]
    joined_text = "".join(c["delta"] for c in sink.text_chunks)
    assert joined_text == "Good morning, sir. All systems nominal."
    assert all(c["turn_id"] == turn_id for c in sink.text_chunks)
    assert all(c["provider"] == "groq" for c in sink.text_chunks)

    assert len(sink.turn_dones) == 1
    done = sink.turn_dones[0]
    assert done["turn_id"] == turn_id
    assert done["session_id"] == session_id
    assert done["cancelled"] is False
    assert done["fallback_used"] is False
    assert done["context_isolated"] is False
    assert done["usage"] == Usage(prompt_tokens=42, completion_tokens=9)
    assert done["message"] is not None
    assert done["message"].content == "Good morning, sir. All systems nominal."

    msgs, has_more = await store.list_messages(session_id)
    assert has_more is False
    assert [m.seq for m in msgs] == [1, 2]
    assert [m.role for m in msgs] == [Role.USER, Role.ASSISTANT]
    assert msgs[0].content == "Hello Champo"
    assert msgs[1].content == "Good morning, sir. All systems nominal."


# ---------------------------------------------------------------------------
# 2. Multi-round tool calling & Gemini thought_signature preservation
# ---------------------------------------------------------------------------


async def test_multi_round_tool_calling_preserves_gemini_thought_signature(
    fake_secret_store: SecretStore,
) -> None:
    sig_b64 = "Z2VtaW5pX3Rob3VnaHRfc2lnX3Yx"
    gemini = FakeAIProvider(
        "gemini",
        responses=[
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_time_1",
                        name="get_current_time",
                        arguments={"timezone": "UTC"},
                        provider_metadata={"gemini": {"thought_signature": sig_b64}},
                    )
                ],
                usage=Usage(prompt_tokens=30, completion_tokens=10),
            ),
            ScriptedResponse(
                text_chunks=["The current UTC time has been retrieved."],
                usage=Usage(prompt_tokens=50, completion_tokens=12),
            ),
        ],
    )
    orch, _, _, sink, store, fsm = _build_orchestrator(
        fake_secret_store,
        gemini=gemini,
        active_provider="gemini",
    )

    turn_id, session_id = await orch.start_turn("What time is it in UTC?")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    assert [(s["prev_state"], s["state"]) for s in sink.state_changes] == [
        (AssistantState.IDLE, AssistantState.PROCESSING),
        (AssistantState.PROCESSING, AssistantState.EXECUTING),
        (AssistantState.EXECUTING, AssistantState.PROCESSING),
        (AssistantState.PROCESSING, AssistantState.IDLE),
    ]

    # Tool status updates emitted for Tier-0 tool with toast=False
    statuses = [upd.status for _, upd in sink.tool_statuses]
    assert statuses == ["running", "succeeded"]
    assert all(upd.toast is False for _, upd in sink.tool_statuses)
    assert sink.tool_statuses[-1][1].tool_name == "get_current_time"

    # Inspect second Gemini call: thought_signature preserved & tool result included
    assert len(gemini.calls) == 2
    round2_msgs = gemini.calls[1].messages
    assert [m.role for m in round2_msgs] == [Role.USER, Role.ASSISTANT, Role.TOOL]
    assert round2_msgs[1].tool_calls[0].provider_metadata == {
        "gemini": {"thought_signature": sig_b64}
    }
    assert round2_msgs[2].tool_result is not None
    assert round2_msgs[2].tool_result.ok is True
    assert round2_msgs[2].tool_result.call_id == "call_time_1"

    # Stored messages have strictly monotonic seq
    stored, _ = await store.list_messages(session_id)
    assert [m.seq for m in stored] == [1, 2, 3, 4]
    assert [m.role for m in stored] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]

    # Usage accumulated across both rounds
    assert sink.turn_dones[0]["usage"] == Usage(prompt_tokens=80, completion_tokens=22)
    assert sink.turn_dones[0]["turn_id"] == turn_id


async def test_max_tool_rounds_exceeded_emits_timeout_and_recovers(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                tool_calls=[ToolCall(id="c1", name="get_current_time", arguments={})],
            ),
            ScriptedResponse(
                tool_calls=[ToolCall(id="c2", name="get_current_time", arguments={})],
            ),
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        max_tool_rounds=1,
    )

    await orch.start_turn("Loop tools forever")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    assert len(sink.errors) == 1
    assert sink.errors[0]["code"] is ErrorCode.TIMEOUT
    assert sink.errors[0]["recoverable"] is True
    assert len(sink.turn_dones) == 1
    assert sink.turn_dones[0]["cancelled"] is False
    assert sink.turn_dones[0]["message"] is None


# ---------------------------------------------------------------------------
# 3. Tier-2 confirmation pause: approve, deny, and timeout
# ---------------------------------------------------------------------------


async def test_tier2_tool_confirmation_approve(fake_secret_store: SecretStore) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_admin_1",
                        name="dry_run_admin_action",
                        arguments={"target": "cache", "reason": "clear stale files"},
                    )
                ]
            ),
            ScriptedResponse(text_chunks=["Dry-run completed cleanly."]),
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        enable_dev_tools=True,
    )

    turn_id, _ = await orch.start_turn("Run dry admin action")
    await asyncio.wait_for(sink.confirm_requested_event.wait(), timeout=2.0)

    assert len(sink.confirm_requests) == 1
    req_turn_id, req = sink.confirm_requests[0]
    assert req_turn_id == turn_id
    assert req.tool_name == "dry_run_admin_action"
    assert req.arguments["target"] == "cache"

    # First resolution wins; duplicate resolution is idempotently rejected
    assert orch.resolve_confirmation(req.confirm_id, True) is True
    assert orch.resolve_confirmation(req.confirm_id, False) is False

    await orch.wait_for_active_turn()
    assert fsm.state is AssistantState.IDLE

    statuses = [upd.status for _, upd in sink.tool_statuses]
    assert statuses == ["awaiting_confirm", "running", "succeeded"]
    assert sink.tool_statuses[-1][1].toast is True

    # Model received ok=True tool result
    assert groq.calls[1].messages[-1].tool_result is not None
    assert groq.calls[1].messages[-1].tool_result.ok is True
    assert sink.turn_dones[0]["message"] is not None
    assert sink.turn_dones[0]["message"].content == "Dry-run completed cleanly."


async def test_tier2_tool_confirmation_deny_feeds_denied_result_to_model(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_admin_2",
                        name="dry_run_admin_action",
                        arguments={"target": "logs"},
                    )
                ]
            ),
            ScriptedResponse(text_chunks=["Understood, I will not perform that action."]),
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        enable_dev_tools=True,
    )

    await orch.start_turn("Run admin action")
    await asyncio.wait_for(sink.confirm_requested_event.wait(), timeout=2.0)
    _, req = sink.confirm_requests[0]
    assert orch.resolve_confirmation(req.confirm_id, False) is True

    await orch.wait_for_active_turn()
    assert fsm.state is AssistantState.IDLE
    assert [upd.status for _, upd in sink.tool_statuses] == ["awaiting_confirm", "denied"]
    assert sink.tool_statuses[-1][1].toast is True

    tool_result = groq.calls[1].messages[-1].tool_result
    assert tool_result is not None
    assert tool_result.ok is False
    assert "denied" in tool_result.content.lower()
    assert sink.turn_dones[0]["message"] is not None


async def test_tier2_tool_confirmation_timeout_fails_closed(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_admin_3",
                        name="dry_run_admin_action",
                        arguments={"target": "tmp"},
                    )
                ]
            ),
            ScriptedResponse(text_chunks=["Confirmation timed out; action skipped."]),
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        enable_dev_tools=True,
        confirm_timeout_sec=0.05,
    )

    await orch.start_turn("Run admin action with timeout")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    assert [upd.status for _, upd in sink.tool_statuses] == ["awaiting_confirm", "timed_out"]
    tool_result = groq.calls[1].messages[-1].tool_result
    assert tool_result is not None
    assert tool_result.ok is False
    assert "timed out" in tool_result.content.lower()
    assert sink.turn_dones[0]["message"] is not None


# ---------------------------------------------------------------------------
# 4. Cancellation (mid-stream & awaiting Tier-2 confirmation)
# ---------------------------------------------------------------------------


async def test_cancel_turn_mid_stream(fake_secret_store: SecretStore) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                text_chunks=["Chunk 1 ", "Chunk 2 ", "Chunk 3 ", "Chunk 4"],
                chunk_delay_sec=0.05,
            )
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(fake_secret_store, groq=groq)

    turn_id, _ = await orch.start_turn("Stream slowly")
    await asyncio.wait_for(sink.first_chunk_event.wait(), timeout=2.0)

    # Wrong turn_id should not cancel
    assert await orch.cancel_turn("turn_wrong") is False
    assert await orch.cancel_turn(turn_id) is True

    assert fsm.state is AssistantState.IDLE
    assert orch.active_turn is None
    assert len(sink.turn_dones) == 1
    assert sink.turn_dones[0]["cancelled"] is True
    assert sink.turn_dones[0]["message"] is None
    assert len(sink.text_chunks) < 4


async def test_cancel_turn_while_awaiting_tier2_confirmation(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_cancel_t2",
                        name="dry_run_admin_action",
                        arguments={"target": "service"},
                    )
                ]
            ),
            # Should never be consumed because turn is cancelled
            ScriptedResponse(text_chunks=["Should not be called"]),
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        enable_dev_tools=True,
    )

    await orch.start_turn("Cancel during confirmation")
    await asyncio.wait_for(sink.confirm_requested_event.wait(), timeout=2.0)

    assert await orch.cancel_turn() is True

    assert fsm.state is AssistantState.IDLE
    assert orch.active_turn is None
    assert orch.confirmation_gate.list_pending() == []
    assert len(groq.calls) == 1  # No second LLM round after cancellation
    assert len(sink.turn_dones) == 1
    assert sink.turn_dones[0]["cancelled"] is True
    assert sink.turn_dones[0]["message"] is None


# ---------------------------------------------------------------------------
# 5. Mid-turn BUSY rejections
# ---------------------------------------------------------------------------


async def test_mid_turn_busy_rejects_concurrent_turn_provider_set_and_reset(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                text_chunks=["Working... ", "done."],
                chunk_delay_sec=0.06,
            )
        ],
    )
    orch, _, _, sink, _, _ = _build_orchestrator(fake_secret_store, groq=groq)

    await orch.start_turn("First turn")
    await asyncio.wait_for(sink.first_chunk_event.wait(), timeout=2.0)

    with pytest.raises(ChampoError) as err_turn:
        await orch.start_turn("Second concurrent turn")
    assert err_turn.value.code is ErrorCode.BUSY

    with pytest.raises(ChampoError) as err_prov:
        await orch.set_provider(provider="gemini")
    assert err_prov.value.code is ErrorCode.BUSY

    with pytest.raises(ChampoError) as err_reset:
        await orch.reset_session()
    assert err_reset.value.code is ErrorCode.BUSY

    await orch.wait_for_active_turn()

    # Once idle, reset_session succeeds cleanly
    fresh = await orch.reset_session()
    assert fresh.provider_scope == "groq"


# ---------------------------------------------------------------------------
# 6. set_provider under ASK, ISOLATED, CARRY_OVER + per-turn override isolation
# ---------------------------------------------------------------------------


async def test_set_provider_ask_isolated_and_carry_over_policies(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(text_chunks=["Groq reply 1."]),
            ScriptedResponse(text_chunks=["Groq reply after carry."]),
        ],
    )
    gemini = FakeAIProvider(
        "gemini",
        responses=[
            ScriptedResponse(
                text_chunks=["Gemini reply."],
                provider_metadata={"gemini": {"thought_signature": "sig_should_strip"}},
            )
        ],
    )
    orch, _, _, _, store, _ = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        gemini=gemini,
        active_provider="groq",
        context_transfer_policy=ContextTransferPolicy.ASK,
    )

    # Validation check: gemini-4-hydrogen rejects minimal thinking_level
    with pytest.raises(ChampoError) as bad_tl:
        await orch.set_provider(
            provider="gemini",
            model="gemini-4-hydrogen",
            thinking_level=ThinkingLevel.MINIMAL,
        )
    assert bad_tl.value.code is ErrorCode.INVALID_REQUEST

    # Run a turn on Groq so session has 2 messages
    _, sess1 = await orch.start_turn("Hello Groq")
    await orch.wait_for_active_turn()

    # Under ASK without transfer_decision: does NOT mutate state
    ask_res = await orch.set_provider(provider="gemini")
    assert ask_res.applied is False
    assert ask_res.session_reset is False
    assert ask_res.provider_update_payload is None
    assert ask_res.pending_transfer == {
        "session_id": sess1,
        "from_provider": "groq",
        "to_provider": "gemini",
        "to_model": "gemini-3.5-flash-lite",
        "message_count": 2,
    }
    assert orch.provider_manager.active_provider == "groq"

    # Approve carry_over: switches provider and preserves session
    carry_res = await orch.set_provider(
        provider="gemini",
        thinking_level=ThinkingLevel.MINIMAL,
        transfer_decision="carry_over",
    )
    assert carry_res.applied is True
    assert carry_res.session_reset is False
    assert carry_res.pending_transfer is None
    assert carry_res.provider_update_payload is not None
    assert carry_res.provider_update_payload["active_provider"] == "gemini"
    assert carry_res.provider_update_payload["thinking_level"] == "minimal"
    active_sess = await store.get_or_create_active()
    assert active_sess.id == sess1
    assert active_sess.provider_scope == "gemini"

    # Run a turn on Gemini (stores gemini metadata), then switch to Groq with CARRY_OVER policy
    await orch.start_turn("Gemini follow-up")
    await orch.wait_for_active_turn()

    await orch.set_provider(context_transfer_policy=ContextTransferPolicy.CARRY_OVER)
    auto_carry = await orch.set_provider(provider="groq")
    assert auto_carry.applied is True
    assert auto_carry.session_reset is False
    assert orch.provider_manager.thinking_level is None  # auto-cleared for Groq

    await orch.start_turn("Back on Groq")
    await orch.wait_for_active_turn()
    # Foreign Gemini metadata was stripped before projecting history to Groq
    for msg in groq.calls[-1].messages:
        assert "gemini" not in msg.provider_metadata

    # Under ISOLATED policy: switching provider resets to a fresh empty session
    await orch.set_provider(context_transfer_policy=ContextTransferPolicy.ISOLATED)
    iso_res = await orch.set_provider(provider="gemini")
    assert iso_res.applied is True
    assert iso_res.session_reset is True
    sess2 = await store.get_or_create_active()
    assert sess2.id != sess1
    assert sess2.provider_scope == "gemini"
    msgs_after_reset, _ = await store.list_messages(sess2.id)
    assert msgs_after_reset == []


async def test_per_turn_provider_override_enforces_single_turn_isolation(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider("groq", responses=[ScriptedResponse(text_chunks=["Private Groq reply."])])
    gemini = FakeAIProvider(
        "gemini",
        responses=[
            ScriptedResponse(
                tool_calls=[ToolCall(id="c_iso", name="get_current_time", arguments={})]
            ),
            ScriptedResponse(text_chunks=["Isolated Gemini time reply."]),
        ],
    )
    orch, _, _, sink, store, _ = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        gemini=gemini,
        active_provider="groq",
        context_transfer_policy=ContextTransferPolicy.ASK,
    )

    _, session_id = await orch.start_turn("My private Groq secret")
    await orch.wait_for_active_turn()

    # Override provider to Gemini for one turn while policy is ASK
    await orch.start_turn("Check the time via Gemini", provider="gemini")
    await orch.wait_for_active_turn()

    # Round 1 & Round 2 to Gemini MUST NOT contain prior Groq history
    assert len(gemini.calls) == 2
    assert [m.content for m in gemini.calls[0].messages] == ["Check the time via Gemini"]
    assert all("private Groq secret" not in m.content for m in gemini.calls[1].messages)
    assert [m.role for m in gemini.calls[1].messages] == [Role.USER, Role.ASSISTANT, Role.TOOL]

    assert sink.turn_dones[-1]["context_isolated"] is True
    assert sink.turn_dones[-1]["provider"] == "gemini"

    # Session provider_scope remains groq
    session = await store.get_session(session_id)
    assert session is not None
    assert session.provider_scope == "groq"


# ---------------------------------------------------------------------------
# 7. Automatic 429 fallback & error recovery
# ---------------------------------------------------------------------------


async def test_rate_limit_fallback_is_isolated_and_reports_flags(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(text_chunks=["Initial Groq message."]),
            ScriptedResponse(
                error=ProviderError(
                    code=ErrorCode.RATE_LIMIT,
                    message="Groq rate limit reached",
                    provider="groq",
                    retryable=True,
                    status_code=429,
                )
            ),
        ],
    )
    gemini = FakeAIProvider(
        "gemini",
        responses=[ScriptedResponse(text_chunks=["Fallback Gemini answer."])],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        gemini=gemini,
        active_provider="groq",
        context_transfer_policy=ContextTransferPolicy.ASK,
        fallback_enabled=True,
    )

    await orch.start_turn("Prior private context")
    await orch.wait_for_active_turn()

    await orch.start_turn("Second prompt hitting 429")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    # Fallback isolated: Gemini received ONLY the current user message
    assert len(gemini.calls) == 1
    assert [m.content for m in gemini.calls[0].messages] == ["Second prompt hitting 429"]

    # Recoverable RATE_LIMIT error emitted for observability
    assert len(sink.errors) == 1
    assert sink.errors[0]["code"] is ErrorCode.RATE_LIMIT
    assert sink.errors[0]["recoverable"] is True
    assert sink.errors[0]["provider"] == "groq"

    done = sink.turn_dones[-1]
    assert done["fallback_used"] is True
    assert done["context_isolated"] is True
    assert done["provider"] == "gemini"
    assert done["message"] is not None
    assert done["message"].content == "Fallback Gemini answer."


async def test_mid_turn_multi_hop_fallback_after_tool_call(
    fake_secret_store: SecretStore,
) -> None:
    """When fallback #1 succeeds with a tool call then 429s on follow-up, hop to fallback #2."""
    from champo.core.models import RoutingMode

    openrouter = FakeAIProvider(
        "openrouter",
        responses=[
            ScriptedResponse(
                error=ProviderError(
                    code=ErrorCode.RATE_LIMIT,
                    message="OpenRouter 429",
                    provider="openrouter",
                    retryable=True,
                    status_code=429,
                )
            )
        ],
    )
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                tool_calls=[
                    ToolCall(id="tc_time", name="get_time", arguments={})
                ]
            ),
            ScriptedResponse(
                error=ProviderError(
                    code=ErrorCode.RATE_LIMIT,
                    message="Groq 429 on tool follow-up",
                    provider="groq",
                    retryable=True,
                    status_code=429,
                )
            ),
        ],
    )
    gemini = FakeAIProvider(
        "gemini",
        responses=[ScriptedResponse(text_chunks=["It is 29C and clear today."])],
    )

    store = SecretStore(
        keyring_get=lambda _s, _u: None,
        env={
            "CHAMPO_OPENROUTER_API_KEY": "or_key",
            "CHAMPO_GROQ_API_KEY": "groq_key",
            "CHAMPO_GEMINI_API_KEY": "gem_key",
        },
    )
    pm = ProviderManager(
        providers={"openrouter": openrouter, "groq": groq, "gemini": gemini},
        secret_store=store,
        active_provider="openrouter",
        routing_mode=RoutingMode.MANUAL,
        fallback_enabled=True,
        context_transfer_policy=ContextTransferPolicy.ISOLATED,
    )
    reg = ToolRegistry()
    register_builtin_tools(reg)
    sink = RecordingEventSink()
    fsm = AssistantFSM()
    session_store = InMemorySessionStore()
    orch = Orchestrator(
        config=ChampoConfig(),
        fsm=fsm,
        session_store=session_store,
        provider_manager=pm,
        tool_registry=reg,
        confirmation_gate=ConfirmationGate(),
        event_sink=sink,
    )

    await orch.start_turn("What's the weather?")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    assert len(gemini.calls) == 1
    # Gemini received the current turn's tool call & tool result despite isolated fallback!
    gemini_roles = [m.role for m in gemini.calls[0].messages]
    assert Role.TOOL in gemini_roles

    done = sink.turn_dones[-1]
    assert done["fallback_used"] is True
    assert done["provider"] == "gemini"
    assert done["message"] is not None
    assert done["message"].content == "It is 29C and clear today."


async def test_non_retryable_provider_error_transitions_error_to_idle(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                error=ProviderError(
                    code=ErrorCode.AUTH,
                    message="Invalid Groq API key",
                    provider="groq",
                    retryable=False,
                    status_code=401,
                )
            )
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(fake_secret_store, groq=groq)

    await orch.start_turn("Trigger auth error")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    assert orch.active_turn is None
    assert [(s["prev_state"], s["state"]) for s in sink.state_changes] == [
        (AssistantState.IDLE, AssistantState.PROCESSING),
        (AssistantState.PROCESSING, AssistantState.ERROR),
        (AssistantState.ERROR, AssistantState.IDLE),
    ]
    assert len(sink.errors) == 1
    assert sink.errors[0]["code"] is ErrorCode.AUTH
    assert len(sink.turn_dones) == 1
    assert sink.turn_dones[0]["cancelled"] is False
    assert sink.turn_dones[0]["message"] is None


async def test_mid_stream_provider_error_resets_and_falls_back_cleanly(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                text_chunks=["Partial ", "never reached"],
                error=ProviderError(
                    code=ErrorCode.RATE_LIMIT,
                    message="Mid-stream interruption",
                    provider="groq",
                    retryable=True,
                    status_code=429,
                ),
                error_after_deltas=1,
            )
        ],
    )
    gemini = FakeAIProvider(
        "gemini",
        responses=[ScriptedResponse(text_chunks=["Clean fallback answer"])],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        gemini=gemini,
        fallback_enabled=True,
    )

    await orch.start_turn("Stream then fail mid-turn")
    await orch.wait_for_active_turn()

    assert fsm.state is AssistantState.IDLE
    assert len(gemini.calls) == 1
    assert len(sink.errors) == 1
    assert sink.errors[0]["code"] is ErrorCode.RATE_LIMIT
    assert len(sink.turn_dones) == 1
    assert sink.turn_dones[0]["fallback_used"] is True
    assert sink.turn_dones[0]["message"] is not None
    # Partial text from aborted Groq stream was cleared rather than spliced
    assert sink.turn_dones[0]["message"].content == "Clean fallback answer"


async def test_immediate_cancel_and_invalid_start_turn_overrides(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[ScriptedResponse(text_chunks=["Delayed"], chunk_delay_sec=0.05)],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(fake_secret_store, groq=groq)

    with pytest.raises(ChampoError) as bad_prov:
        await orch.start_turn("Hello", provider="nonexistent")
    assert bad_prov.value.code is ErrorCode.INVALID_REQUEST

    with pytest.raises(ChampoError) as bad_sess:
        await orch.start_turn("Hello", session_id="sess_does_not_exist")
    assert bad_sess.value.code is ErrorCode.NOT_FOUND

    # Cancel immediately before event loop steps into the turn task
    turn_id, _ = await orch.start_turn("Cancel right away")
    assert await orch.cancel_turn(turn_id) is True
    assert fsm.state is AssistantState.IDLE
    assert orch.active_turn is None
    assert len(sink.turn_dones) == 1
    assert sink.turn_dones[0]["cancelled"] is True
    assert sink.turn_dones[0]["message"] is None

    # clear_thinking_level resets thinking_level back to None on Gemini
    await orch.set_provider(provider="gemini", thinking_level=ThinkingLevel.LOW)
    assert orch.provider_manager.thinking_level is ThinkingLevel.LOW
    await orch.set_provider(clear_thinking_level=True)
    assert orch.provider_manager.thinking_level is None


# ---------------------------------------------------------------------------
# 8. Snapshot schema (bounded messages, active_turn, pending_confirmations, no leaks)
# ---------------------------------------------------------------------------


async def test_build_snapshot_schema_and_security_invariants(
    fake_secret_store: SecretStore,
) -> None:
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(
                text_chunks=["Part A ", "Part B"],
                chunk_delay_sec=0.06,
            ),
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_snap_t2",
                        name="dry_run_admin_action",
                        arguments={"target": "journal"},
                    )
                ]
            ),
            ScriptedResponse(text_chunks=["All done."]),
        ],
    )
    orch, _, _, sink, store, _ = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        enable_dev_tools=True,
    )

    # Seed 4 prior messages including internal provider_metadata
    session = await store.get_or_create_active()
    for i in range(1, 5):
        await store.append_message(
            session.id,
            Message(
                id=f"msg_seed_{i}",
                session_id=session.id,
                role=Role.USER if i % 2 else Role.ASSISTANT,
                content=f"Seed message {i}",
                created_at_ms=1_797_125_000_000 + i,
                provider_metadata={"gemini": {"thought_signature": "TOP_SECRET_THOUGHT_SIG"}},
            ),
        )

    # 1) Bounded messages & zero secret / provider_metadata leakage
    snap = await orch.build_snapshot(message_limit=2)
    assert snap["type"] == "snapshot"
    assert snap["protocol_version"] == 1
    assert snap["state"] == "IDLE"
    assert snap["session_id"] == session.id
    assert snap["active_turn_id"] is None
    assert snap["active_turn"] is None
    assert len(snap["messages"]) == 2
    assert [m["seq"] for m in snap["messages"]] == [3, 4]
    assert snap["has_more_messages"] is True
    assert snap["oldest_seq"] == 3
    assert snap["pending_confirmations"] == []
    assert {k: v for k, v in snap["usage_session"].items() if k != "quotas"} == {
        "requests": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "by_provider": {
            "groq": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
            "gemini": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
        },
    }
    assert set(snap["usage_session"]["quotas"].keys()) == {"groq", "gemini"}

    serialized = json.dumps(snap)
    assert "TOP_SECRET_THOUGHT_SIG" not in serialized
    assert "provider_metadata" not in serialized
    assert "gsk_fake" not in serialized
    assert "AIza_fake" not in serialized
    assert all(p["has_key"] is True for p in snap["providers"])

    # 2) Mid-turn active_turn replay snapshot
    turn_id, _ = await orch.start_turn("Stream for snapshot")
    await asyncio.wait_for(sink.first_chunk_event.wait(), timeout=2.0)

    mid_snap = await orch.build_snapshot()
    assert mid_snap["state"] == "PROCESSING"
    assert mid_snap["active_turn_id"] == turn_id
    assert mid_snap["active_turn"] is not None
    assert mid_snap["active_turn"]["turn_id"] == turn_id
    assert mid_snap["active_turn"]["provider"] == "groq"
    assert mid_snap["active_turn"]["partial_text"].startswith("Part A ")
    assert mid_snap["active_turn"]["last_seq"] >= 1
    await orch.wait_for_active_turn()

    # 3) Mid-confirmation pending_confirmations with recomputed remaining_ms
    turn2_id, _ = await orch.start_turn("Trigger confirmation snapshot")
    await asyncio.wait_for(sink.confirm_requested_event.wait(), timeout=2.0)

    cf_snap = await orch.build_snapshot()
    assert cf_snap["state"] == "EXECUTING"
    assert len(cf_snap["pending_confirmations"]) == 1
    pending = cf_snap["pending_confirmations"][0]
    assert pending["turn_id"] == turn2_id
    assert pending["tool_name"] == "dry_run_admin_action"
    assert pending["tier"] == 2
    assert "type" not in pending
    assert 0 <= pending["remaining_ms"] <= 60_000
    assert pending["remaining_ms"] == max(0, pending["expires_at_ms"] - cf_snap["server_time_ms"])

    assert orch.resolve_confirmation(pending["confirm_id"], True) is True
    await orch.wait_for_active_turn()


# ---------------------------------------------------------------------------
# 9. Phase 2B Voice wake & speech_end orchestration
# ---------------------------------------------------------------------------


class _UnitRecorder(AudioCaptureBackend):
    def is_available(self) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> bytes:
        return pcm16_to_wav(b"\x00\x01" * 160)

    async def abort(self) -> None:
        return None


class _UnitSTTEngine(BaseSTTEngine):
    def __init__(self, text: str = "Hello Champo", engine_id: str = "groq") -> None:
        self.engine_id = engine_id
        self.text = text
        self.received_wavs: list[bytes] = []

    async def is_available(self) -> bool:
        return True

    async def transcribe(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
    ) -> TranscriptResult:
        self.received_wavs.append(wav_bytes)
        return TranscriptResult(
            text=self.text,
            engine=self.engine_id,
            language=language or "en",
            duration_ms=250,
        )


class _UnitTTSEngine(BaseTTSEngine):
    def __init__(self, block_event: asyncio.Event | None = None) -> None:
        self._block_event = block_event
        self.stop_calls = 0
        self.spoken: list[str] = []
        self.started = asyncio.Event()

    def is_available(self) -> bool:
        return True

    async def speak_sentence(self, text: str) -> None:
        self.spoken.append(text)
        self.started.set()
        if self._block_event is not None:
            await self._block_event.wait()

    async def stop(self) -> None:
        self.stop_calls += 1
        if self._block_event is not None:
            self._block_event.set()


class _UnitDucker(AudioDucker):
    async def duck(self, factor: float = 0.25) -> None:
        return None

    async def restore(self) -> None:
        return None


def _make_unit_voice_controller(
    *,
    transcript_text: str = "Hello Champo",
    tts_block_event: asyncio.Event | None = None,
) -> tuple[VoiceController, _UnitSTTEngine, _UnitTTSEngine]:
    stt_engine = _UnitSTTEngine(text=transcript_text)
    tts_engine = _UnitTTSEngine(block_event=tts_block_event)
    vc = VoiceController(
        recorder=_UnitRecorder(),
        stt_manager=STTManager(local=None, groq=stt_engine, mode=STTMode.GROQ),
        tts_engine=tts_engine,
        ducker=_UnitDucker(),
        tts_enabled=True,
        ducking_enabled=False,
    )
    return vc, stt_engine, tts_engine


async def test_handle_voice_wake_from_idle_error_speaking_and_busy(
    fake_secret_store: SecretStore,
) -> None:
    block = asyncio.Event()
    vc, _, tts = _make_unit_voice_controller(tts_block_event=block)
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(text_chunks=["Speaking reply."]),
            ScriptedResponse(text_chunks=["Busy ", "turn."], chunk_delay_sec=0.08),
        ],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        voice_controller=vc,
    )

    # 1) IDLE -> LISTENING
    res = await orch.handle_voice_wake(wake_word="hey_champo", confidence=0.91)
    assert res == {"listening": True, "wake_word": "hey_champo", "confidence": 0.91}
    assert fsm.state is AssistantState.LISTENING
    assert sink.voice_wakes[-1] == {"wake_word": "hey_champo", "confidence": 0.91}

    # 2) ERROR -> IDLE -> LISTENING recovery
    await fsm.transition(AssistantState.ERROR, reason="test_error")
    res_err = await orch.handle_voice_wake(wake_word="hey_champo", confidence=0.88)
    assert res_err == {"listening": True, "wake_word": "hey_champo", "confidence": 0.88}
    assert fsm.state is AssistantState.LISTENING

    # 3) SPEAKING -> instant barge-in -> LISTENING
    await fsm.transition(AssistantState.IDLE, reason="reset_for_speak")
    await orch.start_turn("Speak to me", speak_reply=True)
    await asyncio.wait_for(tts.started.wait(), timeout=2.0)
    assert fsm.state is AssistantState.SPEAKING

    res_barge = await orch.handle_voice_wake(wake_word="hey_champo", confidence=0.95)
    assert res_barge == {"listening": True, "wake_word": "hey_champo", "confidence": 0.95}
    assert fsm.state is AssistantState.LISTENING
    assert tts.stop_calls >= 1

    # 4) PROCESSING -> BUSY
    await fsm.transition(AssistantState.IDLE, reason="reset_for_busy")
    sink.first_chunk_event.clear()
    await orch.start_turn("Hold on")
    await asyncio.wait_for(sink.first_chunk_event.wait(), timeout=2.0)

    with pytest.raises(ChampoError) as exc_info:
        await orch.handle_voice_wake()
    assert exc_info.value.code is ErrorCode.BUSY
    await orch.wait_for_active_turn()


async def test_handle_voice_speech_end_valid_empty_invalid_and_no_voice(
    fake_secret_store: SecretStore,
) -> None:
    # 1) No voice_controller -> NOT_FOUND
    orch_nv, _, _, _, _, _ = _build_orchestrator(fake_secret_store)
    with pytest.raises(ChampoError) as err_nv:
        await orch_nv.handle_voice_speech_end(audio_wav_b64="UklGRg==")
    assert err_nv.value.code is ErrorCode.NOT_FOUND

    # 2) Valid base64 WAV -> LISTENING -> IDLE -> transcript -> spoken turn
    vc, stt, tts = _make_unit_voice_controller(transcript_text="What time is it?")
    groq = FakeAIProvider(
        "groq",
        responses=[ScriptedResponse(text_chunks=["It is noon, sir."])],
    )
    orch, _, _, sink, _, fsm = _build_orchestrator(
        fake_secret_store,
        groq=groq,
        voice_controller=vc,
    )
    await orch.handle_voice_wake()
    assert fsm.state is AssistantState.LISTENING

    wav_bytes = pcm16_to_wav(b"\x00\x01" * 160)
    wav_b64 = base64.b64encode(wav_bytes).decode("ascii")
    res = await orch.handle_voice_speech_end(audio_wav_b64=wav_b64, duration_ms=1200)
    assert res["text"] == "What time is it?"
    assert res["engine"] == "groq"
    assert isinstance(res["turn_id"], str)
    assert isinstance(res["session_id"], str)
    assert stt.received_wavs == [wav_bytes]
    assert len(sink.voice_transcripts) == 1
    assert sink.voice_transcripts[0].text == "What time is it?"

    await orch.wait_for_active_turn()
    await vc.wait_until_spoken()
    assert tts.spoken == ["It is noon, sir."]
    assert fsm.state is AssistantState.IDLE

    # 3) Empty transcript -> no turn launched
    stt.text = "   "
    await orch.handle_voice_wake()
    empty_res = await orch.handle_voice_speech_end(audio_wav_b64=wav_b64, duration_ms=400)
    assert empty_res == {
        "text": "",
        "engine": "groq",
        "turn_id": None,
        "session_id": None,
    }
    assert fsm.state is AssistantState.IDLE

    # 4) Invalid base64 or empty payload -> INVALID_REQUEST
    with pytest.raises(ChampoError) as err_bad:
        await orch.handle_voice_speech_end(audio_wav_b64="!!!not-base64!!!")
    assert err_bad.value.code is ErrorCode.INVALID_REQUEST

    with pytest.raises(ChampoError) as err_empty:
        await orch.handle_voice_speech_end(audio_wav_b64="")
    assert err_empty.value.code is ErrorCode.INVALID_REQUEST
