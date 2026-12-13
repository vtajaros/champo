"""Pure-asyncio JSON-RPC 2.0 stdio MCP client bridge and ToolRegistry adapter."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from champo.core.models import PermissionTier, ToolDefinition, ToolResult
from champo.providers.gemini_provider import sanitize_schema_for_gemini
from champo.tools.base import BaseTool
from champo.tools.registry import ToolRegistry

logger = logging.getLogger("champo.mcp")

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_]+")
_MCP_PROTOCOL_VERSION = "2024-11-05"


class MCPStdinLike(Protocol):
    """Minimal async stdin writer contract satisfied by asyncio.StreamWriter and fakes."""

    def write(self, data: bytes) -> None: ...
    async def drain(self) -> None: ...
    def close(self) -> None: ...


class MCPStdoutLike(Protocol):
    """Minimal async stdout reader contract satisfied by asyncio.StreamReader and fakes."""

    async def readline(self) -> bytes: ...


class MCPProcessLike(Protocol):
    """Minimal subprocess contract satisfied by asyncio.subprocess.Process and fakes."""

    @property
    def stdin(self) -> MCPStdinLike | None: ...

    @property
    def stdout(self) -> MCPStdoutLike | None: ...

    @property
    def returncode(self) -> int | None: ...

    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    async def wait(self) -> int: ...


class MCPServerConfig(BaseModel):
    """Configuration for a stdio Model Context Protocol (MCP) server."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    command: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    allowlisted_tools: list[str] = Field(default_factory=list)


SubprocessFactory = Callable[[MCPServerConfig], Awaitable[MCPProcessLike]]


async def _default_subprocess_factory(config: MCPServerConfig) -> MCPProcessLike:
    merged_env = dict(os.environ)
    merged_env.update(config.env)
    return await asyncio.create_subprocess_exec(
        *config.command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=merged_env,
    )


