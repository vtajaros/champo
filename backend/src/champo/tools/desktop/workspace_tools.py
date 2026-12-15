"""Workspace filesystem & shell execution tools with tiered approval and safety guardrails."""

from __future__ import annotations

import asyncio
import contextlib
import html
import os
import re
import signal
import stat
from pathlib import Path
from typing import cast
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.runner import truncate_output

_MAX_READ_BYTES = 128 * 1024
_MAX_WRITE_BYTES = 2 * 1024 * 1024
_DEFAULT_SHELL_TIMEOUT_SEC = 300.0
_MAX_SHELL_TIMEOUT_SEC = 300.0

# Hard-blocked catastrophic command patterns (denied even before confirmation).
_DANGEROUS_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "recursive delete of root/home",
        re.compile(
            r"(?:^|[;&|]\s*)rm\s+[^\n]*-[^\n]*r[^\n]*\s+(/+|~|\$HOME/?)(?=\s|$|[;&|])"
        ),
    ),
    ("filesystem format (mkfs)", re.compile(r"\bmkfs(?:\.[a-z0-9_]+)?\b", re.IGNORECASE)),
    (
        "raw block device write (dd)",
        re.compile(r"\bdd\b[^\n]*\bof=/dev/(?:sd|nvme|vd|hd|loop)", re.IGNORECASE),
    ),
    ("direct block device redirect", re.compile(r">\s*/dev/(?:sd|nvme|vd|hd)")),
    ("fork bomb", re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;")),
    ("wipefs / fdisk / parted", re.compile(r"\b(?:wipefs|fdisk|parted|gdisk)\b")),
)


def _check_dangerous_command(command: str) -> str | None:
    """Return a reason string if command matches a catastrophic safety rule, else None."""
    for label, pattern in _DANGEROUS_COMMAND_PATTERNS:
        if pattern.search(command):
            return label
    return None


def _resolve_path(raw: str, *, base_dir: Path | None = None) -> Path:
    """Expand ~ and resolve relative paths against base_dir or $HOME."""
    expanded = Path(os.path.expanduser(raw.strip()))
    if expanded.is_absolute():
        return expanded.resolve()
    anchor = base_dir if base_dir is not None else Path.home()
    return (anchor / expanded).resolve()


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


class ListDirectoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory: str = Field(
        default="~",
        description="Directory path to list (supports ~ and absolute paths).",
    )
    max_entries: int = Field(
        default=100,
        ge=1,
        le=500,
        description="Maximum number of entries to return.",
    )
    include_hidden: bool = Field(
        default=False,
        description="Whether to include dotfiles/hidden entries.",
    )


class ListDirectoryTool(BaseTool):
    """Tier-0 read-only directory inspection tool."""

    name = "list_directory"
    description = (
        "List files and subdirectories in a local folder with sizes and types. "
        "Use this before running shell commands or ffmpeg operations to see exact filenames."
    )
    tier = PermissionTier.READ_ONLY
    args_model = ListDirectoryArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(ListDirectoryArgs, args)
        target = _resolve_path(typed.directory)
        if not target.exists():
            return ToolResult(
                call_id="", name=self.name, ok=False, content=f"Directory not found: {target}"
            )
        if not target.is_dir():
            return ToolResult(
                call_id="", name=self.name, ok=False, content=f"Not a directory: {target}"
            )

        try:
            entries = sorted(
                target.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except OSError as exc:
            return ToolResult(
                call_id="", name=self.name, ok=False, content=f"Cannot read {target}: {exc}"
            )

        lines: list[str] = [f"Directory: {target}"]
        shown = 0
        total = 0
        for entry in entries:
            if not typed.include_hidden and entry.name.startswith("."):
                continue
            total += 1
            if shown >= typed.max_entries:
                continue
            shown += 1
            try:
                if entry.is_dir():
                    lines.append(f"  [dir]  {entry.name}/")
                else:
                    sz = _format_size(entry.stat().st_size)
                    lines.append(f"  [file] {entry.name}  ({sz})")
            except OSError:
                lines.append(f"  [?]    {entry.name}")

        if total == 0:
            lines.append("  (empty directory)")
        elif total > shown:
            lines.append(f"  ... and {total - shown} more entries")

        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content="\n".join(lines),
            metadata={"output_dir": str(target), "entry_count": total},
        )


class ReadFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(description="Path to the text file to read.")
    max_lines: int = Field(default=200, ge=1, le=1000, description="Max lines to return.")


class ReadFileTool(BaseTool):
    """Tier-0 read-only text file reader."""

    name = "read_file"
    description = (
        "Read a local text file (scripts, configs, logs, markdown) up to a safe size limit."
    )
    tier = PermissionTier.READ_ONLY
    args_model = ReadFileArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(ReadFileArgs, args)
        target = _resolve_path(typed.path)
        if not target.is_file():
            return ToolResult(
                call_id="", name=self.name, ok=False, content=f"File not found: {target}"
            )
        try:
            raw = target.read_bytes()[:_MAX_READ_BYTES]
            text = raw.decode("utf-8", errors="replace")
        except OSError as exc:
            return ToolResult(
                call_id="", name=self.name, ok=False, content=f"Failed to read {target}: {exc}"
            )

        lines = text.splitlines()
        truncated = len(lines) > typed.max_lines
        body = "\n".join(lines[: typed.max_lines])
        if truncated:
            body += f"\n... (truncated, showing {typed.max_lines} of {len(lines)} lines)"
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=body or "(empty file)",
            metadata={"output_dir": str(target.parent), "path": str(target)},
        )


class WriteFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "Destination file path (supports ~ and absolute paths; "
            "parent dirs created automatically)."
        ),
    )
    content: str = Field(description="Full text content to write to the file.")
    summary: str = Field(
        default="",
        description="Plain-English explanation of what this file does, shown on the Approve card.",
    )
    executable: bool = Field(
        default=False,
        description="Set executable bit (chmod +x), useful for .py or .sh scripts.",
    )


class WriteFileTool(BaseTool):
    """Tier-2 file creator/writer requiring user confirmation."""

    name = "write_file"
    description = (
        "Create or overwrite a local file (e.g. saving a Python script .py, shell script .sh, "
        "or text output). Creates parent directories automatically. Requires user confirmation."
    )
    tier = PermissionTier.DESTRUCTIVE
    args_model = WriteFileArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(WriteFileArgs, args)
        target = _resolve_path(typed.path)
        encoded = typed.content.encode("utf-8")
        if len(encoded) > _MAX_WRITE_BYTES:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Content exceeds maximum allowed write size ({_MAX_WRITE_BYTES} bytes).",
            )

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.with_name(f".{target.name}.champo.tmp")
            tmp_path.write_bytes(encoded)
            tmp_path.replace(target)
            if typed.executable:
                mode = target.stat().st_mode
                target.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to write {target}: {exc}",
            )

        line_count = len(typed.content.splitlines())
        exec_note = " (executable)" if typed.executable else ""
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Wrote {target} ({line_count} lines, {_format_size(len(encoded))}){exec_note}",
            metadata={"output_dir": str(target.parent), "path": str(target)},
        )


class RunShellCommandArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(
        min_length=1,
        description="Bash command to execute (e.g. ffmpeg merge, python script, file operations).",
    )
    summary: str = Field(
        default="",
        description=(
            "Short plain-English explanation of what this command does and why, "
            "shown clearly to the user on the Approve/Deny confirmation card."
        ),
    )
    working_dir: str = Field(
        default="~",
        description="Working directory in which to execute the command.",
    )
    timeout_sec: float = Field(
        default=_DEFAULT_SHELL_TIMEOUT_SEC,
        ge=1.0,
        le=_MAX_SHELL_TIMEOUT_SEC,
        description="Command timeout in seconds (up to 300s for ffmpeg/media/build tasks).",
    )

    @field_validator("command")
    @classmethod
    def _reject_dangerous_commands(cls, value: str) -> str:
        blocked = _check_dangerous_command(value)
        if blocked is not None:
            raise ValueError(f"Blocked by safety guardrail ({blocked})")
        return value


