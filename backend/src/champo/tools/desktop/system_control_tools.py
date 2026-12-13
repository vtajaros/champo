"""System control desktop tools (volume, media, brightness, notifications, clipboard)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.runner import (
    DEFAULT_MAX_OUTPUT_CHARS,
    DEFAULT_TIMEOUT_SEC,
    CommandRunner,
    run_exec,
    truncate_output,
)

VolumeAction = Literal["get", "set", "mute", "unmute", "toggle_mute"]
MediaAction = Literal["play_pause", "next", "previous", "stop", "status"]
NotificationUrgency = Literal["low", "normal", "critical"]

_DEFAULT_SINK = "@DEFAULT_AUDIO_SINK@"

_MEDIA_ARGS: dict[MediaAction, tuple[str, ...]] = {
    "play_pause": ("playerctl", "play-pause"),
    "next": ("playerctl", "next"),
    "previous": ("playerctl", "previous"),
    "stop": ("playerctl", "stop"),
    "status": ("playerctl", "status"),
}


class ControlVolumeArgs(BaseModel):
    """Arguments for control_volume."""

    model_config = ConfigDict(extra="forbid")

    action: VolumeAction = Field(
        description="Audio sink action: get, set, mute, unmute, or toggle_mute.",
    )
    percent: int | None = Field(
        default=None,
        ge=0,
        le=100,
        description="Target volume percentage (0-100); required when action is 'set'.",
    )

    @model_validator(mode="after")
    def _validate_percent(self) -> ControlVolumeArgs:
        if self.action == "set" and self.percent is None:
            raise ValueError("'percent' is required when action is 'set'.")
        return self


class ControlVolumeTool(BaseTool):
    """Control the default PipeWire audio sink volume via wpctl."""

    name = "control_volume"
    description = "Get or adjust the system audio volume or mute state via wpctl."
    tier = PermissionTier.REVERSIBLE
    args_model = ControlVolumeArgs
    required_binaries = ("wpctl",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, ControlVolumeArgs) else ControlVolumeArgs.model_validate(args)
        )
        if parsed.action == "get":
            argv: tuple[str, ...] = ("wpctl", "get-volume", _DEFAULT_SINK)
        elif parsed.action == "set":
            argv = ("wpctl", "set-volume", _DEFAULT_SINK, f"{parsed.percent}%")
        elif parsed.action == "mute":
            argv = ("wpctl", "set-mute", _DEFAULT_SINK, "1")
        elif parsed.action == "unmute":
            argv = ("wpctl", "set-mute", _DEFAULT_SINK, "0")
        else:
            argv = ("wpctl", "set-mute", _DEFAULT_SINK, "toggle")

        try:
            res = await self._runner(argv, None, DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(call_id="", name=self.name, ok=False, content="wpctl timed out.")

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Volume command failed: {err}",
            )

        out = res.stdout.strip()
        summary = out if out else f"Volume action '{parsed.action}' applied."
        return ToolResult(call_id="", name=self.name, ok=True, content=truncate_output(summary))


class ControlMediaArgs(BaseModel):
    """Arguments for control_media."""

    model_config = ConfigDict(extra="forbid")

    action: MediaAction = Field(
        description="MPRIS media action: play_pause, next, previous, stop, or status.",
    )


class ControlMediaTool(BaseTool):
    """Control MPRIS media playback via playerctl."""

    name = "control_media"
    description = "Control media playback (play/pause, next, previous, stop, status) via playerctl."
    tier = PermissionTier.REVERSIBLE
    args_model = ControlMediaArgs
    required_binaries = ("playerctl",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, ControlMediaArgs) else ControlMediaArgs.model_validate(args)
        )
        argv = _MEDIA_ARGS[parsed.action]
        try:
            res = await self._runner(argv, None, DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(call_id="", name=self.name, ok=False, content="playerctl timed out.")

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Media command failed: {err}",
            )

        out = res.stdout.strip()
        summary = out if out else f"Media action '{parsed.action}' executed."
        return ToolResult(call_id="", name=self.name, ok=True, content=truncate_output(summary))


class ControlBrightnessArgs(BaseModel):
    """Arguments for control_brightness."""

    model_config = ConfigDict(extra="forbid")

    percent: int = Field(
        ge=5,
        le=100,
        description="Target screen brightness percentage (clamped 5-100 to avoid black screen).",
    )


class ControlBrightnessTool(BaseTool):
    """Set screen backlight brightness safely via brightnessctl."""

    name = "control_brightness"
    description = "Set screen backlight brightness between 5% and 100% via brightnessctl."
    tier = PermissionTier.REVERSIBLE
    args_model = ControlBrightnessArgs
    required_binaries = ("brightnessctl",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, ControlBrightnessArgs)
            else ControlBrightnessArgs.model_validate(args)
        )
        try:
            res = await self._runner(
                ("brightnessctl", "set", f"{parsed.percent}%"),
                None,
                DEFAULT_TIMEOUT_SEC,
            )
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="brightnessctl timed out.",
            )

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Brightness command failed: {err}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Set brightness to {parsed.percent}%.",
        )


class SendNotificationArgs(BaseModel):
    """Arguments for send_notification."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200, description="Notification title.")
    body: str = Field(default="", max_length=1000, description="Optional notification body text.")
    urgency: NotificationUrgency = Field(
        default="normal",
        description="Notification urgency level: low, normal, or critical.",
    )