def _sanitize_identifier(raw: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", raw.strip()).strip("_")
    return cleaned or "unnamed"


def _format_mcp_result_content(result: dict[str, Any]) -> str:
    """Format an MCP ``tools/call`` result payload into concise text."""
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            elif isinstance(item, str):
                parts.append(item)
        if parts:
            return "\n".join(parts)
    if isinstance(content, str):
        return content
    return json.dumps(result, ensure_ascii=False)


class MCPStdioClient:
    """Async JSON-RPC 2.0 client communicating with an MCP server over stdio."""

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        subprocess_factory: SubprocessFactory | None = None,
        request_timeout_sec: float = 15.0,
    ) -> None:
        self.config = config
        self._subprocess_factory: SubprocessFactory = (
            subprocess_factory if subprocess_factory is not None else _default_subprocess_factory
        )
        self._request_timeout_sec = request_timeout_sec
        self._process: MCPProcessLike | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}

    async def connect(self) -> dict[str, Any]:
        """Launch the MCP subprocess and perform the ``initialize`` handshake."""
        if self._process is not None:
            raise RuntimeError(f"MCP client '{self.config.name}' is already connected.")

        proc = await self._subprocess_factory(self.config)
        if proc.stdin is None or proc.stdout is None:
            raise RuntimeError(f"MCP server '{self.config.name}' did not expose stdio pipes.")

        self._process = proc
        self._reader_task = asyncio.create_task(
            self._read_loop(proc.stdout),
            name=f"champo-mcp-reader-{self.config.name}",
        )

        try:
            init_result = await self._request(
                "initialize",
                {
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "champo", "version": "0.1.0"},
                },
            )
            await self._notify("notifications/initialized", {})
            return init_result
        except Exception:
            await self.close()
            raise

    async def list_tools(self) -> list[dict[str, Any]]:
        """Discover available tools via ``tools/list``."""
        result = await self._request("tools/list", {})
        raw_tools = result.get("tools")
        if not isinstance(raw_tools, list):
            return []
        return [t for t in raw_tools if isinstance(t, dict) and isinstance(t.get("name"), str)]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Invoke a remote MCP tool via ``tools/call``."""
        return await self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
        )

    async def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._process
        if proc is None or proc.stdin is None:
            raise RuntimeError(f"MCP server '{self.config.name}' is not connected.")
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            proc.stdin.write(encoded)
            await proc.stdin.drain()

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        await self._send_json(msg)

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = future

        try:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                }
            )
            response = await asyncio.wait_for(future, timeout=self._request_timeout_sec)
        finally:
            self._pending.pop(req_id, None)

        if "error" in response and response["error"] is not None:
            err = response["error"]
            err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise RuntimeError(f"MCP '{self.config.name}' {method} error: {err_msg}")

        result = response.get("result")
        return result if isinstance(result, dict) else {}

    async def _read_loop(self, stdout: MCPStdoutLike) -> None:
        try:
            while True:
                raw_line = await stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                req_id = msg.get("id")
                if isinstance(req_id, int):
                    fut = self._pending.get(req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("MCP reader loop for '%s' exited with error: %s", self.config.name, exc)
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(
                        ConnectionError(f"MCP server '{self.config.name}' closed stdout.")
                    )

    async def close(self) -> None:
        """Stop the reader task and cleanly terminate the MCP subprocess."""
        reader = self._reader_task
        self._reader_task = None
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader

        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError(f"MCP client '{self.config.name}' closed."))
        self._pending.clear()

        proc = self._process
        self._process = None
        if proc is None:
            return

        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()

        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, Exception):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()


class _MCPDynamicArgs(BaseModel):
    """Permissive Pydantic argument carrier for dynamically discovered MCP tools."""

    model_config = ConfigDict(extra="allow")


class MCPToolAdapter(BaseTool):
    """Wraps a remote MCP tool as a first-class CHAMPO BaseTool.

    Defaults to ``PermissionTier.DESTRUCTIVE`` (Tier 2 — Approve/Deny) unless the
    remote tool name is explicitly listed in ``server_config.allowlisted_tools``
    (which assigns ``PermissionTier.REVERSIBLE``, Tier 1).
    """

    args_model = _MCPDynamicArgs

    def __init__(
        self,
        *,
        client: MCPStdioClient,
        server_config: MCPServerConfig,
        tool_spec: dict[str, Any],
    ) -> None:
        remote_name = str(tool_spec["name"])
        self._client = client
        self._server_config = server_config
        self._remote_name = remote_name
        self.name = (
            f"mcp_{_sanitize_identifier(server_config.name)}_{_sanitize_identifier(remote_name)}"
        )
        raw_desc = tool_spec.get("description")
        self.description = (
            str(raw_desc).strip()
            if isinstance(raw_desc, str) and raw_desc.strip()
            else f"MCP tool '{remote_name}' from server '{server_config.name}'."
        )
        self.tier = (
            PermissionTier.REVERSIBLE
            if remote_name in server_config.allowlisted_tools
            else PermissionTier.DESTRUCTIVE
        )
        raw_schema = tool_spec.get("inputSchema")
        schema_dict = raw_schema if isinstance(raw_schema, dict) else {"type": "object"}
        sanitized = sanitize_schema_for_gemini(schema_dict)
        if sanitized.get("type") != "object":
            sanitized = {"type": "object", "properties": {}}
        self._parameters_schema: dict[str, Any] = sanitized

    def to_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters_schema=dict(self._parameters_schema),
        )

    async def execute(self, args: BaseModel) -> ToolResult:
        payload = args.model_dump(mode="json")
        result = await self._client.call_tool(self._remote_name, payload)
        is_error = bool(result.get("isError", False))
        content = _format_mcp_result_content(result)
        return ToolResult(
            call_id="",
            name=self.name,
            ok=not is_error,
            content=content,
            metadata={
                "mcp_server": self._server_config.name,
                "mcp_tool": self._remote_name,
            },
        )


class MCPManager:
    """Lifecycle manager connecting configured MCP stdio servers and registering tools."""

    def __init__(
        self,
        configs: Sequence[MCPServerConfig],
        *,
        subprocess_factory: SubprocessFactory | None = None,
    ) -> None:
        self._configs = list(configs)
        self._subprocess_factory = subprocess_factory
        self._clients: list[MCPStdioClient] = []

    async def start(self, registry: ToolRegistry) -> int:
        """Connect all configured MCP servers and register discovered tools gracefully."""
        registered = 0
        for cfg in self._configs:
            client = MCPStdioClient(cfg, subprocess_factory=self._subprocess_factory)
            try:
                await client.connect()
                tool_specs = await client.list_tools()
            except Exception as exc:
                logger.warning(
                    "Failed to connect MCP server '%s': %s (continuing without it)",
                    cfg.name,
                    exc,
                )
                with contextlib.suppress(Exception):
                    await client.close()
                continue

            self._clients.append(client)
            for spec in tool_specs:
                adapter = MCPToolAdapter(
                    client=client,
                    server_config=cfg,
                    tool_spec=spec,
                )
                try:
                    registry.register(adapter)
                    registered += 1
                except ValueError as exc:
                    logger.warning("Skipping duplicate MCP tool '%s': %s", adapter.name, exc)

            logger.info(
                "Connected MCP server '%s' (%d tool(s) discovered).",
                cfg.name,
                len(tool_specs),
            )
        return registered

    async def close(self) -> None:
        """Close all active MCP server connections cleanly."""
        clients = list(self._clients)
        self._clients.clear()
        for client in clients:
            with contextlib.suppress(Exception):
                await client.close()
