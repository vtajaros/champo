"""Direct Unix domain socket tools for the Tether Rust daemon ($XDG_RUNTIME_DIR/tether.sock)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool

TetherOpRunner = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
TetherSnapshotReader = Callable[[], Awaitable[dict[str, Any]]]


def default_tether_socket_path() -> Path:
    """Resolve Tether's NDJSON Unix domain socket path."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "tether.sock"
    return Path(f"/run/user/{os.getuid()}/tether.sock")


async def send_tether_op(
    op: str,
    fields: dict[str, Any],
    *,
    socket_path: Path | None = None,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Send a single NDJSON v1 request to Tether and return its correlated response."""
    path = socket_path if socket_path is not None else default_tether_socket_path()
    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection(str(path), limit=1024 * 1024),
        timeout=timeout_sec,
    )
    req_id = f"champo-{uuid.uuid4().hex[:8]}"
    payload = {"op": op, "req_id": req_id, **fields}
    try:
        writer.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()
        while True:
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout_sec)
            if not raw:
                raise ConnectionError("Tether closed connection before responding.")
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("type") == "response" and msg.get("req_id") == req_id:
                return dict(msg)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def read_tether_snapshot(
    *,
    socket_path: Path | None = None,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Connect to Tether and return the initial live ``snapshot`` payload."""
    path = socket_path if socket_path is not None else default_tether_socket_path()
    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection(str(path), limit=1024 * 1024),
        timeout=timeout_sec,
    )
    try:
        while True:
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout_sec)
            if not raw:
                raise ConnectionError("Tether closed connection before sending snapshot.")
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("type") == "snapshot":
                return dict(msg)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


class TetherAddTimerArgs(BaseModel):
    """Arguments for tether_add_timer."""

    model_config = ConfigDict(extra="forbid")

    duration_seconds: int = Field(
        ge=1,
        le=86400,
        description="Timer countdown duration in seconds (1 to 86400).",
    )
    label: str = Field(
        default="",
        max_length=120,
        description="Optional label for the timer or reminder (e.g. 'Tea', 'Stretch').",
    )
    kind: Literal["timer", "reminder"] = Field(
        default="timer",
        description="Whether to create a 'timer' or a 'reminder' in Tether.",
    )


class TetherAddTimerTool(BaseTool):
    """Create a live countdown timer or timed reminder directly in the Tether Quickshell app."""

    name = "tether_add_timer"
    description = (
        "Set a countdown timer or timed reminder with an optional label directly in the "
        "Tether desktop timer app."
    )
    tier = PermissionTier.REVERSIBLE
    args_model = TetherAddTimerArgs

    def __init__(self, *, op_runner: TetherOpRunner | None = None) -> None:
        self._op_runner = op_runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, TetherAddTimerArgs)
            else TetherAddTimerArgs.model_validate(args)
        )
        runner = self._op_runner if self._op_runner is not None else send_tether_op
        try:
            resp = await runner(
                "timer.add",
                {
                    "kind": parsed.kind,
                    "duration_ms": parsed.duration_seconds * 1000,
                    "label": parsed.label.strip(),
                },
            )
        except Exception as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Could not reach Tether daemon: {exc}",
            )
        if not resp.get("ok"):
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Tether rejected timer: {resp.get('error', 'unknown error')}",
            )
        lbl = f" ('{parsed.label.strip()}')" if parsed.label.strip() else ""
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Started Tether {parsed.kind} for {parsed.duration_seconds}s{lbl}.",
        )


