"""Built-in Phase 1 tools for CHAMPO."""

from __future__ import annotations

from champo.tools.builtin.dev_confirm_tool import DryRunAdminActionArgs, DryRunAdminActionTool
from champo.tools.builtin.system_tool import GetSystemSummaryArgs, GetSystemSummaryTool
from champo.tools.builtin.time_tool import GetCurrentTimeArgs, GetCurrentTimeTool
from champo.tools.registry import ToolRegistry


def register_builtin_tools(registry: ToolRegistry) -> None:
    """Register all Phase 1 built-in tools into the provided ToolRegistry."""
    registry.register(GetCurrentTimeTool())
    registry.register(GetSystemSummaryTool())
    registry.register(DryRunAdminActionTool())


__all__ = [
    "DryRunAdminActionArgs",
    "DryRunAdminActionTool",
    "GetCurrentTimeArgs",
    "GetCurrentTimeTool",
    "GetSystemSummaryArgs",
    "GetSystemSummaryTool",
    "register_builtin_tools",
]
