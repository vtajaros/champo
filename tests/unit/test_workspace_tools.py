"""Unit tests for workspace tools (list_directory, read_file, write_file, run_shell_command)."""

from __future__ import annotations

import asyncio
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from champo.core.models import PermissionTier
from champo.tools.desktop.workspace_tools import (
    ListDirectoryArgs,
    ListDirectoryTool,
    ReadFileArgs,
    ReadFileTool,
    RunShellCommandArgs,
    RunShellCommandTool,
    WriteFileArgs,
    WriteFileTool,
)


@pytest.mark.asyncio
async def test_list_directory_and_read_file_are_tier0(tmp_path: Path) -> None:
    (tmp_path / "clip1.mp4").write_bytes(b"0" * 2048)
    (tmp_path / "notes.txt").write_text("hello champo\nline 2\n", encoding="utf-8")
    (tmp_path / "subdir").mkdir()

    list_tool = ListDirectoryTool()
    assert list_tool.tier is PermissionTier.READ_ONLY
    res = await list_tool.execute(ListDirectoryArgs(directory=str(tmp_path)))
    assert res.ok
    assert "clip1.mp4" in res.content
    assert "[dir]  subdir/" in res.content
    assert res.metadata["output_dir"] == str(tmp_path)

    read_tool = ReadFileTool()
    assert read_tool.tier is PermissionTier.READ_ONLY
    rres = await read_tool.execute(ReadFileArgs(path=str(tmp_path / "notes.txt")))
    assert rres.ok
    assert "hello champo" in rres.content


@pytest.mark.asyncio
async def test_write_file_creates_executable_script_and_is_tier2(tmp_path: Path) -> None:
    tool = WriteFileTool()
    assert tool.tier is PermissionTier.DESTRUCTIVE

    dest = tmp_path / "scripts" / "hello.py"
    res = await tool.execute(
        WriteFileArgs(
            path=str(dest),
            content="#!/usr/bin/env python3\nprint('hi')\n",
            executable=True,
        )
    )
    assert res.ok
    assert dest.is_file()
    assert "print('hi')" in dest.read_text(encoding="utf-8")
    assert bool(dest.stat().st_mode & stat.S_IXUSR)
    assert res.metadata["output_dir"] == str(dest.parent.resolve())


@pytest.mark.asyncio
async def test_run_shell_command_executes_in_working_dir(tmp_path: Path) -> None:
    tool = RunShellCommandTool()
    assert tool.tier is PermissionTier.DESTRUCTIVE

    res = await tool.execute(
        RunShellCommandArgs(
            command="echo 'merged ok' > out.txt && cat out.txt",
            working_dir=str(tmp_path),
            timeout_sec=10.0,
        )
    )
    assert res.ok
    assert "merged ok" in res.content
    assert (tmp_path / "out.txt").read_text(encoding="utf-8").strip() == "merged ok"
    assert res.metadata["output_dir"] == str(tmp_path)


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf /",
        "rm -rf ~",
        "mkfs.ext4 /dev/sda1",
        "dd if=/dev/zero of=/dev/nvme0n1",
        ":(){ :|:& };:",
    ],
)
def test_dangerous_shell_commands_blocked_by_validator(cmd: str) -> None:
    with pytest.raises(ValidationError, match="safety guardrail"):
        RunShellCommandArgs(command=cmd, working_dir="/tmp")


@pytest.mark.asyncio
async def test_run_shell_command_cleanly_cancels_subprocess(tmp_path: Path) -> None:
    tool = RunShellCommandTool()
    task = asyncio.create_task(
        tool.execute(
            RunShellCommandArgs(
                command="sleep 30",
                working_dir=str(tmp_path),
                timeout_sec=30.0,
            )
        )
    )
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
