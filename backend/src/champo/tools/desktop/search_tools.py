"""System-wide read-only file and text search desktop tools (fd and ripgrep)."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.runner import (
    DEFAULT_TIMEOUT_SEC,
    CommandRunner,
    run_exec,
    truncate_output,
)

_VIRTUAL_FS_ROOTS: tuple[Path, ...] = (Path("/proc"), Path("/sys"), Path("/dev"))


def resolve_search_path(raw_path: str, *, home: Path | None = None) -> Path:
    """Resolve any readable directory on the system, blocking virtual kernel filesystems."""
    stripped = raw_path.strip()
    if not stripped:
        raise ValueError("Search directory must not be empty.")
    base_home = (home if home is not None else Path.home()).resolve()
    if stripped == "~":
        candidate = base_home
    elif stripped.startswith("~/"):
        candidate = base_home / stripped[2:]
    else:
        p = Path(stripped)
        candidate = p if p.is_absolute() else (base_home / p)
    resolved = candidate.resolve()
    for vroot in _VIRTUAL_FS_ROOTS:
        if resolved == vroot or resolved.is_relative_to(vroot):
            raise ValueError(f"Searching virtual kernel filesystem '{vroot}' is disabled.")
    return resolved


class FindFilesArgs(BaseModel):
    """Arguments for find_files."""

    model_config = ConfigDict(extra="forbid")

    pattern: str = Field(
        min_length=1,
        max_length=256,
        description="Filename search pattern passed to fd.",
    )
    directory: str = Field(
        default="~",
        min_length=1,
        max_length=512,
        description=(
            "Directory to search (defaults to '~'; supports mounted paths like "
            "/mnt, /run/media, /etc, or /)."
        ),
    )
    extension: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9]+$",
        description="Optional file extension filter without leading dot (e.g. 'py', 'md').",
    )
    max_results: int = Field(
        default=25,
        ge=1,
        le=50,
        description="Maximum number of matching file paths to return (1-50).",
    )


class FindFilesTool(BaseTool):
    """Find files anywhere on the system using fd with flag-injection & virtual-FS protection."""

    name = "find_files"
    description = (
        "Search for files and folders by name pattern anywhere on the PC (home, mounted drives, "
        "/mnt, /run/media, or /) using fd. Read-only; never modifies or deletes files."
    )
    tier = PermissionTier.READ_ONLY
    args_model = FindFilesArgs
    required_binaries = ("fd",)

    def __init__(
        self,
        *,
        runner: CommandRunner = run_exec,
        home: Path | None = None,
    ) -> None:
        self._runner = runner
        self._home = home

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = args if isinstance(args, FindFilesArgs) else FindFilesArgs.model_validate(args)
        try:
            resolved_dir = resolve_search_path(parsed.directory, home=self._home)
        except ValueError as exc:
            return ToolResult(call_id="", name=self.name, ok=False, content=str(exc))

        argv: list[str] = ["fd", "--max-results", str(parsed.max_results)]
        if resolved_dir == Path("/"):
            argv.extend(["--exclude", "/proc", "--exclude", "/sys", "--exclude", "/dev"])
        if parsed.extension is not None:
            argv.extend(["-e", parsed.extension])
        argv.extend(["--", parsed.pattern, str(resolved_dir)])

        try:
            res = await self._runner(tuple(argv), None, DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(call_id="", name=self.name, ok=False, content="fd timed out.")

        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"File search failed: {err}",
            )

        out = res.stdout.strip()
        if not out:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=True,
                content="No matching files found.",
            )
        return ToolResult(call_id="", name=self.name, ok=True, content=truncate_output(out))


class SearchTextArgs(BaseModel):
    """Arguments for search_text."""

    model_config = ConfigDict(extra="forbid")

    pattern: str = Field(
        min_length=1,
        max_length=256,
        description="Text or regex search pattern passed to ripgrep (rg).",
    )
    directory: str = Field(
        default="~",
        min_length=1,
        max_length=512,
        description=(
            "Directory to search (defaults to '~'; supports mounted paths like "
            "/mnt, /run/media, /etc, or /)."
        ),
    )
    glob: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional ripgrep file glob filter (e.g. '*.py', '*.md').",
    )
    max_results: int = Field(
        default=25,
        ge=1,
        le=50,
        description="Maximum number of matching lines to return (1-50).",
    )


class SearchTextTool(BaseTool):
    """Search text anywhere on the system using ripgrep (rg) with flag-injection protection."""

    name = "search_text"
    description = (
        "Search file contents anywhere on the PC (home, mounted drives, /etc, /mnt, etc.) "
        "using ripgrep (rg). Read-only; never modifies or deletes files."
    )
    tier = PermissionTier.READ_ONLY
    args_model = SearchTextArgs
    required_binaries = ("rg",)

    def __init__(
        self,
        *,
        runner: CommandRunner = run_exec,
        home: Path | None = None,
    ) -> None:
        self._runner = runner
        self._home = home

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = args if isinstance(args, SearchTextArgs) else SearchTextArgs.model_validate(args)
        try:
            resolved_dir = resolve_search_path(parsed.directory, home=self._home)
        except ValueError as exc:
            return ToolResult(call_id="", name=self.name, ok=False, content=str(exc))

        argv: list[str] = [
            "rg",
            "--no-heading",
            "--line-number",
            "--max-count",
            "5",
        ]
        if resolved_dir == Path("/"):
            argv.extend(["--glob=!/proc/**", "--glob=!/sys/**", "--glob=!/dev/**"])
        if parsed.glob is not None:
            argv.append(f"--glob={parsed.glob}")
        argv.extend(["--", parsed.pattern, str(resolved_dir)])

        try:
            res = await self._runner(tuple(argv), None, DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(call_id="", name=self.name, ok=False, content="rg timed out.")

        if res.returncode == 1:
            return ToolResult(call_id="", name=self.name, ok=True, content="No matches found.")
        if res.returncode != 0:
            err = res.stderr.strip() or f"exit code {res.returncode}"
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Text search failed: {err}",
            )

        lines = res.stdout.splitlines()[: parsed.max_results]
        if not lines:
            return ToolResult(call_id="", name=self.name, ok=True, content="No matches found.")
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=truncate_output("\n".join(lines)),
            metadata={"matches": len(lines)},
        )
