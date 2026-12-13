"""Unit tests for SqliteMemoryStore (Phase 4 persistent SQLite + FTS5 memory)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from champo.core.errors import ChampoError, ErrorCode
from champo.core.models import Message, Role, ToolCall, ToolResult
from champo.storage.session import SessionStore
from champo.storage.sqlite_store import MemorySearchHit, ReminderRecord, SqliteMemoryStore


def _make_message(
    *,
    msg_id: str,
    session_id: str,
    role: Role = Role.USER,
    content: str = "hello",
    created_at_ms: int = 1_700_000_000_000,
    provider: str | None = None,
    model: str | None = None,
    tool_calls: list[ToolCall] | None = None,
    tool_result: ToolResult | None = None,
    provider_metadata: dict[str, object] | None = None,
) -> Message:
    return Message(
        id=msg_id,
        session_id=session_id,
        role=role,
        content=content,
        provider=provider,
        model=model,
        tool_calls=list(tool_calls or []),
        tool_result=tool_result,
        created_at_ms=created_at_ms,
        provider_metadata=dict(provider_metadata or {}),
    )


async def test_initialize_creates_db_with_0600_permissions_and_implements_protocol(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "nested" / "champo.db"
    store = SqliteMemoryStore(db_path=db_path)
    assert isinstance(store, SessionStore)

    await store.initialize()
    try:
        assert db_path.is_file()
        mode = stat.S_IMODE(os.stat(db_path).st_mode)
        assert mode == 0o600
    finally:
        await store.close()


async def test_active_session_and_messages_persist_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "champo.db"
    clock = [1000]

    store1 = SqliteMemoryStore(db_path=db_path, now_ms=lambda: clock[0])
    await store1.initialize()
    try:
        s1 = await store1.get_or_create_active()
        assert s1.created_at_ms == 1000

        clock[0] = 1500
        await store1.set_provider_scope(s1.id, "gemini")

        clock[0] = 2000
        m1 = await store1.append_message(
            s1.id,
            _make_message(
                msg_id="m1",
                session_id=s1.id,
                role=Role.USER,
                content="Remember my Arch Hyprland setup",
                created_at_ms=2000,
            ),
        )
        m2 = await store1.append_message(
            s1.id,
            _make_message(
                msg_id="m2",
                session_id=s1.id,
                role=Role.ASSISTANT,
                content="Calling time tool",
                provider="gemini",
                model="gemini-3.5-flash-lite",
                created_at_ms=2000,
                tool_calls=[
                    ToolCall(
                        id="tc_1",
                        name="get_current_time",
                        arguments={"timezone": "UTC"},
                        provider_metadata={"gemini": {"thought_signature": "sig_call_abc"}},
                    )
                ],
                provider_metadata={"gemini": {"thought_signature": "sig_msg_xyz"}},
            ),
        )
        m3 = await store1.append_message(
            s1.id,
            _make_message(
                msg_id="m3",
                session_id=s1.id,
                role=Role.TOOL,
                content="2026-12-13T09:00:00+00:00",
                provider="gemini",
                model="gemini-3.5-flash-lite",
                created_at_ms=2000,
                tool_result=ToolResult(
                    call_id="tc_1",
                    name="get_current_time",
                    ok=True,
                    content="2026-12-13T09:00:00+00:00",
                    metadata={"timezone": "UTC"},
                ),
            ),
        )
        assert [m1.seq, m2.seq, m3.seq] == [1, 2, 3]
    finally:
        await store1.close()

    # Reopen the same SQLite DB as a fresh daemon instance.
    store2 = SqliteMemoryStore(db_path=db_path, now_ms=lambda: clock[0])
    await store2.initialize()
    try:
        resumed = await store2.get_or_create_active()
        assert resumed.id == s1.id
        assert resumed.provider_scope == "gemini"

        msgs, has_more = await store2.list_messages(resumed.id)
        assert has_more is False
        assert [m.seq for m in msgs] == [1, 2, 3]
        assert msgs[0].content == "Remember my Arch Hyprland setup"
        assert msgs[1].provider_metadata == {"gemini": {"thought_signature": "sig_msg_xyz"}}
        assert len(msgs[1].tool_calls) == 1
        assert msgs[1].tool_calls[0].provider_metadata == {
            "gemini": {"thought_signature": "sig_call_abc"}
        }
        assert msgs[2].tool_result is not None
        assert msgs[2].tool_result.call_id == "tc_1"
        assert msgs[2].tool_result.metadata == {"timezone": "UTC"}

        # Appending after restart continues monotonic seq at 4.
        m4 = await store2.append_message(
            resumed.id,
            _make_message(
                msg_id="m4",
                session_id=resumed.id,
                role=Role.ASSISTANT,
                content="It is 09:00 UTC.",
                created_at_ms=2500,
            ),
        )
        assert m4.seq == 4

        sessions = await store2.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["id"] == resumed.id
        assert sessions[0]["title"] == "Remember my Arch Hyprland setup"
        assert sessions[0]["is_active"] is True
        assert sessions[0]["message_count"] == 4
    finally:
        await store2.close()


async def test_session_management_reset_list_switch_delete_and_pagination(tmp_path: Path) -> None:
    clock = [100]
    store = SqliteMemoryStore(db_path=tmp_path / "champo.db", now_ms=lambda: clock[0])
    await store.initialize()
    try:
        s1 = await store.get_or_create_active()
        for idx in range(1, 7):
            clock[0] += 10
            await store.append_message(
                s1.id,
                _make_message(
                    msg_id=f"s1_m{idx}",
                    session_id=s1.id,
                    role=Role.USER if idx % 2 else Role.ASSISTANT,
                    content=f"message {idx}",
                    created_at_ms=clock[0],
                ),
            )

        # Pagination: latest 2 -> seq 5, 6 with has_more=True.
        p1, more1 = await store.list_messages(s1.id, limit=2)
        assert [m.seq for m in p1] == [5, 6]
        assert more1 is True

        p2, more2 = await store.list_messages(s1.id, limit=2, before_seq=p1[0].seq)
        assert [m.seq for m in p2] == [3, 4]
        assert more2 is True

        p3, more3 = await store.list_messages(s1.id, limit=2, before_seq=p2[0].seq)
        assert [m.seq for m in p3] == [1, 2]
        assert more3 is False

        # Reset creates a new active session while keeping s1 intact.
        clock[0] += 100
        s2 = await store.reset_session(provider_scope="groq")
        assert s2.id != s1.id
        assert (await store.get_or_create_active()).id == s2.id

        sessions = await store.list_sessions(limit=10)
        assert [s["id"] for s in sessions] == [s2.id, s1.id]
        assert sessions[0]["is_active"] is True
        assert sessions[1]["is_active"] is False
        assert sessions[1]["message_count"] == 6

        # Switch back to s1.
        switched = await store.switch_session(s1.id)
        assert switched.id == s1.id
        assert (await store.get_or_create_active()).id == s1.id

        with pytest.raises(KeyError):
            await store.switch_session("sess_does_not_exist")

        # Delete active session s1 -> cascades messages & activates remaining session s2.
        assert await store.delete_session(s1.id) is True
        assert await store.delete_session(s1.id) is False
        assert await store.get_session(s1.id) is None
        active_after_delete = await store.get_or_create_active()
        assert active_after_delete.id == s2.id

        # Deleting the last session ensures a fresh active session still exists.
        assert await store.delete_session(s2.id) is True
        fresh = await store.get_or_create_active()
        assert fresh.id not in {s1.id, s2.id}

        # Error checks matching SessionStore contract.
        with pytest.raises(ChampoError) as bad_limit:
            await store.list_messages(fresh.id, limit=0)
        assert bad_limit.value.code is ErrorCode.INVALID_REQUEST

        with pytest.raises(ChampoError) as unknown_sess:
            await store.list_messages("sess_missing")
        assert unknown_sess.value.code is ErrorCode.NOT_FOUND

        with pytest.raises(ChampoError) as mismatch:
            await store.append_message(
                fresh.id,
                _make_message(msg_id="bad", session_id="other_id"),
            )
        assert mismatch.value.code is ErrorCode.INVALID_REQUEST
    finally:
        await store.close()


async def test_fts5_search_indexes_user_and_assistant_only_and_handles_punctuation(
    tmp_path: Path,
) -> None:
    store = SqliteMemoryStore(db_path=tmp_path / "champo.db")
    await store.initialize()
    try:
        s1 = await store.get_or_create_active()
        await store.append_message(
            s1.id,
            _make_message(
                msg_id="u1",
                session_id=s1.id,
                role=Role.USER,
                content="My favorite espresso bean is Ethiopian Yirgacheffe!",
                provider_metadata={"gemini": {"thought_signature": "SECRET_SIG_TOKEN_999"}},
            ),
        )
        await store.append_message(
            s1.id,
            _make_message(
                msg_id="a1",
                session_id=s1.id,
                role=Role.ASSISTANT,
                content="Noted! Ethiopian Yirgacheffe has bright floral notes.",
                provider_metadata={"gemini": {"thought_signature": "OPAQUE_SIG_42"}},
            ),
        )
        await store.append_message(
            s1.id,
            _make_message(
                msg_id="t1",
                session_id=s1.id,
                role=Role.TOOL,
                content="TOOL_ONLY_PAYLOAD_XYZ",
                tool_result=ToolResult(
                    call_id="c1",
                    name="dummy",
                    ok=True,
                    content="TOOL_ONLY_PAYLOAD_XYZ",
                ),
            ),
        )

        # Reset session; prior session must remain searchable!
        await store.reset_session()

        hits = await store.search_messages("Yirgacheffe")
        assert len(hits) == 2
        assert all(isinstance(h, MemorySearchHit) for h in hits)
        assert {h.message_id for h in hits} == {"u1", "a1"}

        # Punctuation & FTS5 operators must never raise syntax errors.
        punct_hits = await store.search_messages('Yirgacheffe? -espresso "floral" (notes) OR NOT:')
        assert isinstance(punct_hits, list)
        assert await store.search_messages("??? --- ::: ***") == []
        assert await store.search_messages("   ") == []

        # Security/indexing invariant: provider_metadata and tool role content are NOT indexed.
        assert await store.search_messages("SECRET_SIG_TOKEN_999") == []
        assert await store.search_messages("OPAQUE_SIG_42") == []
        assert await store.search_messages("TOOL_ONLY_PAYLOAD_XYZ") == []

        # Deleting the session removes its messages from FTS5 as well.
        await store.delete_session(s1.id)
        assert await store.search_messages("Yirgacheffe") == []
    finally:
        await store.close()


async def test_preferences_and_reminders_crud_persist_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "champo.db"
    clock = [5000]

    store = SqliteMemoryStore(db_path=db_path, now_ms=lambda: clock[0])
    await store.initialize()
    try:
        assert await store.get_preference("editor") is None
        await store.set_preference("editor", "neovim")
        await store.set_preference("theme", "caelestia-dark")
        await store.set_preference("editor", "helix")

        assert await store.get_preference("editor") == "helix"
        assert await store.list_preferences() == {
            "editor": "helix",
            "theme": "caelestia-dark",
        }

        clock[0] = 6000
        r1 = await store.add_reminder("Buy coffee beans", due_at_ms=9_000_000)
        clock[0] = 6100
        r2 = await store.add_reminder("Update Arch packages")
        assert isinstance(r1, ReminderRecord)
        assert r1.status == "pending"
        assert r1.due_at_ms == 9_000_000
        assert r1.completed_at_ms is None

        pending = await store.list_reminders(status="pending")
        assert [r.id for r in pending] == [r1.id, r2.id]

        clock[0] = 7000
        done = await store.complete_reminder(r1.id)
        assert done is not None
        assert done.status == "completed"
        assert done.completed_at_ms == 7000
        assert await store.complete_reminder("rem_missing") is None

        assert [r.id for r in await store.list_reminders(status="pending")] == [r2.id]
        assert [r.id for r in await store.list_reminders(status="completed")] == [r1.id]
        assert len(await store.list_reminders(status="all")) == 2
    finally:
        await store.close()

    # Reopen and confirm preferences & reminders survived restart.
    store2 = SqliteMemoryStore(db_path=db_path)
    await store2.initialize()
    try:
        assert await store2.list_preferences() == {
            "editor": "helix",
            "theme": "caelestia-dark",
        }
        assert await store2.delete_preference("theme") is True
        assert await store2.delete_preference("theme") is False
        assert await store2.list_preferences() == {"editor": "helix"}

        all_rems = await store2.list_reminders(status="all")
        assert len(all_rems) == 2
        assert await store2.delete_reminder(r2.id) is True
        assert await store2.delete_reminder(r2.id) is False
        assert len(await store2.list_reminders(status="all")) == 1
    finally:
        await store2.close()
