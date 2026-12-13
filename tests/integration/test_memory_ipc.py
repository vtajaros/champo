"""End-to-end integration tests for Phase 4 persistent memory IPC & system prompt injection."""

from __future__ import annotations

from pathlib import Path

from champo.__main__ import build_runtime
from champo.config import ChampoConfig
from champo.core.fsm import AssistantFSM
from champo.core.orchestrator import Orchestrator
from champo.ipc.server import ChampoIPCServer
from champo.providers.manager import ProviderManager
from champo.security.secrets import SecretStore
from champo.storage.sqlite_store import SqliteMemoryStore
from champo.tools.builtin import register_builtin_tools
from champo.tools.memory_tools import register_memory_tools
from champo.tools.registry import ConfirmationGate, ToolRegistry
from tests.conftest import FakeAIProvider, ScriptedResponse
from tests.integration.test_ipc_end_to_end import RawNDJSONClient


async def _make_memory_stack(
    tmp_path: Path,
    secret_store: SecretStore,
    *,
    groq_responses: list[ScriptedResponse] | None = None,
) -> tuple[Orchestrator, ChampoIPCServer, SqliteMemoryStore, FakeAIProvider]:
    socket_path = tmp_path / "champo.sock"
    db_path = tmp_path / "champo.db"
    config = ChampoConfig(socket_path=socket_path, db_path=db_path)

    groq = FakeAIProvider("groq", responses=groq_responses or [])
    gemini = FakeAIProvider("gemini", responses=[])
    manager = ProviderManager(
        providers={"groq": groq, "gemini": gemini},
        secret_store=secret_store,
        active_provider="groq",
    )

    store = SqliteMemoryStore(db_path=db_path)
    await store.initialize()

    registry = ToolRegistry()
    register_builtin_tools(registry)
    register_memory_tools(registry, store)

    orchestrator = Orchestrator(
        config=config,
        fsm=AssistantFSM(),
        provider_manager=manager,
        tool_registry=registry,
        session_store=store,
        confirmation_gate=ConfirmationGate(),
    )
    server = ChampoIPCServer(orchestrator=orchestrator, socket_path=socket_path)
    orchestrator.set_event_sink(server)
    return orchestrator, server, store, groq


def test_config_default_db_path_and_build_runtime_uses_sqlite_and_memory_tools(
    tmp_path: Path,
) -> None:
    default_cfg = ChampoConfig()
    assert default_cfg.db_path == Path.home() / ".local" / "share" / "champo" / "champo.db"

    cfg = ChampoConfig(
        socket_path=tmp_path / "champo.sock",
        db_path=tmp_path / "champo.db",
    )
    orchestrator, _server, _pm = build_runtime(cfg)
    assert isinstance(orchestrator.session_store, SqliteMemoryStore)
    assert orchestrator.session_store.db_path == tmp_path / "champo.db"
    for tool_name in (
        "remember_preference",
        "recall_preferences",
        "search_memory",
        "add_reminder",
        "list_reminders",
        "complete_reminder",
    ):
        assert orchestrator.tool_registry.get(tool_name) is not None


