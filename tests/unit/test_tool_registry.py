"""Unit tests for the 3-tier ToolRegistry, ConfirmationGate, and Phase 1 built-in tools."""

from __future__ import annotations

import asyncio
import datetime
import shutil

import pytest
from pydantic import BaseModel, Field

from champo.core.models import PermissionTier, ToolCall, ToolResult
from champo.tools.base import BaseTool, ConfirmationRequest, ToolStatusUpdate
from champo.tools.builtin import (
    DryRunAdminActionTool,
    GetCurrentTimeTool,
    GetSystemSummaryTool,
    register_builtin_tools,
)
from champo.tools.registry import ConfirmationGate, ToolRegistry


class EchoArgs(BaseModel):
    message: str = Field(..., min_length=1)


class EchoTier0Tool(BaseTool):
    name = "echo_read"
    description = "Read-only echo tool."
    tier = PermissionTier.READ_ONLY
    args_model = EchoArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        assert isinstance(args, EchoArgs)
        return ToolResult(call_id="", name=self.name, ok=True, content=f"echo:{args.message}")


class ReversibleTier1Tool(BaseTool):
    name = "toggle_lamp"
    description = "Reversible Tier-1 test tool."
    tier = PermissionTier.REVERSIBLE
    args_model = EchoArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        assert isinstance(args, EchoArgs)
        return ToolResult(call_id="", name=self.name, ok=True, content=f"toggled:{args.message}")


class MissingBinaryTool(BaseTool):
    name = "needs_nonexistent_bin"
    description = "Tool requiring a binary that does not exist."
    tier = PermissionTier.READ_ONLY
    args_model = EchoArgs
    required_binaries = ("champo_definitely_missing_binary_xyz_999",)

    async def execute(self, args: BaseModel) -> ToolResult:
        return ToolResult(call_id="", name=self.name, ok=True, content="unreachable")


class DevOnlyTool(BaseTool):
    name = "secret_dev_tool"
    description = "Visible only when include_dev=True."
    tier = PermissionTier.READ_ONLY
    args_model = EchoArgs
    dev_only = True

    async def execute(self, args: BaseModel) -> ToolResult:
        assert isinstance(args, EchoArgs)
        return ToolResult(call_id="", name=self.name, ok=True, content=f"dev:{args.message}")


class ExplodingTool(BaseTool):
    name = "exploding_tool"
    description = "Always raises an unexpected exception."
    tier = PermissionTier.REVERSIBLE
    args_model = EchoArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        raise RuntimeError("boom inside tool")


def test_register_rejects_duplicate_names_and_lists_definitions() -> None:
    registry = ToolRegistry()
    registry.register(EchoTier0Tool())
    registry.register(DevOnlyTool())
    registry.register(MissingBinaryTool())

    with pytest.raises(ValueError, match="already registered"):
        registry.register(EchoTier0Tool())

    # Default listing skips dev_only and missing-binary tools
    default_defs = registry.list_definitions()
    assert [d.name for d in default_defs] == ["echo_read"]
    assert "properties" in default_defs[0].parameters_schema
    assert "message" in default_defs[0].parameters_schema["properties"]

    # include_dev=True reveals dev_only tool, still skips missing-binary tool
    dev_defs = registry.list_definitions(include_dev=True)
    assert [d.name for d in dev_defs] == ["echo_read", "secret_dev_tool"]

    assert registry.get("secret_dev_tool") is None
    assert registry.get("secret_dev_tool", include_dev=True) is not None


async def test_tier0_executes_silently_without_toast() -> None:
    registry = ToolRegistry()
    registry.register(EchoTier0Tool())
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    result = await registry.execute_call(
        ToolCall(id="call_1", name="echo_read", arguments={"message": "hello"}),
        on_status=on_status,
    )

    assert result.call_id == "call_1"
    assert result.name == "echo_read"
    assert result.ok is True
    assert result.content == "echo:hello"
    assert [(s.status, s.toast, s.tier) for s in statuses] == [
        ("running", False, PermissionTier.READ_ONLY),
        ("succeeded", False, PermissionTier.READ_ONLY),
    ]


