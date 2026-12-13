"""End-to-end integration tests over real ephemeral Unix domain sockets."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from champo.cli.client import ChampoSocketClient
from champo.config import ChampoConfig
from champo.core.fsm import AssistantFSM
from champo.core.models import (
    ContextTransferPolicy,
    ToolCall,
    Usage,
)
from champo.core.orchestrator import Orchestrator
from champo.ipc.protocol import MAX_NDJSON_LINE_BYTES, encode_ndjson
from champo.ipc.server import ChampoIPCServer
from champo.providers.manager import ProviderManager
from champo.security.secrets import SecretStore
from champo.storage.session import InMemorySessionStore
from champo.tools.builtin import register_builtin_tools
from champo.tools.registry import ConfirmationGate, ToolRegistry
from tests.conftest import FakeAIProvider, ScriptedResponse


class RawNDJSONClient:
    """Minimal raw Unix socket NDJSON helper for multi-client protocol assertions."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, socket_path: Path) -> RawNDJSONClient:
        reader, writer = await asyncio.open_unix_connection(
            str(socket_path),
            limit=MAX_NDJSON_LINE_BYTES,
        )
        return cls(reader, writer)

    async def send(self, payload: dict[str, Any]) -> None:
        self.writer.write(encode_ndjson(payload))
        await self.writer.drain()

    async def send_raw_bytes(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def recv(self, timeout_sec: float = 2.0) -> dict[str, Any]:
        line = await asyncio.wait_for(self.reader.readline(), timeout=timeout_sec)
        assert line, "Unexpected EOF from IPC server"
        parsed: dict[str, Any] = json.loads(line.decode("utf-8"))
        return parsed

    async def recv_until(
        self,
        predicate: Any,
        *,
        timeout_sec: float = 2.0,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            assert remaining > 0, f"Timed out waiting for event; received={events}"
            evt = await self.recv(timeout_sec=remaining)
            events.append(evt)
            if predicate(evt):
                return events

    async def close(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()


def _make_stack(
    socket_path: Path,
    secret_store: SecretStore,
    *,
    groq_responses: list[ScriptedResponse] | None = None,
    gemini_responses: list[ScriptedResponse] | None = None,
    enable_dev_tools: bool = False,
    confirm_timeout_sec: float = 5.0,
    context_transfer_policy: ContextTransferPolicy = ContextTransferPolicy.ASK,
) -> tuple[Orchestrator, ChampoIPCServer, FakeAIProvider, FakeAIProvider]:
    config = ChampoConfig(
        socket_path=socket_path,
        enable_dev_tools=enable_dev_tools,
        confirm_timeout_sec=confirm_timeout_sec,
        context_transfer_policy=context_transfer_policy,
    )
    groq = FakeAIProvider("groq", responses=groq_responses or [])
    gemini = FakeAIProvider("gemini", responses=gemini_responses or [])
    manager = ProviderManager(
        providers={"groq": groq, "gemini": gemini},
        secret_store=secret_store,
        active_provider="groq",
        context_transfer_policy=context_transfer_policy,
    )
    registry = ToolRegistry()
    register_builtin_tools(registry)
    orchestrator = Orchestrator(
        config=config,
        fsm=AssistantFSM(),
        provider_manager=manager,
        tool_registry=registry,
        session_store=InMemorySessionStore(),
        confirmation_gate=ConfirmationGate(),
    )
    server = ChampoIPCServer(orchestrator=orchestrator, socket_path=socket_path)
    orchestrator.set_event_sink(server)
    return orchestrator, server, groq, gemini


async def test_socket_permissions_stale_cleanup_and_active_guard(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server1, _, _ = _make_stack(sock, fake_secret_store)
    await server1.start()
    try:
        mode = stat.S_IMODE(os.stat(sock).st_mode)
        assert mode == 0o600

        # A second server on the same active socket must fail fast.
        _, server2, _, _ = _make_stack(sock, fake_secret_store)
        with pytest.raises(RuntimeError, match="already listening"):
            await server2.start()
    finally:
        await server1.stop()

    assert not sock.exists()

    # Simulate a stale socket file left after a crash (bind then close without unlink).
    import socket as stdlib_socket

    stale = stdlib_socket.socket(stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM)
    stale.bind(str(sock))
    stale.close()
    assert sock.exists()

    _, server3, _, _ = _make_stack(sock, fake_secret_store)
    await server3.start()
    try:
        assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    finally:
        await server3.stop()


async def test_handshake_hello_ping_snapshot_get_and_malformed_recovery(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, _ = _make_stack(sock, fake_secret_store)
    await server.start()
    client = await RawNDJSONClient.connect(sock)
    try:
        snap = await client.recv()
        assert snap["type"] == "snapshot"
        assert snap["protocol_version"] == 1
        assert snap["state"] == "IDLE"
        assert snap["active_provider"] == "groq"

        await client.send({"op": "client.hello", "req_id": "h1", "role": "ui", "subscribe": None})
        hello_resp = await client.recv()
        assert hello_resp == {
            "type": "response",
            "req_id": "h1",
            "ok": True,
            "data": {"protocol_version": 1, "role": "ui"},
            "error": None,
            "error_code": None,
        }

        await client.send({"op": "ping", "req_id": "p1"})
        ping_resp = await client.recv()
        assert ping_resp["type"] == "response"
        assert ping_resp["req_id"] == "p1"
        assert ping_resp["ok"] is True
        assert ping_resp["data"]["pong"] is True
        assert isinstance(ping_resp["data"]["server_time_ms"], int)

        await client.send({"op": "snapshot.get", "req_id": "s1"})
        snap_events = await client.recv_until(
            lambda e: e.get("type") == "response" and e.get("req_id") == "s1"
        )
        assert any(e["type"] == "snapshot" for e in snap_events)

        # Malformed JSON must return INVALID_REQUEST and keep connection usable.
        await client.send_raw_bytes(b"{broken json\n")
        bad_resp = await client.recv()
        assert bad_resp["type"] == "response"
        assert bad_resp["ok"] is False
        assert bad_resp["error_code"] == "INVALID_REQUEST"

        await client.send({"op": "ping", "req_id": "p2"})
        ping_after = await client.recv()
        assert ping_after["req_id"] == "p2"
        assert ping_after["ok"] is True
    finally:
        await client.close()
        await server.stop()


async def test_streaming_chat_send_broadcasts_to_two_concurrent_clients(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, _ = _make_stack(
        sock,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(
                text_chunks=["Good morning, ", "sir."],
                usage=Usage(prompt_tokens=20, completion_tokens=5),
            )
        ],
    )
    await server.start()
    c1 = await RawNDJSONClient.connect(sock)
    c2 = await RawNDJSONClient.connect(sock)
    try:
        assert (await c1.recv())["type"] == "snapshot"
        assert (await c2.recv())["type"] == "snapshot"

        await c1.send({"op": "chat.send", "req_id": "req-1", "text": "Hello Champo"})

        c1_events, c2_events = await asyncio.gather(
            c1.recv_until(lambda e: e.get("type") == "chat.done"),
            c2.recv_until(lambda e: e.get("type") == "chat.done"),
        )

        # Client 1 receives the command response; Client 2 does not.
        c1_resps = [e for e in c1_events if e["type"] == "response"]
        assert len(c1_resps) == 1
        assert c1_resps[0]["req_id"] == "req-1"
        assert c1_resps[0]["ok"] is True
        assert not [e for e in c2_events if e["type"] == "response"]

        for evts in (c1_events, c2_events):
            states = [e["state"] for e in evts if e["type"] == "state.changed"]
            assert states == ["PROCESSING", "IDLE"]
            chunks = [e["delta"] for e in evts if e["type"] == "chat.chunk"]
            assert chunks == ["Good morning, ", "sir."]
            done = [e for e in evts if e["type"] == "chat.done"][0]
            assert done["cancelled"] is False
            assert done["message"]["content"] == "Good morning, sir."
            assert done["usage"] == {"prompt_tokens": 20, "completion_tokens": 5}
    finally:
        await c1.close()
        await c2.close()
        await server.stop()


async def test_tier2_tool_confirm_approve_duplicate_not_found_and_deny(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, _ = _make_stack(
        sock,
        fake_secret_store,
        enable_dev_tools=True,
        groq_responses=[
            # Turn 1: Tier-2 tool -> approved -> final text
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        name="dry_run_admin_action",
                        arguments={"target": "cache"},
                    )
                ]
            ),
            ScriptedResponse(text_chunks=["Approved and completed."]),
            # Turn 2: Tier-2 tool -> denied -> final text
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_2",
                        name="dry_run_admin_action",
                        arguments={"target": "logs"},
                    )
                ]
            ),
            ScriptedResponse(text_chunks=["Understood, action cancelled."]),
        ],
    )
    await server.start()
    c1 = await RawNDJSONClient.connect(sock)
    try:
        assert (await c1.recv())["type"] == "snapshot"

        # Turn 1: approve
        await c1.send({"op": "chat.send", "req_id": "t1", "text": "Clean cache"})
        evts_until_confirm = await c1.recv_until(
            lambda e: e.get("type") == "tool.confirm_request"
        )
        confirm_evt = evts_until_confirm[-1]
        confirm_id = confirm_evt["confirm_id"]
        assert confirm_evt["tier"] == 2
        assert confirm_evt["auto_open"] is True

        # Mid-turn reconnect sees pending_confirmations with remaining_ms!
        c2 = await RawNDJSONClient.connect(sock)
        try:
            snap2 = await c2.recv()
            assert snap2["type"] == "snapshot"
            assert snap2["state"] == "EXECUTING"
            assert len(snap2["pending_confirmations"]) == 1
            assert snap2["pending_confirmations"][0]["confirm_id"] == confirm_id
            assert snap2["pending_confirmations"][0]["remaining_ms"] > 0
        finally:
            await c2.close()

        await c1.send(
            {
                "op": "tool.confirm",
                "req_id": "cf-ok",
                "confirm_id": confirm_id,
                "approved": True,
            }
        )
        await c1.send(
            {
                "op": "tool.confirm",
                "req_id": "cf-dup",
                "confirm_id": confirm_id,
                "approved": True,
            }
        )
        tail = await c1.recv_until(lambda e: e.get("type") == "chat.done")
        resps = {e["req_id"]: e for e in tail if e["type"] == "response"}
        assert resps["cf-ok"]["ok"] is True
        assert resps["cf-dup"]["ok"] is False
        assert resps["cf-dup"]["error_code"] == "NOT_FOUND"
        assert tail[-1]["message"]["content"] == "Approved and completed."

        # Turn 2: deny
        await c1.send({"op": "chat.send", "req_id": "t2", "text": "Clean logs"})
        evts2 = await c1.recv_until(lambda e: e.get("type") == "tool.confirm_request")
        cid2 = evts2[-1]["confirm_id"]
        await c1.send(
            {"op": "tool.confirm", "req_id": "cf-deny", "confirm_id": cid2, "approved": False}
        )
        tail2 = await c1.recv_until(lambda e: e.get("type") == "chat.done")
        tool_statuses = [e["status"] for e in tail2 if e["type"] == "tool.status"]
        assert "denied" in tool_statuses
        assert tail2[-1]["message"]["content"] == "Understood, action cancelled."
    finally:
        await c1.close()
        await server.stop()


