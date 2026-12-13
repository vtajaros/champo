"""Tier-0 read-only built-in tool for summarizing host system metrics."""

from __future__ import annotations

import platform
import time

import psutil  # type: ignore[import-untyped]
from pydantic import BaseModel

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool

_BYTES_PER_MB = 1024 * 1024


def _format_uptime(seconds: int) -> str:
    """Format an uptime duration in seconds as a concise human-readable string."""
    days, rem = divmod(seconds, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    else:
        parts.append(f"{secs}s")
    return " ".join(parts)


class GetSystemSummaryArgs(BaseModel):
    """Arguments for the get_system_summary tool (no parameters required)."""


class GetSystemSummaryTool(BaseTool):
    """Return read-only host OS/kernel, CPU %, RAM usage, and uptime metrics."""

    name = "get_system_summary"
    description = (
        "Return a read-only summary of the host operating system, kernel version, "
        "CPU usage percentage, RAM usage in MB, and system uptime."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GetSystemSummaryArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        _ = args
        os_name = platform.system()
        kernel = platform.release()
        arch = platform.machine()
        cpu_percent = float(psutil.cpu_percent(interval=None))
        vm = psutil.virtual_memory()
        ram_used_mb = round(vm.used / _BYTES_PER_MB)
        ram_total_mb = round(vm.total / _BYTES_PER_MB)
        ram_percent = float(vm.percent)
        uptime_seconds = max(0, int(time.time() - psutil.boot_time()))
        uptime_human = _format_uptime(uptime_seconds)

        content = (
            f"OS: {os_name} {kernel} ({arch}) | "
            f"CPU: {cpu_percent:.1f}% | "
            f"RAM: {ram_used_mb} / {ram_total_mb} MB ({ram_percent:.1f}%) | "
            f"Uptime: {uptime_human}"
        )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=content,
            metadata={
                "os": os_name,
                "kernel": kernel,
                "arch": arch,
                "cpu_percent": cpu_percent,
                "ram_used_mb": ram_used_mb,
                "ram_total_mb": ram_total_mb,
                "ram_percent": ram_percent,
                "uptime_seconds": uptime_seconds,
            },
        )
