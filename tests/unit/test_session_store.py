"""Unit tests for SessionStore protocol and InMemorySessionStore."""

from __future__ import annotations

import pytest

from champo.core.errors import ChampoError, ErrorCode
from champo.core.models import Message, Role, ToolCall
from champo.storage.session import InMemorySessionStore, SessionStore


def _make_message(
    *,
    msg_id: str,
    session_id: str,
    role: Role = Role.USER,
    content: str = "hello",
    created_at_ms: int = 1_700_000_000_000,
    provider_metadata: dict[str, object] | None = None,
) -> Message:
    return Message(
        id=msg_id,
        session_id=session_id,
        role=role,
        content=content,
        created_at_ms=created_at_ms,
        provider_metadata=dict(provider_metadata or {}),
    )


async def test_get_or_create_active_is_stable_until_reset() -> None:
    clock = [1000]
    store: SessionStore = InMemorySessionStore(now_ms=lambda: clock[0])

    s1 = await store.get_or_create_active()
    clock[0] = 2000
    s1_again = await store.get_or_create_active()
    assert s1.id == s1_again.id
    assert s1.created_at_ms == 1000
    assert s1.provider_scope is None

    fetched = await store.get_session(s1.id)
    assert fetched == s1
    assert await store.get_session("sess_missing") is None

    clock[0] = 3000
    s2 = await store.reset_session(provider_scope="gemini")
    assert s2.id != s1.id
    assert s2.provider_scope == "gemini"
    assert s2.created_at_ms == 3000
    assert (await store.get_or_create_active()).id == s2.id


async def test_create_session_and_set_provider_scope() -> None:
    clock = [100]
    store = InMemorySessionStore(now_ms=lambda: clock[0])

    session = await store.create_session(provider_scope="groq")
    assert session.provider_scope == "groq"
    assert session.created_at_ms == 100
    assert session.updated_at_ms == 100

    clock[0] = 250
    updated = await store.set_provider_scope(session.id, "gemini")
    assert updated.provider_scope == "gemini"
    assert updated.updated_at_ms == 250

    reloaded = await store.get_session(session.id)
    assert reloaded is not None
    assert reloaded.provider_scope == "gemini"
    assert reloaded.updated_at_ms == 250

    with pytest.raises(ChampoError) as exc_info:
        await store.set_provider_scope("nonexistent", "groq")
    assert exc_info.value.code is ErrorCode.NOT_FOUND


async def test_append_message_assigns_monotonic_seq_even_with_same_timestamp() -> None:
    clock = [500]
    store = InMemorySessionStore(now_ms=lambda: clock[0])
    s1 = await store.create_session()
    s2 = await store.create_session()

    m1 = await store.append_message(
        s1.id, _make_message(msg_id="m1", session_id=s1.id, created_at_ms=500)
    )
    m2 = await store.append_message(
        s1.id, _make_message(msg_id="m2", session_id=s1.id, created_at_ms=500)
    )
    m3 = await store.append_message(
        s1.id, _make_message(msg_id="m3", session_id=s1.id, created_at_ms=500)
    )
    # Second session has its own independent sequence starting at 1.
    other = await store.append_message(
        s2.id, _make_message(msg_id="o1", session_id=s2.id, created_at_ms=500)
    )

    assert [m1.seq, m2.seq, m3.seq] == [1, 2, 3]
    assert other.seq == 1

    msgs, has_more = await store.list_messages(s1.id)
    assert [m.seq for m in msgs] == [1, 2, 3]
    assert has_more is False


async def test_append_message_validates_session_and_stores_immutable_copy() -> None:
    store = InMemorySessionStore()
    session = await store.create_session()

    # Wrong session_id on message is rejected.
    with pytest.raises(ChampoError) as mismatch:
        await store.append_message(
            session.id, _make_message(msg_id="bad", session_id="other_session")
        )
    assert mismatch.value.code is ErrorCode.INVALID_REQUEST

    # Unknown session_id is rejected.
    with pytest.raises(ChampoError) as missing:
        await store.append_message(
            "sess_unknown", _make_message(msg_id="bad", session_id="sess_unknown")
        )
    assert missing.value.code is ErrorCode.NOT_FOUND

    # Mutating original input or returned copy must not corrupt stored row.
    draft = Message(
        id="m_meta",
        session_id=session.id,
        role=Role.ASSISTANT,
        content="Calling tool",
        tool_calls=[
            ToolCall(
                id="c1",
                name="get_current_time",
                arguments={"tz": "UTC"},
                provider_metadata={"gemini": {"thought_signature": "sig_1"}},
            )
        ],
        created_at_ms=1000,
        provider_metadata={"gemini": {"thought_signature": "sig_root"}},
    )
    saved = await store.append_message(session.id, draft)
    draft.content = "mutated_draft"
    draft.provider_metadata["gemini"]["thought_signature"] = "corrupted"
    draft.tool_calls[0].provider_metadata["gemini"]["thought_signature"] = "corrupted"

    saved.content = "mutated_saved"
    saved.provider_metadata["gemini"]["thought_signature"] = "corrupted_2"

    stored, _ = await store.list_messages(session.id)
    assert len(stored) == 1
    assert stored[0].content == "Calling tool"
    assert stored[0].provider_metadata == {"gemini": {"thought_signature": "sig_root"}}
    assert stored[0].tool_calls[0].provider_metadata == {
        "gemini": {"thought_signature": "sig_1"}
    }

    # Mutating list_messages output must also not corrupt stored row.
    stored[0].provider_metadata["gemini"]["thought_signature"] = "corrupted_3"
    stored_again, _ = await store.list_messages(session.id)
    assert stored_again[0].provider_metadata == {"gemini": {"thought_signature": "sig_root"}}


async def test_list_messages_pagination_ascending_and_has_more() -> None:
    store = InMemorySessionStore()
    session = await store.create_session()

    for idx in range(1, 8):
        await store.append_message(
            session.id,
            _make_message(msg_id=f"m_{idx}", session_id=session.id, content=f"msg {idx}"),
        )

    # Latest 3 messages -> seq 5, 6, 7 with has_more=True.
    page1, has_more1 = await store.list_messages(session.id, limit=3)
    assert [m.seq for m in page1] == [5, 6, 7]
    assert has_more1 is True

    # Next page before seq 5 -> seq 2, 3, 4 with has_more=True.
    page2, has_more2 = await store.list_messages(session.id, limit=3, before_seq=page1[0].seq)
    assert [m.seq for m in page2] == [2, 3, 4]
    assert has_more2 is True

    # Final page before seq 2 -> seq 1 with has_more=False.
    page3, has_more3 = await store.list_messages(session.id, limit=3, before_seq=page2[0].seq)
    assert [m.seq for m in page3] == [1]
    assert has_more3 is False

    # Page before seq 1 -> empty, has_more=False.
    page4, has_more4 = await store.list_messages(session.id, limit=3, before_seq=1)
    assert page4 == []
    assert has_more4 is False

    # Invalid limit or unknown session rejected cleanly.
    with pytest.raises(ChampoError) as bad_limit:
        await store.list_messages(session.id, limit=0)
    assert bad_limit.value.code is ErrorCode.INVALID_REQUEST

    with pytest.raises(ChampoError) as unknown_sess:
        await store.list_messages("sess_nope")
    assert unknown_sess.value.code is ErrorCode.NOT_FOUND
