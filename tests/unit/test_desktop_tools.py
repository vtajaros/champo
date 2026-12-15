"""Offline unit tests for Phase 3 desktop automation tools."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from google.genai import types
from pydantic import ValidationError

from champo.__main__ import build_runtime
from champo.config import ChampoConfig
from champo.core.models import PermissionTier, ToolCall
from champo.providers.gemini_provider import sanitize_schema_for_gemini
from champo.tools.desktop import register_desktop_tools
from champo.tools.desktop.app_tools import LaunchAppTool, WebSearchTool
from champo.tools.desktop.hyprland_tools import (
    CloseWindowTool,
    FocusWindowTool,
    ListWindowsTool,
    SwitchWorkspaceTool,
)
from champo.tools.desktop.media_tools import ConvertMediaTool
from champo.tools.desktop.runner import CommandResult, resolve_home_path, run_exec
from champo.tools.desktop.search_tools import FindFilesTool, SearchTextTool
from champo.tools.desktop.system_control_tools import (
    ClipboardReadTool,
    ClipboardWriteTool,
    ControlBrightnessTool,
    ControlMediaTool,
    ControlVolumeTool,
    SendNotificationTool,
)
from champo.tools.registry import ToolRegistry


class RecordingRunner:
    """Fake CommandRunner that records invocations and returns canned results."""

    def __init__(
        self,
        result: CommandResult | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[tuple[str, ...], bytes | None, float]] = []
        self._result = result or CommandResult(returncode=0, stdout="ok", stderr="")
        self._error = error

    async def __call__(
        self,
        argv: tuple[str, ...],
        stdin_bytes: bytes | None,
        timeout_sec: float,
    ) -> CommandResult:
        self.calls.append((argv, stdin_bytes, timeout_sec))
        if self._error is not None:
            raise self._error
        return self._result


# ---------------------------------------------------------------------------
# runner.py: resolve_home_path & run_exec
# ---------------------------------------------------------------------------


def test_resolve_home_path_allows_paths_inside_home(tmp_path: Path) -> None:
    sub = tmp_path / "Documents"
    sub.mkdir()
    target = sub / "notes.txt"
    target.write_text("hello", encoding="utf-8")

    assert resolve_home_path("~", home=tmp_path) == tmp_path.resolve()
    assert resolve_home_path("~/Documents/notes.txt", home=tmp_path) == target.resolve()
    assert resolve_home_path("Documents/notes.txt", home=tmp_path) == target.resolve()
    assert resolve_home_path(str(target), home=tmp_path) == target.resolve()


@pytest.mark.parametrize(
    "bad_path",
    [
        "/etc/passwd",
        "../../etc/passwd",
        "~/../../etc/passwd",
        "",
        "   ",
    ],
)
def test_resolve_home_path_rejects_escape_and_empty(tmp_path: Path, bad_path: str) -> None:
    with pytest.raises(ValueError):
        resolve_home_path(bad_path, home=tmp_path)


def test_resolve_home_path_rejects_symlink_escape(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = home_dir / "escape_link"
    link.symlink_to(outside)

    with pytest.raises(ValueError):
        resolve_home_path("~/escape_link", home=home_dir)


async def test_run_exec_captures_stdout_and_stdin() -> None:
    result = await run_exec(
        (sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"),
        stdin_bytes=b"champo",
        timeout_sec=5.0,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "CHAMPO"


async def test_run_exec_kills_process_on_timeout() -> None:
    with pytest.raises(TimeoutError):
        await run_exec(
            (sys.executable, "-c", "import time; time.sleep(5)"),
            timeout_sec=0.05,
        )


# ---------------------------------------------------------------------------
# hyprland_tools.py
# ---------------------------------------------------------------------------


async def test_list_windows_formats_hyprctl_json() -> None:
    clients = [
        {
            "address": "0x55a1bc",
            "workspace": {"id": 2, "name": "2"},
            "class": "firefox",
            "title": "Arch Wiki — Mozilla Firefox",
        },
        {
            "address": "0x55a1ff",
            "workspace": {"id": 1, "name": "1"},
            "class": "kitty",
            "title": "nvim",
        },
    ]
    runner = RecordingRunner(CommandResult(returncode=0, stdout=json.dumps(clients), stderr=""))
    tool = ListWindowsTool(runner=runner)

    assert tool.tier is PermissionTier.READ_ONLY
    assert tool.required_binaries == ("hyprctl",)

    args = tool.args_model.model_validate({})
    res = await tool.execute(args)

    assert res.ok is True
    assert runner.calls[0][0] == ("hyprctl", "-j", "clients")
    assert "[ws 2] firefox — Arch Wiki — Mozilla Firefox (0x55a1bc)" in res.content
    assert "[ws 1] kitty — nvim (0x55a1ff)" in res.content


async def test_switch_workspace_validates_bounds_and_executes() -> None:
    runner = RecordingRunner()
    tool = SwitchWorkspaceTool(runner=runner)

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("hyprctl",)

    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"workspace": 0})
    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"workspace": 11})

    args = tool.args_model.model_validate({"workspace": 4})
    res = await tool.execute(args)
    assert res.ok is True
    assert runner.calls[0][0] == ("hyprctl", "dispatch", "hl.dsp.focus({ workspace = 4 })")


async def test_focus_window_by_address_and_class_and_rejects_injection() -> None:
    runner = RecordingRunner()
    tool = FocusWindowTool(runner=runner)

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("hyprctl",)

    res_addr = await tool.execute(tool.args_model.model_validate({"address": "0xdeadBEEF"}))
    assert res_addr.ok is True
    assert runner.calls[0][0] == ("hyprctl", "dispatch", "focuswindow", "address:0xdeadBEEF")

    res_cls = await tool.execute(
        tool.args_model.model_validate({"window_class": "org.mozilla.firefox"})
    )
    assert res_cls.ok is True
    assert runner.calls[1][0] == (
        "hyprctl",
        "dispatch",
        "focuswindow",
        "class:org.mozilla.firefox",
    )

    with pytest.raises(ValidationError):
        tool.args_model.model_validate({})
    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"address": "0x123; rm -rf /"})
    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"window_class": "kitty; whoami"})


async def test_close_window_is_tier2_destructive_and_strict_hex() -> None:
    runner = RecordingRunner()
    tool = CloseWindowTool(runner=runner)

    assert tool.tier is PermissionTier.DESTRUCTIVE
    assert tool.required_binaries == ("hyprctl",)

    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"address": "not-hex"})

    res = await tool.execute(tool.args_model.model_validate({"address": "0x1a2b3c"}))
    assert res.ok is True
    assert runner.calls[0][0] == ("hyprctl", "dispatch", "closewindow", "address:0x1a2b3c")


# ---------------------------------------------------------------------------
# app_tools.py
# ---------------------------------------------------------------------------


async def test_launch_app_resolves_desktop_entries_and_rejects_arbitrary_commands(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "applications"
    app_dir.mkdir()
    (app_dir / "org.mozilla.firefox.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Firefox Web Browser\nExec=firefox %u\n",
        encoding="utf-8",
    )
    (app_dir / "kitty.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=kitty\nExec=kitty\n",
        encoding="utf-8",
    )

    runner = RecordingRunner()
    tool = LaunchAppTool(runner=runner, desktop_dirs=(app_dir,))

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("gtk-launch",)

    # Match by Name= field (case-insensitive)
    res1 = await tool.execute(tool.args_model.model_validate({"app_name": "firefox web browser"}))
    assert res1.ok is True
    assert runner.calls[0][0] == ("gtk-launch", "org.mozilla.firefox.desktop")

    # Match by desktop ID stem (case-insensitive)
    res2 = await tool.execute(tool.args_model.model_validate({"app_name": "KITTY"}))
    assert res2.ok is True
    assert runner.calls[1][0] == ("gtk-launch", "kitty.desktop")

    # Reject unknown / arbitrary shell commands without invoking runner
    res3 = await tool.execute(tool.args_model.model_validate({"app_name": "bash -c 'rm -rf /'"}))
    assert res3.ok is False
    assert len(runner.calls) == 2

    # Launch on a specific Hyprland workspace switches workspace + dispatches Lua exec
    res4 = await tool.execute(
        tool.args_model.model_validate({"app_name": "firefox web browser", "workspace": 2})
    )
    assert res4.ok is True
    assert res4.metadata["workspace"] == 2
    assert runner.calls[2][0] == ("hyprctl", "dispatch", "hl.dsp.focus({ workspace = 2 })")
    assert runner.calls[3][0] == (
        "hyprctl",
        "dispatch",
        'hl.dsp.exec_cmd("gtk-launch org.mozilla.firefox.desktop")',
    )

    # Silent workspace launch skips workspace switch and dispatches Lua exec
    res5 = await tool.execute(
        tool.args_model.model_validate({"app_name": "kitty", "workspace": 4, "silent": True})
    )
    assert res5.ok is True
    assert runner.calls[4][0] == (
        "hyprctl",
        "dispatch",
        'hl.dsp.exec_cmd("gtk-launch kitty.desktop")',
    )


async def test_web_search_encodes_query_and_rejects_unsafe_schemes() -> None:
    runner = RecordingRunner()
    tool = WebSearchTool(runner=runner)

    assert tool.tier is PermissionTier.DESTRUCTIVE
    assert tool.required_binaries == ("firefox",)

    res_q = await tool.execute(
        tool.args_model.model_validate({"query": "hyprland ipc & sockets", "engine": "archwiki"})
    )
    assert res_q.ok is True
    expected_q = (
        "hl.dsp.exec_cmd("
        "\"firefox --new-tab 'https://wiki.archlinux.org/index.php?search=hyprland+ipc+%26+sockets'\""
        ")"
    )
    assert runner.calls[0][0] == ("hyprctl", "dispatch", expected_q)

    res_url = await tool.execute(
        tool.args_model.model_validate(
            {"url": "https://github.com/hyprwm/Hyprland", "workspace": 2}
        )
    )
    assert res_url.ok is True
    assert runner.calls[1][0] == ("hyprctl", "clients", "-j")
    assert runner.calls[2][0] == ("hyprctl", "dispatch", "hl.dsp.focus({ workspace = 2 })")
    assert runner.calls[3][0] == (
        "hyprctl",
        "dispatch",
        'hl.dsp.exec_cmd("firefox --new-window https://github.com/hyprwm/Hyprland")',
    )

    for bad_url in ("javascript:alert(1)", "file:///etc/passwd", "ftp://example.com"):
        with pytest.raises(ValidationError):
            tool.args_model.model_validate({"url": bad_url})

    with pytest.raises(ValidationError):
        tool.args_model.model_validate({})


# ---------------------------------------------------------------------------
# system_control_tools.py
# ---------------------------------------------------------------------------


async def test_control_volume_actions() -> None:
    runner = RecordingRunner(CommandResult(returncode=0, stdout="Volume: 0.50\n", stderr=""))
    tool = ControlVolumeTool(runner=runner)

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("wpctl",)

    res_get = await tool.execute(tool.args_model.model_validate({"action": "get"}))
    assert res_get.ok is True
    assert runner.calls[0][0] == ("wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@")

    res_set = await tool.execute(tool.args_model.model_validate({"action": "set", "percent": 65}))
    assert res_set.ok is True
    assert runner.calls[1][0] == ("wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "65%")

    res_mute = await tool.execute(tool.args_model.model_validate({"action": "toggle_mute"}))
    assert res_mute.ok is True
    assert runner.calls[2][0] == ("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle")

    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"action": "set"})
    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"action": "set", "percent": 150})


async def test_control_media_actions() -> None:
    runner = RecordingRunner(CommandResult(returncode=0, stdout="Playing\n", stderr=""))
    tool = ControlMediaTool(runner=runner)

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("playerctl",)

    res = await tool.execute(tool.args_model.model_validate({"action": "play_pause"}))
    assert res.ok is True
    assert runner.calls[0][0] == ("playerctl", "play-pause")

    res_status = await tool.execute(tool.args_model.model_validate({"action": "status"}))
    assert res_status.ok is True
    assert runner.calls[1][0] == ("playerctl", "status")


async def test_control_brightness_enforces_minimum_5_percent() -> None:
    runner = RecordingRunner()
    tool = ControlBrightnessTool(runner=runner)

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("brightnessctl",)

    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"percent": 0})
    with pytest.raises(ValidationError):
        tool.args_model.model_validate({"percent": 4})

    res = await tool.execute(tool.args_model.model_validate({"percent": 40}))
    assert res.ok is True
    assert runner.calls[0][0] == ("brightnessctl", "set", "40%")


async def test_send_notification_uses_double_dash_separator() -> None:
    runner = RecordingRunner()
    tool = SendNotificationTool(runner=runner)

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("notify-send",)

    res = await tool.execute(
        tool.args_model.model_validate(
            {"title": "-u critical", "body": "Reminder", "urgency": "low"}
        )
    )
    assert res.ok is True
    assert runner.calls[0][0] == ("notify-send", "-u", "low", "--", "-u critical", "Reminder")


async def test_clipboard_read_truncates_at_4000_chars() -> None:
    huge = "A" * 5000
    runner = RecordingRunner(CommandResult(returncode=0, stdout=huge, stderr=""))
    tool = ClipboardReadTool(runner=runner)

    assert tool.tier is PermissionTier.READ_ONLY
    assert tool.required_binaries == ("wl-paste",)

    res = await tool.execute(tool.args_model.model_validate({}))
    assert res.ok is True
    assert runner.calls[0][0] == ("wl-paste", "--no-newline")
    assert len(res.content) <= 4000


async def test_clipboard_write_passes_stdin_bytes() -> None:
    runner = RecordingRunner()
    tool = ClipboardWriteTool(runner=runner)

    assert tool.tier is PermissionTier.REVERSIBLE
    assert tool.required_binaries == ("wl-copy",)

    res = await tool.execute(tool.args_model.model_validate({"text": "hello clipboard"}))
    assert res.ok is True
    assert runner.calls[0][0] == ("wl-copy",)
    assert runner.calls[0][1] == b"hello clipboard"


# ---------------------------------------------------------------------------
# search_tools.py
# ---------------------------------------------------------------------------


async def test_find_files_uses_double_dash_and_allows_system_paths(tmp_path: Path) -> None:
    runner = RecordingRunner(CommandResult(returncode=0, stdout="a.py\nb.py\n", stderr=""))
    tool = FindFilesTool(runner=runner, home=tmp_path)

    assert tool.tier is PermissionTier.READ_ONLY
    assert tool.required_binaries == ("fd",)

    # Pattern starting with '-' must appear after '--' to prevent flag injection
    res = await tool.execute(
        tool.args_model.model_validate(
            {"pattern": "--exec", "directory": "~", "extension": "py", "max_results": 10}
        )
    )
    assert res.ok is True
    argv = runner.calls[0][0]
    expected_dir = str(resolve_home_path("~", home=tmp_path))
    assert argv == ("fd", "--max-results", "10", "-e", "py", "--", "--exec", expected_dir)

    # Mounted/system paths allowed for read-only search
    res_sys = await tool.execute(
        tool.args_model.model_validate({"pattern": "koryan", "directory": "/mnt"})
    )
    assert res_sys.ok is True
    assert runner.calls[1][0] == ("fd", "--max-results", "25", "--", "koryan", "/mnt")

    # Virtual kernel filesystems blocked
    res_proc = await tool.execute(
        tool.args_model.model_validate({"pattern": "cpuinfo", "directory": "/proc"})
    )
    assert res_proc.ok is False
    assert len(runner.calls) == 2


async def test_search_text_uses_double_dash_and_allows_system_paths(tmp_path: Path) -> None:
    runner = RecordingRunner(CommandResult(returncode=0, stdout="a.py:1:match\n", stderr=""))
    tool = SearchTextTool(runner=runner, home=tmp_path)

    assert tool.tier is PermissionTier.READ_ONLY
    assert tool.required_binaries == ("rg",)

    res = await tool.execute(
        tool.args_model.model_validate(
            {"pattern": "--pre", "directory": "~", "glob": "*.py", "max_results": 15}
        )
    )
    assert res.ok is True
    argv = runner.calls[0][0]
    expected_dir = str(resolve_home_path("~", home=tmp_path))
    assert argv == (
        "rg",
        "--no-heading",
        "--line-number",
        "--max-count",
        "5",
        "--glob=*.py",
        "--",
        "--pre",
        expected_dir,
    )

    # Virtual kernel filesystems blocked
    res_sysfs = await tool.execute(
        tool.args_model.model_validate({"pattern": "root", "directory": "/sys"})
    )
    assert res_sysfs.ok is False
    assert len(runner.calls) == 1


# ---------------------------------------------------------------------------
# media_tools.py
# ---------------------------------------------------------------------------


async def test_convert_media_is_tier2_sandboxes_both_paths_and_uses_no_overwrite(
    tmp_path: Path,
) -> None:
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"fake-video")
    runner = RecordingRunner()
    tool = ConvertMediaTool(runner=runner, home=tmp_path)

    assert tool.tier is PermissionTier.DESTRUCTIVE
    assert tool.required_binaries == ("ffmpeg",)

    res = await tool.execute(
        tool.args_model.model_validate(
            {
                "input_path": "~/clip.mp4",
                "output_path": "~/clip.mp3",
                "preset": "extract_audio_mp3",
            }
        )
    )
    assert res.ok is True
    argv, _, timeout_sec = runner.calls[0]
    assert argv[0] == "ffmpeg"
    assert "-n" in argv
    assert "-i" in argv
    assert str(src.resolve()) in argv
    assert str((tmp_path / "clip.mp3").resolve()) == argv[-1]
    assert timeout_sec == 60.0

    # Rejects missing input file
    res_missing = await tool.execute(
        tool.args_model.model_validate(
            {
                "input_path": "~/nope.mp4",
                "output_path": "~/out.mp3",
                "preset": "extract_audio_mp3",
            }
        )
    )
    assert res_missing.ok is False

    # Rejects output_path outside $HOME
    res_escape = await tool.execute(
        tool.args_model.model_validate(
            {
                "input_path": "~/clip.mp4",
                "output_path": "/tmp/evil.mp3",
                "preset": "extract_audio_mp3",
            }
        )
    )
    assert res_escape.ok is False
    assert len(runner.calls) == 1


# ---------------------------------------------------------------------------
# Registration, wiring & Gemini schema compatibility
# ---------------------------------------------------------------------------


def _collect_schema_keywords(node: Any) -> set[str]:
    """Collect JSON Schema keywords while excluding property names inside 'properties'."""
    keys: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            keys.add(k)
            if k == "properties" and isinstance(v, dict):
                for prop_schema in v.values():
                    keys.update(_collect_schema_keywords(prop_schema))
            else:
                keys.update(_collect_schema_keywords(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_collect_schema_keywords(item))
    return keys


def test_register_desktop_tools_registers_all_15_and_passes_gemini_schema() -> None:
    registry = ToolRegistry()
    register_desktop_tools(registry)

    expected_names = {
        "list_windows",
        "switch_workspace",
        "focus_window",
        "close_window",
        "launch_app",
        "web_search",
        "control_volume",
        "control_media",
        "control_brightness",
        "send_notification",
        "clipboard_read",
        "clipboard_write",
        "find_files",
        "search_text",
        "convert_media",
    }
    assert len(expected_names) == 15

    for name in expected_names:
        tool = registry.get(name)
        assert tool is not None, f"Missing tool: {name}"
        definition = tool.to_definition()
        sanitized = sanitize_schema_for_gemini(definition.parameters_schema)
        all_keys = _collect_schema_keywords(sanitized)
        for forbidden in ("$defs", "$ref", "$schema", "title", "default", "additionalProperties"):
            assert forbidden not in all_keys, f"{name} leaked {forbidden}"
        # Must validate against real google-genai Schema model
        parsed = types.Schema.model_validate(sanitized)
        assert parsed.type == types.Type.OBJECT


async def test_build_runtime_registers_desktop_tools_and_tier2_gate_blocks_without_confirm(
    tmp_path: Path,
) -> None:
    cfg = ChampoConfig(socket_path=tmp_path / "champo.sock")
    orchestrator, _, _ = build_runtime(cfg)
    registry = orchestrator._tool_registry  # verify runtime wiring

    assert registry.get("list_windows") is not None
    assert registry.get("close_window") is not None
    assert registry.get("convert_media") is not None

    # Tier 2 tool without confirmation gate must fail closed (denied)
    close_tool = registry.get("close_window")
    assert close_tool is not None
    if not close_tool.check_dependencies():
        res = await registry.execute_call(
            ToolCall(id="c1", name="close_window", arguments={"address": "0x1234"}),
            gate=None,
            on_confirm_request=None,
        )
        assert res.ok is False
        assert "denied" in res.content.lower()