async def test_mid_turn_reconnect_and_chat_cancel(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, _ = _make_stack(
        sock,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(
                text_chunks=["Part 1 ", "Part 2 ", "Part 3 ", "Part 4"],
                chunk_delay_sec=0.06,
            )
        ],
    )
    await server.start()
    c1 = await RawNDJSONClient.connect(sock)
    try:
        assert (await c1.recv())["type"] == "snapshot"
        await c1.send({"op": "chat.send", "req_id": "s1", "text": "Stream slowly"})
        await c1.recv_until(lambda e: e.get("type") == "chat.chunk" and e.get("seq") == 1)

        # Reconnect mid-stream: snapshot must include active_turn with partial_text & last_seq.
        c2 = await RawNDJSONClient.connect(sock)
        try:
            snap2 = await c2.recv()
            assert snap2["type"] == "snapshot"
            assert snap2["active_turn"] is not None
            assert snap2["active_turn"]["partial_text"].startswith("Part 1 ")
            assert snap2["active_turn"]["last_seq"] >= 1
            turn_id = snap2["active_turn"]["turn_id"]

            # Also verify provider.set is rejected with BUSY mid-turn.
            await c2.send({"op": "provider.set", "req_id": "busy-1", "provider": "gemini"})
            busy_evts = await c2.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "busy-1"
            )
            assert busy_evts[-1]["ok"] is False
            assert busy_evts[-1]["error_code"] == "BUSY"

            # Cancel the active turn.
            await c2.send({"op": "chat.cancel", "req_id": "cancel-1", "turn_id": turn_id})
            done_evts = await c1.recv_until(lambda e: e.get("type") == "chat.done")
            assert done_evts[-1]["cancelled"] is True
            assert done_evts[-1]["message"] is None
        finally:
            await c2.close()
    finally:
        await c1.close()
        await server.stop()


