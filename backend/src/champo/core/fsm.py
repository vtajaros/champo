"""Validated finite state machine for CHAMPO's authoritative AssistantState."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from champo.core.errors import InvalidStateTransitionError
from champo.core.models import AssistantState

StateListener = Callable[
    [AssistantState, AssistantState, str | None, str],
    Awaitable[None],
]

_ALLOWED_TRANSITIONS: dict[AssistantState, frozenset[AssistantState]] = {
    AssistantState.IDLE: frozenset(
        {
            AssistantState.PROCESSING,
            AssistantState.LISTENING,
            AssistantState.ERROR,
        }
    ),
    AssistantState.LISTENING: frozenset(
        {
            AssistantState.PROCESSING,
            AssistantState.IDLE,
            AssistantState.ERROR,
        }
    ),
    AssistantState.PROCESSING: frozenset(
        {
            AssistantState.EXECUTING,
            AssistantState.SPEAKING,
            AssistantState.IDLE,
            AssistantState.ERROR,
        }
    ),
    AssistantState.EXECUTING: frozenset(
        {
            AssistantState.PROCESSING,
            AssistantState.IDLE,
            AssistantState.ERROR,
        }
    ),
    AssistantState.SPEAKING: frozenset(
        {
            AssistantState.IDLE,
            AssistantState.LISTENING,
            AssistantState.ERROR,
        }
    ),
    AssistantState.ERROR: frozenset(
        {
            AssistantState.IDLE,
        }
    ),
}


class AssistantFSM:
    """Enforces valid AssistantState transitions and notifies async listeners."""

    def __init__(self, initial_state: AssistantState = AssistantState.IDLE) -> None:
        self._state = initial_state
        self._listeners: list[StateListener] = []

    @property
    def state(self) -> AssistantState:
        """Return the current authoritative assistant state."""
        return self._state

    def add_listener(self, listener: StateListener) -> None:
        """Register an async listener invoked on every state change."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: StateListener) -> None:
        """Unregister a previously registered listener if present."""
        if listener in self._listeners:
            self._listeners.remove(listener)

    def can_transition(self, to_state: AssistantState) -> bool:
        """Return True if transitioning from current state to to_state is valid."""
        if to_state is self._state:
            return True
        return to_state in _ALLOWED_TRANSITIONS[self._state]

    async def transition(
        self,
        to_state: AssistantState,
        *,
        turn_id: str | None = None,
        reason: str = "",
    ) -> AssistantState:
        """Transition to to_state, rejecting invalid edges and notifying listeners."""
        prev_state = self._state
        if to_state is prev_state:
            return prev_state

        if to_state not in _ALLOWED_TRANSITIONS[prev_state]:
            raise InvalidStateTransitionError(prev_state, to_state)

        self._state = to_state
        for listener in tuple(self._listeners):
            await listener(prev_state, to_state, turn_id, reason)
        return to_state