class SendNotificationTool(BaseTool):
    """Send a desktop notification via notify-send."""

    name = "send_notification"
    description = "Send a desktop notification with title, optional body, and urgency level."
    tier = PermissionTier.REVERSIBLE
    args_model = SendNotificationArgs
    required_binaries = ("notify-send",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, SendNotificationArgs)
            else SendNotificationArgs.model_validate(args)
        )
        argv = ("notify-send", "-u", parsed.urgency, "--", parsed.title, parsed.body)
        try:
            res = await self._runner(argv, None, DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="notify-send timed out.",
            )

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to send notification: {err}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Notification sent: {parsed.title}",
        )


class ClipboardReadArgs(BaseModel):
    """Arguments for clipboard_read (takes no parameters)."""

    model_config = ConfigDict(extra="forbid")


class ClipboardReadTool(BaseTool):
    """Read text from the Wayland clipboard via wl-paste."""

    name = "clipboard_read"
    description = (
        "Read the current text contents of the Wayland clipboard (truncated to 4000 chars)."
    )
    tier = PermissionTier.READ_ONLY
    args_model = ClipboardReadArgs
    required_binaries = ("wl-paste",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        _ = (
            args
            if isinstance(args, ClipboardReadArgs)
            else ClipboardReadArgs.model_validate(args)
        )
        try:
            res = await self._runner(("wl-paste", "--no-newline"), None, DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(call_id="", name=self.name, ok=False, content="wl-paste timed out.")

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to read clipboard: {err}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=truncate_output(res.stdout, max_chars=DEFAULT_MAX_OUTPUT_CHARS),
        )


class ClipboardWriteArgs(BaseModel):
    """Arguments for clipboard_write."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(
        max_length=100_000,
        description="Text content to copy to the Wayland clipboard.",
    )


class ClipboardWriteTool(BaseTool):
    """Write text to the Wayland clipboard via wl-copy stdin."""

    name = "clipboard_write"
    description = "Copy text into the Wayland clipboard via wl-copy."
    tier = PermissionTier.REVERSIBLE
    args_model = ClipboardWriteArgs
    required_binaries = ("wl-copy",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, ClipboardWriteArgs)
            else ClipboardWriteArgs.model_validate(args)
        )
        try:
            res = await self._runner(
                ("wl-copy",),
                parsed.text.encode("utf-8"),
                DEFAULT_TIMEOUT_SEC,
            )
        except TimeoutError:
            return ToolResult(call_id="", name=self.name, ok=False, content="wl-copy timed out.")

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to write clipboard: {err}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Copied {len(parsed.text)} characters to clipboard.",
        )