async def test_provider_set_transfer_gating_unicast_broadcast_and_reset(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, _ = _make_stack(
        sock,
        fake_secret_store,
        groq_responses=[ScriptedResponse(text_chunks=["Hello from Groq."])],
    )
    await server.start()
    c1 = await RawNDJSONClient.connect(sock)
    c2 = await RawNDJSONClient.connect(sock)
    try:
        assert (await c1.recv())["type"] == "snapshot"
        assert (await c2.recv())["type"] == "snapshot"

        # Seed 1 turn so session has messages under groq.
        await c1.send({"op": "chat.send", "req_id": "m1", "text": "Hi"})
        await asyncio.gather(
            c1.recv_until(lambda e: e.get("type") == "chat.done"),
            c2.recv_until(lambda e: e.get("type") == "chat.done"),
        )

        # Switching to gemini under policy=ask without decision -> unicast context.transfer_required
        await c1.send(
            {
                "op": "provider.set",
                "req_id": "ps-ask",
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
            }
        )
        c1_ask = await c1.recv_until(
            lambda e: e.get("type") == "response" and e.get("req_id") == "ps-ask"
        )
        transfer_evts = [e for e in c1_ask if e["type"] == "context.transfer_required"]
        assert len(transfer_evts) == 1
        assert transfer_evts[0]["req_id"] == "ps-ask"
        assert transfer_evts[0]["from_provider"] == "groq"
        assert transfer_evts[0]["to_provider"] == "gemini"
        assert c1_ask[-1]["ok"] is True
        assert c1_ask[-1]["data"] == {"pending_transfer": True}

        # Verify c2 did NOT receive context.transfer_required!
        with pytest.raises(asyncio.TimeoutError):
            await c2.recv(timeout_sec=0.1)

        # Confirm with carry_over -> broadcasts provider.updated (NOT full snapshot).
        await c1.send(
            {
                "op": "provider.set",
                "req_id": "ps-carry",
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "thinking_level": "minimal",
                "transfer_decision": "carry_over",
            }
        )
        c1_carry, c2_carry = await asyncio.gather(
            c1.recv_until(lambda e: e.get("type") == "provider.updated"),
            c2.recv_until(lambda e: e.get("type") == "provider.updated"),
        )
        assert c2_carry[-1]["type"] == "provider.updated"
        assert c2_carry[-1]["active_provider"] == "gemini"
        assert c2_carry[-1]["thinking_level"] == "minimal"
        assert "messages" not in c2_carry[-1]

        # Explicit null thinking_level clears it cleanly.
        await c1.send(
            {"op": "provider.set", "req_id": "ps-clear-tl", "thinking_level": None}
        )
        _, c2_clear = await asyncio.gather(
            c1.recv_until(lambda e: e.get("type") == "provider.updated"),
            c2.recv_until(lambda e: e.get("type") == "provider.updated"),
        )
        assert c2_clear[-1]["thinking_level"] is None

        # Switching with transfer_decision="isolated" resets session and broadcasts snapshot.
        await c1.send(
            {
                "op": "provider.set",
                "req_id": "ps-iso",
                "provider": "groq",
                "transfer_decision": "isolated",
            }
        )
        _, c2_iso = await asyncio.gather(
            c1.recv_until(lambda e: e.get("type") == "snapshot"),
            c2.recv_until(lambda e: e.get("type") == "snapshot"),
        )
        assert c2_iso[-1]["type"] == "snapshot"
        assert c2_iso[-1]["active_provider"] == "groq"
        assert c2_iso[-1]["messages"] == []

        # chat.reset broadcasts snapshot to all clients.
        await c1.send({"op": "chat.reset", "req_id": "rst-1"})
        _, c2_rst = await asyncio.gather(
            c1.recv_until(lambda e: e.get("type") == "snapshot"),
            c2.recv_until(lambda e: e.get("type") == "snapshot"),
        )
        assert c2_rst[-1]["type"] == "snapshot"
    finally:
        await c1.close()
        await c2.close()
        await server.stop()


async def test_champo_socket_client_ping_and_ask_smoke(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    import io

    sock = tmp_path / "champo.sock"
    _, server, _, _ = _make_stack(
        sock,
        fake_secret_store,
        groq_responses=[ScriptedResponse(text_chunks=["At your ", "service."])],
    )
    await server.start()
    try:
        async with ChampoSocketClient(socket_path=sock) as cli:
            assert cli.initial_snapshot is not None
            assert cli.initial_snapshot["state"] == "IDLE"

            pong = await cli.ping()
            assert pong["ok"] is True
            assert pong["data"]["pong"] is True

            out = io.StringIO()
            err = io.StringIO()
            done = await cli.ask("Hello", stdout=out, stderr=err)
            assert done["type"] == "chat.done"
            assert done["cancelled"] is False
            assert out.getvalue().strip() == "At your service."
            assert err.getvalue() == ""
    finally:
        await server.stop()


async def test_champo_socket_client_ask_with_tool_confirm_callback(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    import io

    sock = tmp_path / "champo.sock"
    _, server, _, _ = _make_stack(
        sock,
        fake_secret_store,
        enable_dev_tools=True,
        groq_responses=[
            ScriptedResponse(
                tool_calls=[
                    ToolCall(
                        id="call_cli_1",
                        name="dry_run_admin_action",
                        arguments={"target": "cache"},
                    )
                ]
            ),
            ScriptedResponse(text_chunks=["Cache cleared."]),
        ],
    )
    await server.start()
    seen_confirms: list[dict[str, Any]] = []

    async def _approve(evt: dict[str, Any]) -> bool:
        seen_confirms.append(evt)
        return True

    try:
        async with ChampoSocketClient(socket_path=sock) as cli:
            out = io.StringIO()
            err = io.StringIO()
            done = await cli.ask(
                "Clear cache",
                stdout=out,
                stderr=err,
                confirm_callback=_approve,
            )
            assert done["type"] == "chat.done"
            assert len(seen_confirms) == 1
            assert seen_confirms[0]["tool_name"] == "dry_run_admin_action"
            assert out.getvalue().strip() == "Cache cleared."
            assert "dry_run_admin_action" in err.getvalue()
    finally:
        await server.stop()


async def test_build_runtime_wires_daemon_components_and_event_sink(tmp_path: Path) -> None:
    from champo.__main__ import build_runtime
    from champo.storage.sqlite_store import SqliteMemoryStore

    sock = tmp_path / "runtime.sock"
    cfg = ChampoConfig(socket_path=sock, db_path=tmp_path / "runtime.db", enable_dev_tools=True)
    orchestrator, server, provider_manager = build_runtime(cfg)
    try:
        assert server.socket_path == sock
        assert set(provider_manager.providers.keys()) == {
            "groq",
            "gemini",
            "openrouter",
            "nvidia",
            "cloudflare",
            "ollama",
        }
        tool_names = {t.name for t in orchestrator.tool_registry.list_definitions(include_dev=True)}
        assert {"get_current_time", "get_system_summary", "dry_run_admin_action"} <= tool_names
        await server.start()
        async with ChampoSocketClient(socket_path=sock) as cli:
            pong = await cli.ping()
            assert pong["ok"] is True
    finally:
        await server.stop()
        await provider_manager.close()
        if isinstance(orchestrator.session_store, SqliteMemoryStore):
            await orchestrator.session_store.close()

