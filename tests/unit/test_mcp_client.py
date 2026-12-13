"""Unit tests for the stdio MCP client bridge, tool adapter, and MCPManager."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from google.genai import types

from champo.core.models import PermissionTier, ToolCall
from champo.providers.gemini_provider import sanitize_schema_for_gemini
from champo.tools.mcp_client import (
    MCPManager,
    MCPServerConfig,
    MCPStdioClient,
    MCPToolAdapter,
)
from champo.tools.registry import ConfirmationGate, ToolRegistry


class _FakeStdin:
    def __init__(self, on_message: Any) -> None:
        self._on_message = on_message
        self._buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self._buffer.extend(data)
        while b"\n" in self._buffer:
            line, _, rest = self._buffer.partition(b"\n")
            self._buffer = bytearray(rest)
            if line.strip():
                self._on_message(json.loads(line.decode("utf-8")))

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakeStdout:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()

    def push_json(self, obj: dict[str, Any]) -> None:
        self._queue.put_nowait((json.dumps(obj) + "\n").encode("utf-8"))

    def push_eof(self) -> None:
        self._queue.put_nowait(b"")

    async def readline(self) -> bytes:
        return await self._queue.get()


class _FakeMCPProcess:
    """In-memory fake MCP JSON-RPC 2.0 stdio server process."""

    def __init__(self, tools: list[dict[str, Any]]) -> None:
        self._tools = tools
        self.received_messages: list[dict[str, Any]] = []
        self.stdout = _FakeStdout()
        self.stdin = _FakeStdin(self._handle_message)
        self.returncode: int | None = None
        self.terminated = False

    def _handle_message(self, msg: dict[str, Any]) -> None:
        self.received_messages.append(msg)
        method = msg.get("method")
        req_id = msg.get("id")

        if method == "initialize":
            self.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-mcp", "version": "1.0.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            return
        elif method == "tools/list":
            self.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": self._tools},
                }
            )
        elif method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            arg_text = json.dumps(arguments, sort_keys=True)
            self.stdout.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": f"called {name} with {arg_text}",
                            }
                        ],
                        "isError": False,
                    },
                }
            )

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        self.stdout.push_eof()

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9
        self.stdout.push_eof()

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


async def test_mcp_stdio_client_initialize_list_and_call() -> None:
    fake_proc = _FakeMCPProcess(
        tools=[
            {
                "name": "ping",
                "description": "Ping the fake MCP server.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                },
            }
        ]
    )

    async def factory(_cfg: MCPServerConfig) -> _FakeMCPProcess:
        return fake_proc

    cfg = MCPServerConfig(name="demo", command=["fake-mcp-server"])
    client = MCPStdioClient(cfg, subprocess_factory=factory)

    await client.connect()
    tools = await client.list_tools()
    assert len(tools) == 1
    assert tools[0]["name"] == "ping"

    result = await client.call_tool("ping", {"target": "localhost"})
    assert result["isError"] is False
    assert "called ping" in result["content"][0]["text"]

    methods = [m["method"] for m in fake_proc.received_messages]
    assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/call"]

    await client.close()
    assert fake_proc.terminated is True


async def test_mcp_tool_adapter_tier_2_default_vs_allowlisted_tier_1() -> None:
    fake_proc = _FakeMCPProcess(
        tools=[
            {
                "name": "delete_item",
                "description": "Delete an item.",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"item_id": {"type": "string", "default": "x"}},
                    "required": ["item_id"],
                },
            },
            {
                "name": "read_item",
                "description": "Read an item.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"item_id": {"type": "string"}},
                },
            },
        ]
    )

    async def factory(_cfg: MCPServerConfig) -> _FakeMCPProcess:
        return fake_proc

    cfg = MCPServerConfig(
        name="vault",
        command=["fake-mcp"],
        allowlisted_tools=["read_item"],
    )
    registry = ToolRegistry()
    manager = MCPManager([cfg], subprocess_factory=factory)
    count = await manager.start(registry)

    try:
        assert count == 2
        delete_tool = registry.get("mcp_vault_delete_item")
        read_tool = registry.get("mcp_vault_read_item")
        assert isinstance(delete_tool, MCPToolAdapter)
        assert isinstance(read_tool, MCPToolAdapter)

        # Default MCP tool must be Tier 2 (DESTRUCTIVE)
        assert delete_tool.tier is PermissionTier.DESTRUCTIVE
        # Allowlisted MCP tool is downgraded to Tier 1 (REVERSIBLE)
        assert read_tool.tier is PermissionTier.REVERSIBLE

        # Schema preserved and sanitized for Gemini
        defn = delete_tool.to_definition()
        assert "additionalProperties" not in defn.parameters_schema
        parsed_schema = types.Schema.model_validate(
            sanitize_schema_for_gemini(defn.parameters_schema)
        )
        assert parsed_schema.type == types.Type.OBJECT

        # Tier-1 allowlisted tool executes without confirmation gate
        read_res = await registry.execute_call(
            ToolCall(id="c1", name="mcp_vault_read_item", arguments={"item_id": "42"})
        )
        assert read_res.ok is True
        assert "called read_item" in read_res.content

        # Tier-2 non-allowlisted tool is denied when no confirmation gate is provided
        denied_res = await registry.execute_call(
            ToolCall(id="c2", name="mcp_vault_delete_item", arguments={"item_id": "42"})
        )
        assert denied_res.ok is False

        # Tier-2 tool succeeds when explicitly approved via ConfirmationGate
        gate = ConfirmationGate()

        async def approve(req: Any) -> None:
            gate.resolve(req.confirm_id, True)

        approved_res = await registry.execute_call(
            ToolCall(id="c3", name="mcp_vault_delete_item", arguments={"item_id": "42"}),
            gate=gate,
            on_confirm_request=approve,
        )
        assert approved_res.ok is True
        assert "called delete_item" in approved_res.content
    finally:
        await manager.close()


async def test_mcp_manager_isolates_failing_servers_gracefully() -> None:
    good_proc = _FakeMCPProcess(
        tools=[
            {
                "name": "status",
                "description": "Check status.",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]
    )

    async def factory(cfg: MCPServerConfig) -> _FakeMCPProcess:
        if cfg.name == "broken":
            raise FileNotFoundError("binary does not exist")
        return good_proc

    configs = [
        MCPServerConfig(name="broken", command=["nonexistent-mcp-bin"]),
        MCPServerConfig(name="healthy", command=["good-mcp-bin"]),
    ]
    registry = ToolRegistry()
    manager = MCPManager(configs, subprocess_factory=factory)

    count = await manager.start(registry)
    assert count == 1
    assert registry.get("mcp_healthy_status") is not None

    await manager.close()
    assert good_proc.terminated is True