async def test_ipc_session_list_load_delete_and_snapshot_broadcast(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    orchestrator, server, store, _groq = await _make_memory_stack(
        tmp_path,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(text_chunks=["First session reply."]),
            ScriptedResponse(text_chunks=["Second session reply."]),
        ],
    )
    await server.start()
    client = await RawNDJSONClient.connect(server.socket_path)
    try:
        initial_snap = await client.recv()
        assert initial_snap["type"] == "snapshot"
        sess1_id = initial_snap["session_id"]

        # Turn 1 in session 1.
        await client.send({"op": "chat.send", "req_id": "r1", "text": "Hello session one"})
        await client.recv_until(lambda e: e.get("type") == "chat.done")

        # Reset -> creates session 2 while preserving session 1.
        await client.send({"op": "chat.reset", "req_id": "r2"})
        reset_events = await client.recv_until(lambda e: e.get("type") == "snapshot")
        sess2_id = reset_events[-1]["session_id"]
        assert sess2_id != sess1_id

        # Turn 1 in session 2.
        await client.send({"op": "chat.send", "req_id": "r3", "text": "Hello session two"})
        await client.recv_until(lambda e: e.get("type") == "chat.done")

        # session.list returns both sessions.
        await client.send({"op": "session.list", "req_id": "r4", "limit": 10})
        list_events = await client.recv_until(
            lambda e: e.get("type") == "response" and e.get("req_id") == "r4"
        )
        list_resp = list_events[-1]
        assert list_resp["ok"] is True
        sessions = list_resp["data"]["sessions"]
        assert len(sessions) == 2
        assert {s["id"] for s in sessions} == {sess1_id, sess2_id}

        # session.load switches back to session 1 and broadcasts refreshed snapshot.
        await client.send({"op": "session.load", "req_id": "r5", "session_id": sess1_id})
        load_events = await client.recv_until(lambda e: e.get("type") == "snapshot")
        load_resp = next(e for e in load_events if e.get("type") == "response")
        assert load_resp["ok"] is True
        assert load_resp["data"]["session_id"] == sess1_id
        loaded_snap = load_events[-1]
        assert loaded_snap["session_id"] == sess1_id
        assert any(m["content"] == "Hello session one" for m in loaded_snap["messages"])

        # session.delete removes session 1, activates session 2, and broadcasts snapshot.
        await client.send({"op": "session.delete", "req_id": "r6", "session_id": sess1_id})
        del_events = await client.recv_until(lambda e: e.get("type") == "snapshot")
        del_resp = next(e for e in del_events if e.get("type") == "response")
        assert del_resp["ok"] is True
        assert del_events[-1]["session_id"] == sess2_id

        # Deleting nonexistent session returns NOT_FOUND.
        await client.send({"op": "session.delete", "req_id": "r7", "session_id": "sess_nope"})
        err_events = await client.recv_until(
            lambda e: e.get("type") == "response" and e.get("req_id") == "r7"
        )
        assert err_events[-1]["ok"] is False
        assert err_events[-1]["error_code"] == "NOT_FOUND"
    finally:
        await client.close()
        await server.stop()
        await store.close()


async def test_session_load_and_delete_rejected_when_busy(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    orchestrator, server, store, _groq = await _make_memory_stack(
        tmp_path,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(text_chunks=["Slow ", "reply"], chunk_delay_sec=0.5),
        ],
    )
    await server.start()
    client = await RawNDJSONClient.connect(server.socket_path)
    try:
        snap = await client.recv()
        sess_id = snap["session_id"]

        await client.send({"op": "chat.send", "req_id": "s1", "text": "Start slow turn"})
        await client.recv_until(
            lambda e: e.get("type") == "response" and e.get("req_id") == "s1"
        )

        await client.send({"op": "session.load", "req_id": "b1", "session_id": sess_id})
        busy_load = await client.recv_until(
            lambda e: e.get("type") == "response" and e.get("req_id") == "b1"
        )
        assert busy_load[-1]["ok"] is False
        assert busy_load[-1]["error_code"] == "BUSY"

        await client.send({"op": "session.delete", "req_id": "b2", "session_id": sess_id})
        busy_del = await client.recv_until(
            lambda e: e.get("type") == "response" and e.get("req_id") == "b2"
        )
        assert busy_del[-1]["ok"] is False
        assert busy_del[-1]["error_code"] == "BUSY"

        await client.send({"op": "chat.cancel", "req_id": "c1"})
        await client.recv_until(lambda e: e.get("type") == "chat.done")
    finally:
        await client.close()
        await server.stop()
        await store.close()


async def test_orchestrator_injects_saved_preferences_into_system_prompt(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    orchestrator, server, store, groq = await _make_memory_stack(
        tmp_path,
        fake_secret_store,
        groq_responses=[ScriptedResponse(text_chunks=["Understood."])],
    )
    try:
        await store.set_preference("editor", "neovim")
        await store.set_preference("tone", "concise")

        await orchestrator.start_turn("Help me configure my editor")
        await orchestrator.wait_for_active_turn()

        assert len(groq.calls) == 1
        sent_prompt: str = groq.calls[0].system_prompt
        assert "Known user preferences:" in sent_prompt
        assert "editor" in sent_prompt and "neovim" in sent_prompt
        assert "tone" in sent_prompt and "concise" in sent_prompt
    finally:
        await store.close()