async def test_tier1_executes_and_emits_toast_on_outcome() -> None:
    registry = ToolRegistry()
    registry.register(ReversibleTier1Tool())
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    result = await registry.execute_call(
        ToolCall(id="call_2", name="toggle_lamp", arguments={"message": "desk"}),
        on_status=on_status,
    )

    assert result.ok is True
    assert result.content == "toggled:desk"
    assert [(s.status, s.toast, s.tier) for s in statuses] == [
        ("running", False, PermissionTier.REVERSIBLE),
        ("succeeded", True, PermissionTier.REVERSIBLE),
    ]


async def test_unknown_and_disabled_dev_tool_fail_cleanly() -> None:
    registry = ToolRegistry()
    registry.register(DevOnlyTool())
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    unknown = await registry.execute_call(
        ToolCall(id="c_u", name="nope", arguments={}),
        on_status=on_status,
    )
    assert unknown.ok is False
    assert unknown.call_id == "c_u"
    assert "nope" in unknown.content

    disabled = await registry.execute_call(
        ToolCall(id="c_d", name="secret_dev_tool", arguments={"message": "hi"}),
        include_dev=False,
        on_status=on_status,
    )
    assert disabled.ok is False
    assert disabled.call_id == "c_d"
    assert [s.status for s in statuses] == ["failed", "failed"]

    enabled = await registry.execute_call(
        ToolCall(id="c_e", name="secret_dev_tool", arguments={"message": "hi"}),
        include_dev=True,
    )
    assert enabled.ok is True
    assert enabled.content == "dev:hi"


async def test_pydantic_validation_error_rejected_before_execution() -> None:
    registry = ToolRegistry()
    registry.register(EchoTier0Tool())
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    result = await registry.execute_call(
        ToolCall(id="c_val", name="echo_read", arguments={"message": ""}),
        on_status=on_status,
    )

    assert result.ok is False
    assert result.call_id == "c_val"
    assert "message" in result.content
    assert [(s.status, s.toast) for s in statuses] == [("failed", False)]


