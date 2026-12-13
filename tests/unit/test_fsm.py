"""Unit tests for AssistantFSM state transitions and async listener dispatch."""

from __future__ import annotations

import pytest

from champo.core.errors import InvalidStateTransitionError
from champo.core.fsm import AssistantFSM
from champo.core.models import AssistantState


async def test_phase1_happy_path_transitions_and_listeners() -> None:
    fsm = AssistantFSM()
    assert fsm.state is AssistantState.IDLE

    events: list[tuple[AssistantState, AssistantState, str | None, str, AssistantState]] = []

    async def on_change(
        prev_state: AssistantState,
        new_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        events.append((prev_state, new_state, turn_id, reason, fsm.state))

    fsm.add_listener(on_change)

    await fsm.transition(AssistantState.PROCESSING, turn_id="turn_01", reason="user_prompt")
    await fsm.transition(AssistantState.EXECUTING, turn_id="turn_01", reason="tool_call")
    await fsm.transition(AssistantState.PROCESSING, turn_id="turn_01", reason="tool_complete")
    await fsm.transition(AssistantState.IDLE, turn_id="turn_01", reason="turn_done")

    assert fsm.state is AssistantState.IDLE
    assert events == [
        (
            AssistantState.IDLE,
            AssistantState.PROCESSING,
            "turn_01",
            "user_prompt",
            AssistantState.PROCESSING,
        ),
        (
            AssistantState.PROCESSING,
            AssistantState.EXECUTING,
            "turn_01",
            "tool_call",
            AssistantState.EXECUTING,
        ),
        (
            AssistantState.EXECUTING,
            AssistantState.PROCESSING,
            "turn_01",
            "tool_complete",
            AssistantState.PROCESSING,
        ),
        (
            AssistantState.PROCESSING,
            AssistantState.IDLE,
            "turn_01",
            "turn_done",
            AssistantState.IDLE,
        ),
    ]


async def test_executing_can_return_directly_to_idle_on_cancel() -> None:
    fsm = AssistantFSM()
    await fsm.transition(AssistantState.PROCESSING, turn_id="t1")
    await fsm.transition(AssistantState.EXECUTING, turn_id="t1")
    await fsm.transition(AssistantState.IDLE, turn_id="t1", reason="cancelled")
    assert fsm.state is AssistantState.IDLE


async def test_phase2_voice_and_barge_in_transitions_are_allowed() -> None:
    fsm = AssistantFSM()

    # Wake word -> listen -> cancel back to idle
    await fsm.transition(AssistantState.LISTENING, reason="wake")
    await fsm.transition(AssistantState.IDLE, reason="silence_timeout")
    assert fsm.state is AssistantState.IDLE

    # Listen -> process -> speak -> barge-in back to listening -> process -> speak -> idle
    await fsm.transition(AssistantState.LISTENING, reason="wake")
    await fsm.transition(AssistantState.PROCESSING, turn_id="t2", reason="transcript")
    await fsm.transition(AssistantState.SPEAKING, turn_id="t2", reason="tts_start")
    await fsm.transition(AssistantState.LISTENING, turn_id="t2", reason="barge_in")
    await fsm.transition(AssistantState.PROCESSING, turn_id="t3", reason="transcript")
    await fsm.transition(AssistantState.SPEAKING, turn_id="t3", reason="tts_start")
    await fsm.transition(AssistantState.IDLE, turn_id="t3", reason="tts_done")
    assert fsm.state is AssistantState.IDLE


@pytest.mark.parametrize(
    "start_state",
    [
        AssistantState.IDLE,
        AssistantState.LISTENING,
        AssistantState.PROCESSING,
        AssistantState.SPEAKING,
        AssistantState.EXECUTING,
    ],
)
async def test_any_non_error_state_transitions_to_error_and_recovers_to_idle(
    start_state: AssistantState,
) -> None:
    fsm = AssistantFSM(initial_state=start_state)
    await fsm.transition(AssistantState.ERROR, reason="boom")
    assert fsm.state is AssistantState.ERROR

    await fsm.transition(AssistantState.IDLE, reason="recovered")
    assert fsm.state is AssistantState.IDLE


async def test_self_transition_is_idempotent_without_firing_listeners() -> None:
    fsm = AssistantFSM()
    called = 0

    async def on_change(
        prev_state: AssistantState,
        new_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        nonlocal called
        called += 1

    fsm.add_listener(on_change)

    result = await fsm.transition(AssistantState.IDLE, reason="noop")
    assert result is AssistantState.IDLE
    assert called == 0


@pytest.mark.parametrize(
    ("start_state", "target_state"),
    [
        (AssistantState.IDLE, AssistantState.EXECUTING),
        (AssistantState.IDLE, AssistantState.SPEAKING),
        (AssistantState.LISTENING, AssistantState.EXECUTING),
        (AssistantState.LISTENING, AssistantState.SPEAKING),
        (AssistantState.EXECUTING, AssistantState.LISTENING),
        (AssistantState.EXECUTING, AssistantState.SPEAKING),
        (AssistantState.SPEAKING, AssistantState.PROCESSING),
        (AssistantState.SPEAKING, AssistantState.EXECUTING),
        (AssistantState.ERROR, AssistantState.PROCESSING),
        (AssistantState.ERROR, AssistantState.EXECUTING),
        (AssistantState.ERROR, AssistantState.LISTENING),
        (AssistantState.ERROR, AssistantState.SPEAKING),
    ],
)
async def test_invalid_transitions_raise_and_preserve_state(
    start_state: AssistantState,
    target_state: AssistantState,
) -> None:
    fsm = AssistantFSM(initial_state=start_state)
    called = 0

    async def on_change(
        prev_state: AssistantState,
        new_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        nonlocal called
        called += 1

    fsm.add_listener(on_change)
    assert fsm.can_transition(target_state) is False

    with pytest.raises(InvalidStateTransitionError) as exc_info:
        await fsm.transition(target_state, turn_id="t_bad", reason="invalid")

    assert exc_info.value.from_state is start_state
    assert exc_info.value.to_state is target_state
    assert fsm.state is start_state
    assert called == 0


async def test_remove_listener_stops_future_notifications() -> None:
    fsm = AssistantFSM()
    seen: list[AssistantState] = []

    async def on_change(
        prev_state: AssistantState,
        new_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        seen.append(new_state)

    fsm.add_listener(on_change)
    await fsm.transition(AssistantState.PROCESSING)
    fsm.remove_listener(on_change)
    await fsm.transition(AssistantState.IDLE)

    assert seen == [AssistantState.PROCESSING]
