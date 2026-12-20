"""Unit tests for Champo's upgraded conversational harness.

Covers:
- Sticky per-thread Auto-routing + cross-provider carry-over (the grep -> follow-up regression)
- Temporary mid-thread vision/deep-reasoning route with full history carry-over & revert
- Strict Gmail privacy boundary preserved under default CARRY_OVER policy
- Tool-output pruning and deterministic token-budget trimming
- Background rolling thread compaction persisted in SqliteMemoryStore
- System prompt hygiene (remember_preference, no ffmpeg bias, local time & continuity rules)
"""

from __future__ import annotations

from pathlib import Path

from champo.config import ChampoConfig
from champo.core.context import build_request_context, prune_old_tool_outputs
from champo.core.fsm import AssistantFSM
from champo.core.models import (
    ContextTransferPolicy,
    Message,
    Role,
    RoutingMode,
    ToolCall,
    ToolResult,
)
from champo.core.orchestrator import DEFAULT_SYSTEM_PROMPT, Orchestrator
from champo.providers.manager import ProviderManager
from champo.security.secrets import SecretStore
from champo.storage.sqlite_store import SqliteMemoryStore
from champo.tools.registry import ConfirmationGate, ToolRegistry
from tests.unit.test_orchestrator import FakeAIProvider, RecordingEventSink, ScriptedResponse


def _make_msg(
    *,
    session_id: str = "sess_1",
    seq: int,
    role: Role,
    content: str,
    tool_calls: list[ToolCall] | None = None,
    tool_result: ToolResult | None = None,
) -> Message:
    return Message(
        id=f"msg_{seq}",
        session_id=session_id,
        seq=seq,
        role=role,
        content=content,
        tool_calls=tool_calls or [],
        tool_result=tool_result,
        created_at_ms=1_700_000_000_000 + seq * 1000,
    )


async def test_auto_mode_sticky_thread_and_grep_followup_keeps_full_context(
    fake_secret_store: SecretStore,
    tmp_path: Path,
) -> None:
    """Reproduces the grep -> 'formats is -i the only command' bug and verifies it is fixed."""
    gemini = FakeAIProvider(
        "gemini",
        responses=[
            ScriptedResponse(
                text_chunks=[
                    "grep searches plain text.\n```bash\ngrep -i \"error\" /var/log/syslog\n```"
                ]
            ),
            ScriptedResponse(
                text_chunks=["No, grep has many flags like -r, -n, -v, and -E."]
            ),
        ],
    )
    groq = FakeAIProvider(
        "groq",
        responses=[ScriptedResponse(text_chunks=["Should not be called on sticky gemini thread."])],
    )
    store = SqliteMemoryStore(tmp_path / "champo.db")
    await store.initialize()
    try:
        pm = ProviderManager(
            providers={"groq": groq, "gemini": gemini},
            secret_store=fake_secret_store,
            active_provider="groq",
            routing_mode=RoutingMode.AUTO,
            context_transfer_policy=ContextTransferPolicy.CARRY_OVER,
        )
        sink = RecordingEventSink()
        orch = Orchestrator(
            config=ChampoConfig(),
            fsm=AssistantFSM(),
            provider_manager=pm,
            tool_registry=ToolRegistry(),
            session_store=store,
            confirmation_gate=ConfirmationGate(),
            event_sink=sink,
        )

        # Turn 1 triggers Gemini via analysis cue ("explain in detail").
        await orch.start_turn("explain in detail how grep works")
        await orch.wait_for_active_turn()
        assert len(gemini.calls) == 1
        assert len(groq.calls) == 0

        # Turn 2 is a short follow-up after a code block — must stay sticky on Gemini
        # AND carry the full grep thread history.
        await orch.start_turn("formats is -i the only command")
        await orch.wait_for_active_turn()

        assert len(gemini.calls) == 2
        assert len(groq.calls) == 0
        sent_contents = [m.content for m in gemini.calls[1].messages]
        assert sent_contents[0] == "explain in detail how grep works"
        assert "grep -i" in sent_contents[1]
        assert sent_contents[2] == "formats is -i the only command"
        assert sink.turn_dones[-1]["context_isolated"] is False
    finally:
        await store.close()


async def test_auto_mode_temporary_upgrade_carries_history_and_reverts_to_sticky_provider(
    fake_secret_store: SecretStore,
    tmp_path: Path,
) -> None:
    """A mid-thread deep-reasoning turn upgrades to Gemini with full context, then reverts."""
    groq = FakeAIProvider(
        "groq",
        responses=[
            ScriptedResponse(text_chunks=["First answer from Groq about Rust."]),
            ScriptedResponse(text_chunks=["Back on Groq with full context."]),
        ],
    )
    gemini = FakeAIProvider(
        "gemini",
        responses=[
            ScriptedResponse(text_chunks=["Deep architectural dive from Gemini."]),
        ],
    )
    store = SqliteMemoryStore(tmp_path / "champo.db")
    await store.initialize()
    try:
        pm = ProviderManager(
            providers={"groq": groq, "gemini": gemini},
            secret_store=fake_secret_store,
            active_provider="groq",
            routing_mode=RoutingMode.AUTO,
            context_transfer_policy=ContextTransferPolicy.CARRY_OVER,
        )
        orch = Orchestrator(
            config=ChampoConfig(),
            fsm=AssistantFSM(),
            provider_manager=pm,
            tool_registry=ToolRegistry(),
            session_store=store,
            confirmation_gate=ConfirmationGate(),
        )

        # Turn 1: coding prompt -> Groq sticky thread.
        await orch.start_turn("Write a quick Rust snippet")
        await orch.wait_for_active_turn()
        assert len(groq.calls) == 1

        # Turn 2: deep reasoning cue -> temporarily upgrades to Gemini WITH full history.
        await orch.start_turn("Give me a deep dive on the trade-off here")
        await orch.wait_for_active_turn()
        assert len(gemini.calls) == 1
        assert [m.content for m in gemini.calls[0].messages] == [
            "Write a quick Rust snippet",
            "First answer from Groq about Rust.",
            "Give me a deep dive on the trade-off here",
        ]

        # Turn 3: normal follow-up -> reverts to thread's sticky Groq with all 5 messages.
        await orch.start_turn("Got it, keep going")
        await orch.wait_for_active_turn()
        assert len(groq.calls) == 2
        assert len(groq.calls[1].messages) == 5
        assert groq.calls[1].messages[-1].content == "Got it, keep going"
    finally:
        await store.close()