async def test_missing_binary_rejected_via_shutil_which(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = MissingBinaryTool()
    assert tool.check_dependencies() == ["champo_definitely_missing_binary_xyz_999"]

    registry = ToolRegistry()
    registry.register(tool)
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    result = await registry.execute_call(
        ToolCall(id="c_bin", name="needs_nonexistent_bin", arguments={"message": "ok"}),
        on_status=on_status,
    )

    assert result.ok is False
    assert "champo_definitely_missing_binary_xyz_999" in result.content
    assert [s.status for s in statuses] == ["failed"]

    # When shutil.which finds the binary, tool becomes available
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/fake")
    assert tool.check_dependencies() == []
    assert [d.name for d in registry.list_definitions()] == ["needs_nonexistent_bin"]


async def test_unhandled_tool_exception_is_contained() -> None:
    registry = ToolRegistry()
    registry.register(ExplodingTool())
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    result = await registry.execute_call(
        ToolCall(id="c_boom", name="exploding_tool", arguments={"message": "kaboom"}),
        on_status=on_status,
    )

    assert result.ok is False
    assert result.call_id == "c_boom"
    assert "boom inside tool" in result.content
    assert [(s.status, s.toast) for s in statuses] == [
        ("running", False),
        ("failed", True),
    ]


class DestructiveArgs(BaseModel):
    target: str = Field(..., min_length=1)


class DestructiveTier2Tool(BaseTool):
    name = "purge_target"
    description = "Destructive Tier-2 test tool."
    tier = PermissionTier.DESTRUCTIVE
    args_model = DestructiveArgs

    def __init__(self) -> None:
        self.executed_targets: list[str] = []

    async def execute(self, args: BaseModel) -> ToolResult:
        assert isinstance(args, DestructiveArgs)
        self.executed_targets.append(args.target)
        return ToolResult(call_id="", name=self.name, ok=True, content=f"purged:{args.target}")


async def test_tier2_fails_closed_without_gate_or_callback() -> None:
    tool = DestructiveTier2Tool()
    registry = ToolRegistry()
    registry.register(tool)
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    res_no_gate = await registry.execute_call(
        ToolCall(id="c_t2_1", name="purge_target", arguments={"target": "logs"}),
        on_status=on_status,
    )
    assert res_no_gate.ok is False
    assert tool.executed_targets == []

    gate = ConfirmationGate()
    res_no_cb = await registry.execute_call(
        ToolCall(id="c_t2_2", name="purge_target", arguments={"target": "logs"}),
        on_status=on_status,
        gate=gate,
        on_confirm_request=None,
    )
    assert res_no_cb.ok is False
    assert tool.executed_targets == []
    assert [(s.status, s.toast) for s in statuses] == [("denied", True), ("denied", True)]


async def test_tier2_approval_executes_and_is_idempotent_on_double_resolve() -> None:
    tool = DestructiveTier2Tool()
    registry = ToolRegistry()
    registry.register(tool)
    gate = ConfirmationGate()
    statuses: list[ToolStatusUpdate] = []
    seen_requests: list[ConfirmationRequest] = []
    resolve_results: list[bool] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    async def on_confirm_request(req: ConfirmationRequest) -> None:
        seen_requests.append(req)
        assert len(gate.list_pending()) == 1
        # First resolve wins, second resolve is idempotent False
        resolve_results.append(gate.resolve(req.confirm_id, True))
        resolve_results.append(gate.resolve(req.confirm_id, False))
        resolve_results.append(gate.resolve("cf_unknown", True))

    result = await registry.execute_call(
        ToolCall(id="c_approve", name="purge_target", arguments={"target": "cache"}),
        on_status=on_status,
        on_confirm_request=on_confirm_request,
        gate=gate,
        confirm_timeout_sec=5.0,
    )

    assert result.ok is True
    assert result.content == "purged:cache"
    assert tool.executed_targets == ["cache"]
    assert resolve_results == [True, False, False]
    assert len(seen_requests) == 1
    assert seen_requests[0].tool_name == "purge_target"
    assert seen_requests[0].tier is PermissionTier.DESTRUCTIVE
    assert seen_requests[0].arguments == {"target": "cache"}
    assert seen_requests[0].auto_open is True
    assert gate.list_pending() == []
    assert [(s.status, s.toast) for s in statuses] == [
        ("awaiting_confirm", False),
        ("running", False),
        ("succeeded", True),
    ]


async def test_tier2_denial_blocks_execution_and_emits_denied_toast() -> None:
    tool = DestructiveTier2Tool()
    registry = ToolRegistry()
    registry.register(tool)
    gate = ConfirmationGate()
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    async def on_confirm_request(req: ConfirmationRequest) -> None:
        assert gate.resolve(req.confirm_id, False) is True

    result = await registry.execute_call(
        ToolCall(id="c_deny", name="purge_target", arguments={"target": "db"}),
        on_status=on_status,
        on_confirm_request=on_confirm_request,
        gate=gate,
        confirm_timeout_sec=5.0,
    )

    assert result.ok is False
    assert result.content == "Tool execution denied by user."
    assert tool.executed_targets == []
    assert gate.list_pending() == []
    assert [(s.status, s.toast) for s in statuses] == [
        ("awaiting_confirm", False),
        ("denied", True),
    ]


async def test_tier2_timeout_fails_closed_and_cleans_up_pending() -> None:
    tool = DestructiveTier2Tool()
    registry = ToolRegistry()
    registry.register(tool)
    gate = ConfirmationGate()
    statuses: list[ToolStatusUpdate] = []
    seen_confirm_id: str | None = None

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    async def on_confirm_request(req: ConfirmationRequest) -> None:
        nonlocal seen_confirm_id
        seen_confirm_id = req.confirm_id
        # Do not resolve — let it time out

    result = await registry.execute_call(
        ToolCall(id="c_timeout", name="purge_target", arguments={"target": "tmp"}),
        on_status=on_status,
        on_confirm_request=on_confirm_request,
        gate=gate,
        confirm_timeout_sec=0.05,
    )

    assert result.ok is False
    assert result.content == "Tool execution timed out waiting for confirmation (auto-denied)."
    assert tool.executed_targets == []
    assert gate.list_pending() == []
    assert seen_confirm_id is not None
    # Late approval after timeout must return False
    assert gate.resolve(seen_confirm_id, True) is False
    assert [(s.status, s.toast) for s in statuses] == [
        ("awaiting_confirm", False),
        ("timed_out", True),
    ]


async def test_confirmation_gate_list_pending_recomputes_remaining_ms_and_cancel_all() -> None:
    tool = DestructiveTier2Tool()
    gate = ConfirmationGate()

    req, future = gate.create_pending(
        tool=tool,
        call_id="c_snap",
        arguments={"target": "snapshots"},
        timeout_sec=60.0,
    )
    assert req.remaining_ms == 60_000

    halfway = req.expires_at_ms - 18_500
    pending_mid = gate.list_pending(now_ms=halfway)
    assert len(pending_mid) == 1
    assert pending_mid[0].confirm_id == req.confirm_id
    assert pending_mid[0].remaining_ms == 18_500

    # Clamps to zero if now_ms is past expires_at_ms
    pending_past = gate.list_pending(now_ms=req.expires_at_ms + 5_000)
    assert len(pending_past) == 1
    assert pending_past[0].remaining_ms == 0

    # cancel_all denies all pending futures and empties pending list
    gate.cancel_all()
    assert gate.list_pending() == []
    assert future.done() is True
    assert await future is False
    assert gate.resolve(req.confirm_id, True) is False


async def test_confirmation_gate_cancel_all_unblocks_waiting_execute_call() -> None:
    tool = DestructiveTier2Tool()
    registry = ToolRegistry()
    registry.register(tool)
    gate = ConfirmationGate()
    awaiting = asyncio.Event()

    async def on_confirm_request(_req: ConfirmationRequest) -> None:
        awaiting.set()

    task = asyncio.create_task(
        registry.execute_call(
            ToolCall(id="c_cancel", name="purge_target", arguments={"target": "all"}),
            on_confirm_request=on_confirm_request,
            gate=gate,
            confirm_timeout_sec=10.0,
        )
    )
    await awaiting.wait()
    gate.cancel_all()

    result = await task
    assert result.ok is False
    assert result.content == "Tool execution denied by user."
    assert tool.executed_targets == []


def test_register_builtin_tools_respects_dev_only_visibility() -> None:
    registry = ToolRegistry()
    register_builtin_tools(registry)

    assert [d.name for d in registry.list_definitions()] == [
        "get_current_time",
        "get_system_summary",
    ]
    assert [d.name for d in registry.list_definitions(include_dev=True)] == [
        "get_current_time",
        "get_system_summary",
        "dry_run_admin_action",
    ]
    assert isinstance(registry.get("get_current_time"), GetCurrentTimeTool)
    assert isinstance(registry.get("get_system_summary"), GetSystemSummaryTool)
    assert registry.get("dry_run_admin_action") is None
    assert isinstance(
        registry.get("dry_run_admin_action", include_dev=True),
        DryRunAdminActionTool,
    )


async def test_builtin_get_current_time_local_and_valid_timezone() -> None:
    registry = ToolRegistry()
    register_builtin_tools(registry)
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    local_res = await registry.execute_call(
        ToolCall(id="c_time_local", name="get_current_time", arguments={}),
        on_status=on_status,
    )
    assert local_res.ok is True
    assert "iso" in local_res.metadata
    parsed_local = datetime.datetime.fromisoformat(str(local_res.metadata["iso"]))
    assert parsed_local.tzinfo is not None
    assert str(local_res.metadata["iso"]) in local_res.content

    tokyo_res = await registry.execute_call(
        ToolCall(id="c_time_tokyo", name="get_current_time", arguments={"timezone": "Asia/Tokyo"}),
        on_status=on_status,
    )
    assert tokyo_res.ok is True
    assert tokyo_res.metadata["timezone"] == "Asia/Tokyo"
    assert "+09:00" in str(tokyo_res.metadata["iso"])
    assert "JST" in tokyo_res.content or "Asia/Tokyo" in tokyo_res.content

    assert [(s.status, s.toast) for s in statuses] == [
        ("running", False),
        ("succeeded", False),
        ("running", False),
        ("succeeded", False),
    ]


async def test_builtin_get_current_time_rejects_invalid_timezone() -> None:
    registry = ToolRegistry()
    register_builtin_tools(registry)
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    res = await registry.execute_call(
        ToolCall(
            id="c_time_bad",
            name="get_current_time",
            arguments={"timezone": "Mars/Olympus_Mons"},
        ),
        on_status=on_status,
    )
    assert res.ok is False
    assert "timezone" in res.content.lower()
    assert [(s.status, s.toast) for s in statuses] == [("failed", False)]


async def test_builtin_get_system_summary_returns_host_metrics_silently() -> None:
    registry = ToolRegistry()
    register_builtin_tools(registry)
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    res = await registry.execute_call(
        ToolCall(id="c_sys", name="get_system_summary", arguments={}),
        on_status=on_status,
    )

    assert res.ok is True
    assert "CPU:" in res.content
    assert "RAM:" in res.content
    assert "MB" in res.content
    assert "Uptime:" in res.content
    assert isinstance(res.metadata["os"], str) and res.metadata["os"]
    assert isinstance(res.metadata["kernel"], str) and res.metadata["kernel"]
    assert isinstance(res.metadata["cpu_percent"], float)
    assert isinstance(res.metadata["ram_used_mb"], int) and res.metadata["ram_used_mb"] >= 0
    assert isinstance(res.metadata["ram_total_mb"], int) and res.metadata["ram_total_mb"] > 0
    assert isinstance(res.metadata["uptime_seconds"], int) and res.metadata["uptime_seconds"] >= 0
    assert [(s.status, s.toast) for s in statuses] == [
        ("running", False),
        ("succeeded", False),
    ]


async def test_builtin_dry_run_admin_action_enforces_dev_flag_and_tier2_gate() -> None:
    registry = ToolRegistry()
    register_builtin_tools(registry)
    gate = ConfirmationGate()
    statuses: list[ToolStatusUpdate] = []

    async def on_status(update: ToolStatusUpdate) -> None:
        statuses.append(update)

    # Blocked when include_dev=False
    blocked = await registry.execute_call(
        ToolCall(id="c_dev_off", name="dry_run_admin_action", arguments={"target": "cache"}),
        include_dev=False,
        gate=gate,
    )
    assert blocked.ok is False

    # Approved when include_dev=True
    async def auto_approve(req: ConfirmationRequest) -> None:
        assert req.tool_name == "dry_run_admin_action"
        assert req.tier is PermissionTier.DESTRUCTIVE
        assert req.arguments == {"target": "cache"}
        gate.resolve(req.confirm_id, True)

    approved = await registry.execute_call(
        ToolCall(id="c_dev_on", name="dry_run_admin_action", arguments={"target": "cache"}),
        include_dev=True,
        on_status=on_status,
        on_confirm_request=auto_approve,
        gate=gate,
        confirm_timeout_sec=5.0,
    )
    assert approved.ok is True
    assert "cache" in approved.content
    assert "dry-run" in approved.content.lower()
    assert approved.metadata == {"target": "cache", "dry_run": True}
    assert [(s.status, s.toast) for s in statuses] == [
        ("awaiting_confirm", False),
        ("running", False),
        ("succeeded", True),
    ]
