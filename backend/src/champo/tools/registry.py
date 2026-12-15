"""Tool registry with 3-tier permission gating, validation, and dependency checks."""

from __future__ import annotations

import asyncio
import copy
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import ValidationError

from champo.core.models import PermissionTier, ToolCall, ToolDefinition, ToolResult
from champo.tools.base import BaseTool, ConfirmationRequest, ToolStatus, ToolStatusUpdate

_SUMMARY_MAX_LEN = 160
_TIMEOUT_DENY_MESSAGE = "Tool execution timed out waiting for confirmation (auto-denied)."
_USER_DENY_MESSAGE = "Tool execution denied by user."
_NO_GATE_DENY_MESSAGE = "Tool execution denied: confirmation gate unavailable."


def _now_ms() -> int:
    return int(time.time() * 1000)


def _summarize(text: str) -> str:
    """Produce a concise single-line summary for tool status updates."""
    stripped = text.strip()
    first_line = stripped.splitlines()[0] if stripped else ""
    if len(first_line) <= _SUMMARY_MAX_LEN:
        return first_line
    return f"{first_line[: _SUMMARY_MAX_LEN - 3]}..."


def _format_validation_error(tool_name: str, exc: ValidationError) -> str:
    """Format a Pydantic ValidationError concisely for tool results and logs."""
    parts = [
        f"{'.'.join(str(loc) for loc in err['loc']) or 'arguments'}: {err['msg']}"
        for err in exc.errors()
    ]
    return f"Invalid arguments for '{tool_name}': {'; '.join(parts)}"


