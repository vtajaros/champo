"""Phase 3 desktop automation tools package and registry wiring."""

from __future__ import annotations

from champo.tools.desktop.app_tools import (
    LaunchAppArgs,
    LaunchAppTool,
    WebSearchArgs,
    WebSearchTool,
)
from champo.tools.desktop.desktop_context_tools import (
    GetAIUsageArgs,
    GetAIUsageTool,
    GetCalendarEventsArgs,
    GetCalendarEventsTool,
)
from champo.tools.desktop.gmail_tools import register_gmail_tools
from champo.tools.desktop.hyprland_tools import (
    CloseWindowArgs,
    CloseWindowTool,
    FocusWindowArgs,
    FocusWindowTool,
    ListWindowsArgs,
    ListWindowsTool,
    SwitchWorkspaceArgs,
    SwitchWorkspaceTool,
)
from champo.tools.desktop.media_tools import ConvertMediaArgs, ConvertMediaTool
from champo.tools.desktop.runner import (
    CommandResult,
    CommandRunner,
    resolve_home_path,
    run_exec,
    truncate_output,
)
from champo.tools.desktop.search_tools import (
    FindFilesArgs,
    FindFilesTool,
    SearchTextArgs,
    SearchTextTool,
)
from champo.tools.desktop.system_control_tools import (
    ClipboardReadArgs,
    ClipboardReadTool,
    ClipboardWriteArgs,
    ClipboardWriteTool,
    ControlBrightnessArgs,
    ControlBrightnessTool,
    ControlMediaArgs,
    ControlMediaTool,
    ControlVolumeArgs,
    ControlVolumeTool,
    SendNotificationArgs,
    SendNotificationTool,
)
from champo.tools.desktop.tether_tools import (
    TetherAddTaskTool,
    TetherAddTimerTool,
    TetherPomodoroTool,
    TetherStatusTool,
)
from champo.tools.desktop.weather_tools import GetWeatherArgs, GetWeatherTool
from champo.tools.desktop.workspace_tools import (
    FetchUrlTool,
    ListDirectoryTool,
    ReadFileTool,
    RunShellCommandTool,
    WriteFileTool,
)
from champo.tools.registry import ToolRegistry


def register_desktop_tools(registry: ToolRegistry) -> None:
    """Register all desktop automation & Tether tools into the provided ToolRegistry."""
    registry.register(ListWindowsTool())
    registry.register(SwitchWorkspaceTool())
    registry.register(FocusWindowTool())
    registry.register(CloseWindowTool())
    registry.register(LaunchAppTool())
    registry.register(WebSearchTool())
    registry.register(ControlVolumeTool())
    registry.register(ControlMediaTool())
    registry.register(ControlBrightnessTool())
    registry.register(SendNotificationTool())
    registry.register(ClipboardReadTool())
    registry.register(ClipboardWriteTool())
    registry.register(FindFilesTool())
    registry.register(SearchTextTool())
    registry.register(ConvertMediaTool())
    registry.register(TetherAddTimerTool())
    registry.register(TetherAddTaskTool())
    registry.register(TetherStatusTool())
    registry.register(TetherPomodoroTool())
    registry.register(GetWeatherTool())
    registry.register(GetCalendarEventsTool())
    registry.register(GetAIUsageTool())
    registry.register(ListDirectoryTool())
    registry.register(ReadFileTool())
    registry.register(WriteFileTool())
    registry.register(RunShellCommandTool())
    registry.register(FetchUrlTool())
    register_gmail_tools(registry)


__all__ = [
    "ClipboardReadArgs",
    "ClipboardReadTool",
    "ClipboardWriteArgs",
    "ClipboardWriteTool",
    "CloseWindowArgs",
    "CloseWindowTool",
    "CommandResult",
    "CommandRunner",
    "ControlBrightnessArgs",
    "ControlBrightnessTool",
    "ControlMediaArgs",
    "ControlMediaTool",
    "ControlVolumeArgs",
    "ControlVolumeTool",
    "ConvertMediaArgs",
    "ConvertMediaTool",
    "FindFilesArgs",
    "FindFilesTool",
    "FocusWindowArgs",
    "GetAIUsageArgs",
    "GetAIUsageTool",
    "GetCalendarEventsArgs",
    "GetCalendarEventsTool",
    "GetWeatherArgs",
    "GetWeatherTool",
    "FocusWindowTool",
    "LaunchAppArgs",
    "LaunchAppTool",
    "ListWindowsArgs",
    "ListWindowsTool",
    "SearchTextArgs",
    "SearchTextTool",
    "SendNotificationArgs",
    "SendNotificationTool",
    "SwitchWorkspaceArgs",
    "SwitchWorkspaceTool",
    "WebSearchArgs",
    "WebSearchTool",
    "register_desktop_tools",
    "resolve_home_path",
    "run_exec",
    "truncate_output",
]