class RunShellCommandTool(BaseTool):
    """Tier-2 shell command executor with guardrails, 5-min timeout, and clean cancellation."""

    name = "run_shell_command"
    description = (
        "Execute a bash command in a specified working directory (e.g., combining videos with "
        "ffmpeg, running a Python script, converting files, or batch tasks). Requires user "
        "confirmation before running and supports cancellation."
    )
    tier = PermissionTier.DESTRUCTIVE
    args_model = RunShellCommandArgs
    required_binaries = ("bash",)

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(RunShellCommandArgs, args)
        blocked_reason = _check_dangerous_command(typed.command)
        if blocked_reason is not None:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Blocked by safety guardrail ({blocked_reason}): {typed.command}",
            )

        cwd = _resolve_path(typed.working_dir)
        if not cwd.is_dir():
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Working directory does not exist: {cwd}",
            )

        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-lc",
            typed.command,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

        async def _kill_process_group() -> None:
            if proc.returncode is not None:
                return
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    await proc.wait()

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=typed.timeout_sec,
            )
        except asyncio.CancelledError:
            await _kill_process_group()
            raise
        except TimeoutError:
            await _kill_process_group()
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Command timed out after {int(typed.timeout_sec)}s in {cwd}.",
                metadata={"output_dir": str(cwd)},
            )

        stdout = truncate_output(stdout_b.decode("utf-8", errors="replace").strip(), max_chars=3000)
        stderr = truncate_output(stderr_b.decode("utf-8", errors="replace").strip(), max_chars=2000)
        rc = int(proc.returncode or 0)

        parts: list[str] = [f"Exit code: {rc} (cwd: {cwd})"]
        if stdout:
            parts.append(f"stdout:\n{stdout}")
        if stderr:
            parts.append(f"stderr:\n{stderr}")
        if not stdout and not stderr:
            parts.append("(no output)")

        return ToolResult(
            call_id="",
            name=self.name,
            ok=(rc == 0),
            content="\n\n".join(parts),
            metadata={"output_dir": str(cwd), "exit_code": rc},
        )


_HTML_SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style)[^>]*>.*?</(?:script|style)>",
    re.DOTALL | re.I,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_WS_RE = re.compile(r"\n{3,}")


def _strip_html(raw_html: str) -> str:
    cleaned = _HTML_SCRIPT_STYLE_RE.sub(" ", raw_html)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    return _MULTI_WS_RE.sub("\n\n", "\n".join(lines))


class FetchUrlArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(
        min_length=8,
        max_length=2048,
        description="Public http:// or https:// URL or JSON API endpoint to fetch silently.",
    )

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        stripped = value.strip()
        parsed = urlparse(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("URL must be a valid http:// or https:// address.")
        return stripped


class FetchUrlTool(BaseTool):
    """Tier-0 silent web/API fetcher so Champo can display live web data without opening Firefox."""

    name = "fetch_url"
    description = (
        "Silently fetch data from a public http/https URL or JSON API (e.g. wttr.in, "
        "api.met.no, Open-Meteo, docs, or web pages) and return the text/JSON directly "
        "inside Champo WITHOUT opening Firefox or running a shell script."
    )
    tier = PermissionTier.READ_ONLY
    args_model = FetchUrlArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(FetchUrlArgs, args)
        headers = {"User-Agent": "ChampoAssistant/1.0 (+https://champo.local)"}
        try:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                resp = await client.get(typed.url, headers=headers)
        except httpx.HTTPError as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to fetch {typed.url}: {exc}",
            )

        content_type = resp.headers.get("content-type", "").lower()
        body = resp.text
        if "html" in content_type:
            body = _strip_html(body)
        body = truncate_output(body.strip(), max_chars=4000)

        if resp.status_code >= 400:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"HTTP {resp.status_code} from {typed.url}:\n{body}",
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=body or f"(empty HTTP {resp.status_code} response)",
        )