class ConfirmationGate:
    """Tracks pending Tier-2 confirmations with idempotent resolution and snapshot replay."""

    def __init__(self) -> None:
        self._pending: dict[str, tuple[ConfirmationRequest, asyncio.Future[bool]]] = {}

    def create_pending(
        self,
        tool: BaseTool,
        call_id: str,
        arguments: dict[str, Any],
        timeout_sec: float,
        *,
        now_ms: int | None = None,
    ) -> tuple[ConfirmationRequest, asyncio.Future[bool]]:
        """Create and register a pending confirmation request and its awaiting future."""
        created_ms = _now_ms() if now_ms is None else now_ms
        timeout_ms = max(0, int(round(timeout_sec * 1000)))
        confirm_id = f"cf_{uuid.uuid4().hex[:12]}"
        request = ConfirmationRequest(
            confirm_id=confirm_id,
            call_id=call_id,
            tool_name=tool.name,
            tier=tool.tier,
            description=tool.description,
            arguments=copy.deepcopy(arguments),
            expires_at_ms=created_ms + timeout_ms,
            remaining_ms=timeout_ms,
            auto_open=True,
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[confirm_id] = (request, future)
        return request, future

    def resolve(self, confirm_id: str, approved: bool) -> bool:
        """Resolve a pending confirmation once; returns True only for the first valid decision."""
        entry = self._pending.pop(confirm_id, None)
        if entry is None:
            return False
        _, future = entry
        if future.done():
            return False
        future.set_result(approved)
        return True

    def discard(self, confirm_id: str) -> None:
        """Remove a pending confirmation without resolving it (e.g. after timeout or cancel)."""
        self._pending.pop(confirm_id, None)

    def cancel_all(self) -> None:
        """Deny and clear all pending confirmations (e.g. when a turn is cancelled)."""
        entries = list(self._pending.values())
        self._pending.clear()
        for _, future in entries:
            if not future.done():
                future.set_result(False)

    def list_pending(self, now_ms: int | None = None) -> list[ConfirmationRequest]:
        """Return active confirmation requests with recomputed remaining_ms for snapshots."""
        current_ms = _now_ms() if now_ms is None else now_ms
        active: list[ConfirmationRequest] = []
        for request, future in self._pending.values():
            if future.done():
                continue
            remaining = max(0, request.expires_at_ms - current_ms)
            active.append(request.model_copy(update={"remaining_ms": remaining}))
        return active


class ToolRegistry:
    """Central registry and safe execution dispatcher for CHAMPO tools."""

    def __init__(self) -> None:
        self._tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> None:
        """Register a tool, rejecting duplicate names."""
        if tool.name in self._tools:
            raise ValueError(f"Tool '{tool.name}' is already registered.")
        self._tools[tool.name] = tool

    def get(self, name: str, *, include_dev: bool = False) -> BaseTool | None:
        """Retrieve a tool by name, hiding dev_only tools unless include_dev=True."""
        tool = self._tools.get(name)
        if tool is None:
            return None
        if tool.dev_only and not include_dev:
            return None
        return tool

    def list_definitions(self, *, include_dev: bool = False) -> list[ToolDefinition]:
        """Return schemas for visible tools whose binary dependencies are satisfied."""
        definitions: list[ToolDefinition] = []
        for tool in self._tools.values():
            if tool.dev_only and not include_dev:
                continue
            if tool.check_dependencies():
                continue
            definitions.append(tool.to_definition())
        return definitions

    def list_unavailable(self, *, include_dev: bool = False) -> dict[str, list[str]]:
        """Return a mapping of visible tool names to their missing required binaries."""
        unavailable: dict[str, list[str]] = {}
        for tool in self._tools.values():
            if tool.dev_only and not include_dev:
                continue
            missing = tool.check_dependencies()
            if missing:
                unavailable[tool.name] = missing
        return unavailable

    async def execute_call(
        self,
        call: ToolCall,
        *,
        include_dev: bool = False,
        on_status: Callable[[ToolStatusUpdate], Awaitable[None]] | None = None,
        on_confirm_request: Callable[[ConfirmationRequest], Awaitable[None]] | None = None,
        gate: ConfirmationGate | None = None,
        confirm_timeout_sec: float = 60.0,
    ) -> ToolResult:
        """Validate, permission-gate, and execute a normalized ToolCall safely."""

        async def _emit(
            status: ToolStatus,
            *,
            tier: PermissionTier,
            summary: str,
            toast: bool,
            detail: str = "",
            output_dir: str | None = None,
        ) -> None:
            if on_status is not None:
                await on_status(
                    ToolStatusUpdate(
                        call_id=call.id,
                        tool_name=call.name,
                        tier=tier,
                        status=status,
                        summary=summary,
                        toast=toast,
                        detail=detail,
                        output_dir=output_dir,
                    )
                )

        tool = self.get(call.name, include_dev=include_dev)
        if tool is None:
            raw_tool = self._tools.get(call.name)
            tier = raw_tool.tier if raw_tool is not None else PermissionTier.READ_ONLY
            msg = (
                f"Tool '{call.name}' is disabled (dev-only)."
                if raw_tool is not None and raw_tool.dev_only
                else f"Unknown tool '{call.name}'."
            )
            await _emit("failed", tier=tier, summary=msg, toast=False)
            return ToolResult(call_id=call.id, name=call.name, ok=False, content=msg)

        missing = tool.check_dependencies()
        if missing:
            msg = f"Tool '{tool.name}' unavailable: missing required binaries: {', '.join(missing)}"
            await _emit("failed", tier=tool.tier, summary=msg, toast=False)
            return ToolResult(call_id=call.id, name=tool.name, ok=False, content=msg)

        try:
            validated_args = tool.args_model.model_validate(call.arguments)
        except ValidationError as exc:
            msg = _format_validation_error(tool.name, exc)
            await _emit("failed", tier=tool.tier, summary=msg, toast=False)
            return ToolResult(call_id=call.id, name=tool.name, ok=False, content=msg)

        if tool.tier is PermissionTier.DESTRUCTIVE:
            if gate is None or on_confirm_request is None:
                await _emit(
                    "denied",
                    tier=tool.tier,
                    summary=_NO_GATE_DENY_MESSAGE,
                    toast=True,
                )
                return ToolResult(
                    call_id=call.id,
                    name=tool.name,
                    ok=False,
                    content=_NO_GATE_DENY_MESSAGE,
                )

            request, future = gate.create_pending(
                tool=tool,
                call_id=call.id,
                arguments=validated_args.model_dump(mode="json"),
                timeout_sec=confirm_timeout_sec,
            )
            await _emit(
                "awaiting_confirm",
                tier=tool.tier,
                summary=f"Awaiting confirmation for {tool.name}",
                toast=False,
            )
            try:
                await on_confirm_request(request)
                approved = await asyncio.wait_for(future, timeout=confirm_timeout_sec)
            except TimeoutError:
                gate.discard(request.confirm_id)
                await _emit(
                    "timed_out",
                    tier=tool.tier,
                    summary=_TIMEOUT_DENY_MESSAGE,
                    toast=True,
                )
                return ToolResult(
                    call_id=call.id,
                    name=tool.name,
                    ok=False,
                    content=_TIMEOUT_DENY_MESSAGE,
                )
            finally:
                gate.discard(request.confirm_id)

            if not approved:
                await _emit(
                    "denied",
                    tier=tool.tier,
                    summary=_USER_DENY_MESSAGE,
                    toast=True,
                )
                return ToolResult(
                    call_id=call.id,
                    name=tool.name,
                    ok=False,
                    content=_USER_DENY_MESSAGE,
                )

        outcome_toast = tool.tier is not PermissionTier.READ_ONLY
        await _emit(
            "running",
            tier=tool.tier,
            summary=f"Running {tool.name}",
            toast=False,
        )

        try:
            raw_result = await tool.execute(validated_args)
        except Exception as exc:
            msg = f"Tool '{tool.name}' failed: {type(exc).__name__}: {exc}"
            await _emit("failed", tier=tool.tier, summary=msg, toast=outcome_toast)
            return ToolResult(call_id=call.id, name=tool.name, ok=False, content=msg)

        result = raw_result.model_copy(update={"call_id": call.id, "name": tool.name})
        final_status: ToolStatus = "succeeded" if result.ok else "failed"
        raw_out_dir = (
            result.metadata.get("output_dir") if isinstance(result.metadata, dict) else None
        )
        out_dir_str = str(raw_out_dir).strip() if raw_out_dir else None
        await _emit(
            final_status,
            tier=tool.tier,
            summary=_summarize(result.content),
            toast=outcome_toast,
            detail=result.content[:4000] if result.content else "",
            output_dir=out_dir_str,
        )
        return result