class TetherAddTaskArgs(BaseModel):
    """Arguments for tether_add_task."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(
        min_length=1,
        max_length=200,
        description="Task title to add to Tether's task list.",
    )
    priority: int = Field(
        default=0,
        ge=0,
        le=3,
        description="Task priority (0=normal, 1=low, 2=medium, 3=high).",
    )
    estimated_pomos: int = Field(
        default=0,
        ge=0,
        le=20,
        description="Optional estimated Pomodoro sessions for this task.",
    )


class TetherAddTaskTool(BaseTool):
    """Add a new task directly to Tether's Quickshell task list."""

    name = "tether_add_task"
    description = "Add a new task with optional priority and Pomodoro estimate to Tether."
    tier = PermissionTier.REVERSIBLE
    args_model = TetherAddTaskArgs

    def __init__(self, *, op_runner: TetherOpRunner | None = None) -> None:
        self._op_runner = op_runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, TetherAddTaskArgs) else TetherAddTaskArgs.model_validate(args)
        )
        runner = self._op_runner if self._op_runner is not None else send_tether_op
        try:
            resp = await runner(
                "task.add",
                {
                    "title": parsed.title.strip(),
                    "priority": parsed.priority,
                    "estimated_pomos": parsed.estimated_pomos,
                },
            )
        except Exception as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Could not reach Tether daemon: {exc}",
            )
        if not resp.get("ok"):
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Tether rejected task: {resp.get('error', 'unknown error')}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Added Tether task: '{parsed.title.strip()}'.",
        )


class TetherStatusArgs(BaseModel):
    """Arguments for tether_status."""

    model_config = ConfigDict(extra="forbid")


class TetherStatusTool(BaseTool):
    """Read live timers, Pomodoro state, and open tasks from Tether."""

    name = "tether_status"
    description = "Inspect active timers, Pomodoro status, and open tasks in Tether."
    tier = PermissionTier.READ_ONLY
    args_model = TetherStatusArgs

    def __init__(self, *, snapshot_reader: TetherSnapshotReader | None = None) -> None:
        self._snapshot_reader = snapshot_reader

    async def execute(self, args: BaseModel) -> ToolResult:
        _ = args if isinstance(args, TetherStatusArgs) else TetherStatusArgs.model_validate(args)
        reader = (
            self._snapshot_reader
            if self._snapshot_reader is not None
            else read_tether_snapshot
        )
        try:
            snap = await reader()
        except Exception as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Could not reach Tether daemon: {exc}",
            )

        timers = snap.get("timers", [])
        tasks = [t for t in snap.get("tasks", []) if isinstance(t, dict) and not t.get("completed")]
        pomo = snap.get("pomodoro", {})

        lines: list[str] = []
        pomo_status = pomo.get("status", "idle") if isinstance(pomo, dict) else "idle"
        pomo_phase = pomo.get("phase", "idle") if isinstance(pomo, dict) else "idle"
        lines.append(f"Pomodoro: {pomo_status} ({pomo_phase})")

        if timers:
            timer_strs = []
            for t in timers[:10]:
                if not isinstance(t, dict):
                    continue
                lbl = t.get("label") or t.get("kind") or "timer"
                st = t.get("state", "unknown")
                rem_s = int(t.get("remaining_ms", 0)) // 1000
                timer_strs.append(f"{lbl} [{st}, {rem_s}s]")
            lines.append("Timers: " + ", ".join(timer_strs))
        else:
            lines.append("Timers: none")

        if tasks:
            task_strs = [str(t.get("title", "untitled")) for t in tasks[:10]]
            lines.append(f"Open tasks ({len(tasks)}): " + "; ".join(task_strs))
        else:
            lines.append("Open tasks: none")

        return ToolResult(call_id="", name=self.name, ok=True, content="\n".join(lines))


class TetherPomodoroArgs(BaseModel):
    """Arguments for tether_pomodoro."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["start", "pause", "resume", "stop", "skip"] = Field(
        description="Pomodoro action to send to Tether."
    )


class TetherPomodoroTool(BaseTool):
    """Control Tether's Pomodoro timer (start, pause, resume, stop, skip)."""

    name = "tether_pomodoro"
    description = "Start, pause, resume, stop, or skip the Pomodoro timer in Tether."
    tier = PermissionTier.REVERSIBLE
    args_model = TetherPomodoroArgs

    def __init__(self, *, op_runner: TetherOpRunner | None = None) -> None:
        self._op_runner = op_runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, TetherPomodoroArgs)
            else TetherPomodoroArgs.model_validate(args)
        )
        runner = self._op_runner if self._op_runner is not None else send_tether_op
        op_name = f"pomo.{parsed.action}"
        try:
            resp = await runner(op_name, {})
        except Exception as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Could not reach Tether daemon: {exc}",
            )
        if not resp.get("ok"):
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Tether rejected {op_name}: {resp.get('error', 'unknown error')}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Tether Pomodoro action '{parsed.action}' succeeded.",
        )