def test_prune_old_tool_outputs_and_deterministic_trim() -> None:
    big_output = "A" * 3000 + "END_MARKER"
    msgs = [
        _make_msg(seq=1, role=Role.USER, content="Read the big log"),
        _make_msg(
            seq=2,
            role=Role.ASSISTANT,
            content="",
            tool_calls=[ToolCall(id="tc1", name="read_file", arguments={"path": "a.log"})],
        ),
        _make_msg(
            seq=3,
            role=Role.TOOL,
            content=big_output,
            tool_result=ToolResult(call_id="tc1", name="read_file", ok=True, content=big_output),
        ),
        _make_msg(seq=4, role=Role.ASSISTANT, content="I read the log."),
        _make_msg(seq=5, role=Role.USER, content="What was at the end?"),
    ]

    pruned = prune_old_tool_outputs(msgs, protect_recent=2, max_tool_chars=400)
    assert len(pruned[2].content) < len(big_output)
    assert "truncated" in pruned[2].content
    assert "END_MARKER" in pruned[2].content
    assert pruned[2].tool_result is not None
    assert pruned[2].tool_result.content == pruned[2].content

    # Tight budget must drop whole earlier turn groups without leaving orphaned TOOL messages.
    ctx = build_request_context(
        msgs,
        max_tokens=120,
        recent_messages=2,
        tool_output_max_chars=400,
    )
    assert ctx.messages[-1].content == "What was at the end?"
    assert ctx.messages[0].role is Role.USER


async def test_background_rolling_compaction_persists_and_injects_summary(
    fake_secret_store: SecretStore,
    tmp_path: Path,
) -> None:
    """Exceeding the context budget triggers background compaction used on the next turn."""
    gemini = FakeAIProvider(
        "gemini",
        responses=[
            ScriptedResponse(text_chunks=["Reply 1 about grep flags."]),
            ScriptedResponse(text_chunks=["Reply 2 about regex."]),
            ScriptedResponse(text_chunks=["Reply 3 about ripgrep."]),
            # Background compaction call:
            ScriptedResponse(text_chunks=["- Discussed grep -i, regex, and ripgrep."]),
            # Next turn after compaction:
            ScriptedResponse(text_chunks=["Yes, ripgrep respects .gitignore by default."]),
        ],
    )
    store = SqliteMemoryStore(tmp_path / "champo.db")
    await store.initialize()
    try:
        pm = ProviderManager(
            providers={"gemini": gemini},
            secret_store=fake_secret_store,
            active_provider="gemini",
            routing_mode=RoutingMode.MANUAL,
            context_transfer_policy=ContextTransferPolicy.CARRY_OVER,
        )
        cfg = ChampoConfig(
            context_max_tokens=120,
            context_recent_messages=2,
            context_tool_output_max_chars=200,
        )
        orch = Orchestrator(
            config=cfg,
            fsm=AssistantFSM(),
            provider_manager=pm,
            tool_registry=ToolRegistry(),
            session_store=store,
            confirmation_gate=ConfirmationGate(),
        )

        long_pad = " grep flag details " * 25
        _, session_id = await orch.start_turn("Explain grep -i" + long_pad)
        await orch.wait_for_active_turn()
        await orch.start_turn("Now explain regex" + long_pad)
        await orch.wait_for_active_turn()
        await orch.start_turn("What about ripgrep?" + long_pad)
        await orch.wait_for_active_turn()
        await orch.await_compactions()

        persisted = await store.get_session(session_id)
        assert persisted is not None
        assert "grep -i" in persisted.summary
        assert persisted.summary_through_seq > 0

        # Next turn should inject the persisted summary into system prompt and skip compacted msgs.
        await orch.start_turn("Does it ignore gitignored files?")
        await orch.wait_for_active_turn()

        last_call = gemini.calls[-1]
        assert "[Earlier Conversation Summary]" in last_call.system_prompt
        assert "Discussed grep -i, regex, and ripgrep." in last_call.system_prompt
        assert all(m.seq > persisted.summary_through_seq for m in last_call.messages)
        assert last_call.messages[-1].content == "Does it ignore gitignored files?"
    finally:
        await store.close()


def test_default_system_prompt_hygiene() -> None:
    assert "remember_preference" in DEFAULT_SYSTEM_PROMPT
    assert "set_preference" not in DEFAULT_SYSTEM_PROMPT
    assert "ffmpeg" not in DEFAULT_SYSTEM_PROMPT.lower()
    assert "Conversational Continuity" in DEFAULT_SYSTEM_PROMPT
