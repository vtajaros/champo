"""Hyprland window and workspace management desktop tools."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.runner import (
    DEFAULT_TIMEOUT_SEC,
    CommandRunner,
    run_exec,
    truncate_output,
)

_HEX_ADDR_PATTERN = r"^0x[0-9a-fA-F]+$"
_CLASS_PATTERN = r"^[A-Za-z0-9._-]+$"


class ListWindowsArgs(BaseModel):
    """Arguments for list_windows (takes no parameters)."""

    model_config = ConfigDict(extra="forbid")


class ListWindowsTool(BaseTool):
    """List open Hyprland windows with workspace, class, title, and hex address."""

    name = "list_windows"
    description = (
        "List all currently open Hyprland windows with their workspace number, "
        "application class, title, and window address."
    )
    tier = PermissionTier.READ_ONLY
    args_model = ListWindowsArgs
    required_binaries = ("hyprctl",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        _ = args if isinstance(args, ListWindowsArgs) else ListWindowsArgs.model_validate(args)
        try:
            res = await self._runner(("hyprctl", "-j", "clients"), None, DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="hyprctl timed out while listing windows.",
            )

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to list windows: {err}",
            )

        try:
            clients: Any = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to parse hyprctl JSON output: {exc}",
            )

        if not isinstance(clients, list) or not clients:
            return ToolResult(call_id="", name=self.name, ok=True, content="No open windows.")

        lines: list[str] = []
        for client in clients:
            if not isinstance(client, dict):
                continue
            ws_obj = client.get("workspace")
            ws_id = ws_obj.get("id", "?") if isinstance(ws_obj, dict) else "?"
            win_class = str(client.get("class") or "unknown")
            title = str(client.get("title") or "")
            addr = str(client.get("address") or "")
            lines.append(f"[ws {ws_id}] {win_class} — {title} ({addr})")

        content = truncate_output("\n".join(lines)) if lines else "No open windows."
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=content,
            metadata={"count": len(lines)},
        )


class SwitchWorkspaceArgs(BaseModel):
    """Arguments for switch_workspace."""

    model_config = ConfigDict(extra="forbid")

    workspace: int = Field(
        ge=1,
        le=10,
        description="Target Hyprland workspace number (1 through 10).",
    )


class SwitchWorkspaceTool(BaseTool):
    """Switch the active Hyprland workspace."""

    name = "switch_workspace"
    description = "Switch Hyprland to the specified workspace number (1-10)."
    tier = PermissionTier.REVERSIBLE
    args_model = SwitchWorkspaceArgs
    required_binaries = ("hyprctl",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, SwitchWorkspaceArgs)
            else SwitchWorkspaceArgs.model_validate(args)
        )
        try:
            res = await self._runner(
                ("hyprctl", "dispatch", f"hl.dsp.focus({{ workspace = {parsed.workspace} }})"),
                None,
                DEFAULT_TIMEOUT_SEC,
            )
            if res.returncode != 0:
                res = await self._runner(
                    ("hyprctl", "dispatch", "workspace", str(parsed.workspace)),
                    None,
                    DEFAULT_TIMEOUT_SEC,
                )
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="hyprctl timed out while switching workspace.",
            )

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to switch workspace: {err}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Switched to workspace {parsed.workspace}.",
        )


class FocusWindowArgs(BaseModel):
    """Arguments for focus_window."""

    model_config = ConfigDict(extra="forbid")

    address: str | None = Field(
        default=None,
        pattern=_HEX_ADDR_PATTERN,
        description="Hex window address (e.g. '0x55a1bc') from list_windows.",
    )
    window_class: str | None = Field(
        default=None,
        pattern=_CLASS_PATTERN,
        description="Window class name (e.g. 'firefox', 'kitty').",
    )

    @model_validator(mode="after")
    def _require_target(self) -> FocusWindowArgs:
        if self.address is None and self.window_class is None:
            raise ValueError("Provide either 'address' or 'window_class'.")
        if self.address is not None and self.window_class is not None:
            raise ValueError("Provide only one of 'address' or 'window_class', not both.")
        return self


class FocusWindowTool(BaseTool):
    """Focus a Hyprland window by hex address or application class."""

    name = "focus_window"
    description = "Focus an open Hyprland window by its hex address or window class."
    tier = PermissionTier.REVERSIBLE
    args_model = FocusWindowArgs
    required_binaries = ("hyprctl",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, FocusWindowArgs) else FocusWindowArgs.model_validate(args)
        )
        selector = (
            f"address:{parsed.address}"
            if parsed.address is not None
            else f"class:{parsed.window_class}"
        )
        try:
            res = await self._runner(
                ("hyprctl", "dispatch", "focuswindow", selector),
                None,
                DEFAULT_TIMEOUT_SEC,
            )
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="hyprctl timed out while focusing window.",
            )

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to focus window ({selector}): {err}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Focused window {selector}.",
        )


class CloseWindowArgs(BaseModel):
    """Arguments for close_window."""

    model_config = ConfigDict(extra="forbid")

    address: str = Field(
        pattern=_HEX_ADDR_PATTERN,
        description="Exact hex window address (e.g. '0x55a1bc') to close.",
    )


class CloseWindowTool(BaseTool):
    """Close a Hyprland window by hex address (Tier-2 destructive)."""

    name = "close_window"
    description = (
        "Close an open Hyprland window by its exact hex address. "
        "Destructive: may discard unsaved work."
    )
    tier = PermissionTier.DESTRUCTIVE
    args_model = CloseWindowArgs
    required_binaries = ("hyprctl",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, CloseWindowArgs) else CloseWindowArgs.model_validate(args)
        )
        selector = f"address:{parsed.address}"
        try:
            res = await self._runner(
                ("hyprctl", "dispatch", "closewindow", selector),
                None,
                DEFAULT_TIMEOUT_SEC,
            )
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="hyprctl timed out while closing window.",
            )

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to close window ({selector}): {err}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Closed window {parsed.address}.",
        )
