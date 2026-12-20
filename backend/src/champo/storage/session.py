"""SessionStore protocol and Phase 1 in-memory implementation."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from champo.core.errors import ChampoError, ErrorCode
from champo.core.models import Message, Session


def _default_now_ms() -> int:
    return int(time.time() * 1000)


@runtime_checkable
class SessionStore(Protocol):
    """Async persistence seam for sessions and append-only messages (Phase 4 SQLite swap)."""

    async def get_or_create_active(self) -> Session: ...

    async def create_session(self, provider_scope: str | None = None) -> Session: ...

    async def get_session(self, session_id: str) -> Session | None: ...

    async def set_provider_scope(
        self,
        session_id: str,
        provider_scope: str | None,
    ) -> Session: ...

    async def update_summary(
        self,
        session_id: str,
        summary: str,
        summary_through_seq: int,
    ) -> Session: ...

    async def append_message(self, session_id: str, message: Message) -> Message: ...

    async def list_messages(
        self,
        session_id: str,
        *,
        limit: int = 50,
        before_seq: int | None = None,
    ) -> tuple[list[Message], bool]: ...

    async def reset_session(self, provider_scope: str | None = None) -> Session: ...


class InMemorySessionStore:
    """In-memory SessionStore keeping append-only immutable message copies."""

    def __init__(self, *, now_ms: Callable[[], int] = _default_now_ms) -> None:
        self._now_ms = now_ms
        self._sessions: dict[str, Session] = {}
        self._messages: dict[str, list[Message]] = {}
        self._seq_counters: dict[str, int] = {}
        self._active_session_id: str | None = None

    async def get_or_create_active(self) -> Session:
        """Return the current active session, creating one if none exists."""
        if self._active_session_id is not None:
            active = self._sessions.get(self._active_session_id)
            if active is not None:
                return active.model_copy(deep=True)

        created = await self.create_session()
        self._active_session_id = created.id
        return created

    async def create_session(self, provider_scope: str | None = None) -> Session:
        """Create and persist a new session without altering the active pointer."""
        now = self._now_ms()
        session = Session(
            id=f"sess_{uuid.uuid4().hex[:12]}",
            provider_scope=provider_scope,
            created_at_ms=now,
            updated_at_ms=now,
        )
        self._sessions[session.id] = session
        self._messages[session.id] = []
        self._seq_counters[session.id] = 0
        return session.model_copy(deep=True)

    async def get_session(self, session_id: str) -> Session | None:
        """Fetch a session by ID, or None if not found."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        return session.model_copy(deep=True)

    async def set_provider_scope(
        self,
        session_id: str,
        provider_scope: str | None,
    ) -> Session:
        """Update the provider scope of an existing session."""
        session = self._sessions.get(session_id)
        if session is None:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")

        updated = session.model_copy(
            update={
                "provider_scope": provider_scope,
                "updated_at_ms": self._now_ms(),
            },
            deep=True,
        )
        self._sessions[session_id] = updated
        return updated.model_copy(deep=True)

    async def update_summary(
        self,
        session_id: str,
        summary: str,
        summary_through_seq: int,
    ) -> Session:
        """Update the rolling conversation summary and watermark seq for a session."""
        session = self._sessions.get(session_id)
        if session is None:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")

        updated = session.model_copy(
            update={
                "summary": summary,
                "summary_through_seq": summary_through_seq,
                "updated_at_ms": self._now_ms(),
            },
            deep=True,
        )
        self._sessions[session_id] = updated
        return updated.model_copy(deep=True)

    async def append_message(self, session_id: str, message: Message) -> Message:
        """Append an immutable message copy with monotonic per-session seq starting at 1."""
        session = self._sessions.get(session_id)
        if session is None:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")

        if message.session_id != session_id:
            raise ChampoError(
                ErrorCode.INVALID_REQUEST,
                f"Message session_id '{message.session_id}' does not match '{session_id}'",
            )

        next_seq = self._seq_counters[session_id] + 1
        self._seq_counters[session_id] = next_seq

        stored = message.model_copy(update={"seq": next_seq}, deep=True)
        self._messages[session_id].append(stored)
        self._sessions[session_id] = session.model_copy(
            update={"updated_at_ms": self._now_ms()},
            deep=True,
        )
        return stored.model_copy(deep=True)

    async def list_messages(
        self,
        session_id: str,
        *,
        limit: int = 50,
        before_seq: int | None = None,
    ) -> tuple[list[Message], bool]:
        """Return up to limit messages in ascending seq order and whether older messages exist."""
        if session_id not in self._sessions:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")
        if limit <= 0:
            raise ChampoError(ErrorCode.INVALID_REQUEST, "limit must be a positive integer")

        rows = self._messages[session_id]
        eligible = rows if before_seq is None else [m for m in rows if m.seq < before_seq]

        if len(eligible) > limit:
            window = eligible[-limit:]
            has_more = True
        else:
            window = eligible
            has_more = False

        return [m.model_copy(deep=True) for m in window], has_more

    async def reset_session(self, provider_scope: str | None = None) -> Session:
        """Start a fresh session and make it the active session."""
        fresh = await self.create_session(provider_scope=provider_scope)
        self._active_session_id = fresh.id
        return fresh
