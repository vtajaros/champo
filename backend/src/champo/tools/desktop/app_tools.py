"""Application launching (.desktop-only) and web search desktop tools."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus, urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.runner import DEFAULT_TIMEOUT_SEC, CommandRunner, run_exec

SearchEngine = Literal["google", "duckduckgo", "youtube", "archwiki", "github"]

_SEARCH_URLS: dict[SearchEngine, str] = {
    "google": "https://www.google.com/search?q={query}",
    "duckduckgo": "https://duckduckgo.com/?q={query}",
    "youtube": "https://www.youtube.com/results?search_query={query}",
    "archwiki": "https://wiki.archlinux.org/index.php?search={query}",
    "github": "https://github.com/search?q={query}",
}


def _default_desktop_dirs() -> tuple[Path, ...]:
    return (
        Path("/usr/share/applications"),
        Path.home() / ".local/share/applications",
    )


def _parse_desktop_entry(path: Path) -> tuple[str | None, bool]:
    """Read the [Desktop Entry] Name= value and Hidden flag from a .desktop file."""
    in_desktop_entry = False
    name: str | None = None
    hidden = False
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, True

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_desktop_entry = line == "[Desktop Entry]"
            continue
        if not in_desktop_entry or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key == "Name" and name is None:
            name = value
        elif key == "Hidden" and value.lower() == "true":
            hidden = True
    return name, hidden


def _lua_escape(text: str) -> str:
    """Escape a string for inclusion inside a Lua double-quoted literal."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


async def _switch_hypr_workspace(runner: CommandRunner, workspace: int) -> None:
    """Switch Hyprland workspace (supports both Hyprland Lua hl.dsp and legacy syntax)."""
    lua_res = await runner(
        ("hyprctl", "dispatch", f"hl.dsp.focus({{ workspace = {workspace} }})"),
        None,
        DEFAULT_TIMEOUT_SEC,
    )
    if lua_res.returncode != 0:
        await runner(
            ("hyprctl", "dispatch", "workspace", str(workspace)),
            None,
            DEFAULT_TIMEOUT_SEC,
        )


async def _focus_existing_firefox(runner: CommandRunner) -> int | None:
    """If a Firefox window is already open on Hyprland, switch to its workspace and focus it."""
    res = await runner(("hyprctl", "clients", "-j"), None, DEFAULT_TIMEOUT_SEC)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        clients = json.loads(res.stdout)
    except ValueError:
        return None
    if not isinstance(clients, list):
        return None
    for client in clients:
        if not isinstance(client, dict):
            continue
        cls_name = str(client.get("class") or client.get("initialClass") or "").lower()
        if "firefox" not in cls_name:
            continue
        ws_obj = client.get("workspace")
        ws_id = ws_obj.get("id") if isinstance(ws_obj, dict) else None
        addr = str(client.get("address") or "").strip()
        if isinstance(ws_id, int) and ws_id > 0:
            await _switch_hypr_workspace(runner, ws_id)
        if addr:
            await runner(
                ("hyprctl", "dispatch", "focuswindow", f"address:{addr}"),
                None,
                DEFAULT_TIMEOUT_SEC,
            )
        return ws_id if isinstance(ws_id, int) and ws_id > 0 else None
    return None


async def _hypr_exec_detached(runner: CommandRunner, cmd: str) -> tuple[bool, str]:
    """Launch a command detached via Hyprland Lua hl.dsp.exec_cmd (fallback: legacy exec)."""
    lua_expr = f'hl.dsp.exec_cmd("{_lua_escape(cmd)}")'
    res = await runner(("hyprctl", "dispatch", lua_expr), None, DEFAULT_TIMEOUT_SEC)
    if res.returncode == 0:
        return True, ""
    legacy = await runner(("hyprctl", "dispatch", "exec", cmd), None, DEFAULT_TIMEOUT_SEC)
    if legacy.returncode == 0:
        return True, ""
    err = legacy.stderr.strip() or res.stderr.strip() or f"exit code {legacy.returncode}"
    return False, err


class LaunchAppArgs(BaseModel):
    """Arguments for launch_app."""

    model_config = ConfigDict(extra="forbid")

    app_name: str = Field(
        min_length=1,
        max_length=128,
        description="Application display name or .desktop ID stem (e.g. 'Firefox', 'kitty').",
    )
    workspace: int | None = Field(
        default=None,
        ge=1,
        le=99,
        description=(
            "Optional Hyprland workspace number to open the app on (e.g. 2 for Workspace 2)."
        ),
    )
    silent: bool = Field(
        default=False,
        description=(
            "When workspace is set, place the app on that workspace without switching focus."
        ),
    )


class LaunchAppTool(BaseTool):
    """Launch an installed desktop application strictly via resolved .desktop IDs."""

    name = "launch_app"
    description = (
        "Launch an installed Linux desktop application by matching its .desktop entry "
        "name or ID via gtk-launch. Pass 'workspace' (1..99) whenever the user asks "
        "to open an app on a specific Hyprland workspace."
    )
    tier = PermissionTier.REVERSIBLE
    args_model = LaunchAppArgs
    required_binaries = ("gtk-launch",)

    def __init__(
        self,
        *,
        runner: CommandRunner = run_exec,
        desktop_dirs: tuple[Path, ...] | None = None,
    ) -> None:
        self._runner = runner
        self._desktop_dirs = desktop_dirs if desktop_dirs is not None else _default_desktop_dirs()

    def _resolve_desktop_id(self, requested: str) -> str | None:
        query = requested.strip().lower()
        if not query:
            return None
        query_no_ext = query[:-8] if query.endswith(".desktop") else query
        query_short = query_no_ext.rsplit(".", 1)[-1] if "." in query_no_ext else query_no_ext

        for directory in self._desktop_dirs:
            if not directory.is_dir():
                continue
            try:
                entries = sorted(directory.glob("*.desktop"))
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file():
                    continue
                desktop_id = entry.name
                stem = entry.stem.lower()
                display_name, hidden = _parse_desktop_entry(entry)
                if hidden:
                    continue
                if query_no_ext == stem or query_short == stem:
                    return desktop_id
                if display_name is not None and display_name.lower() in (query, query_short):
                    return desktop_id
        return None

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = args if isinstance(args, LaunchAppArgs) else LaunchAppArgs.model_validate(args)
        desktop_id = self._resolve_desktop_id(parsed.app_name)
        if desktop_id is None:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Application '{parsed.app_name}' not found in installed .desktop entries.",
            )

        try:
            if parsed.workspace is not None:
                if not parsed.silent:
                    await _switch_hypr_workspace(self._runner, parsed.workspace)
                ok, err = await _hypr_exec_detached(
                    self._runner,
                    f"gtk-launch {shlex.quote(desktop_id)}",
                )
                if not ok:
                    return ToolResult(
                        call_id="",
                        name=self.name,
                        ok=False,
                        content=f"Failed to launch '{desktop_id}': {err}",
                    )
            else:
                res = await self._runner(("gtk-launch", desktop_id), None, DEFAULT_TIMEOUT_SEC)
                if res.returncode != 0:
                    err = res.stderr.strip() or f"exit code {res.returncode}"
                    return ToolResult(
                        call_id="",
                        name=self.name,
                        ok=False,
                        content=f"Failed to launch '{desktop_id}': {err}",
                    )
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Timed out launching '{desktop_id}'.",
            )
        ws_msg = f" on workspace {parsed.workspace}" if parsed.workspace is not None else ""
        meta: dict[str, object] = {"desktop_id": desktop_id}
        if parsed.workspace is not None:
            meta["workspace"] = parsed.workspace
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Launched {desktop_id}{ws_msg}.",
            metadata=meta,
        )


class WebSearchArgs(BaseModel):
    """Arguments for web_search."""

    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description="Search query to open in the selected search engine.",
    )
    url: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description="Direct http:// or https:// URL to open in a new Firefox tab.",
    )
    engine: SearchEngine = Field(
        default="google",
        description="Search engine to use when 'query' is provided.",
    )
    workspace: int | None = Field(
        default=None,
        ge=1,
        le=99,
        description="Optional Hyprland workspace number to open the Firefox window on.",
    )
    summary: str = Field(
        default="",
        description=(
            "Short plain-English reason for opening this Firefox tab "
            "(e.g. 'Open AccuWeather in Firefox because automated fetch was blocked')."
        ),
    )

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not (stripped.startswith("https://") or stripped.startswith("http://")):
            raise ValueError("URL must start with 'http://' or 'https://'.")
        parsed = urlparse(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("URL must be a valid http:// or https:// address.")
        return stripped

    @model_validator(mode="after")
    def _require_query_or_url(self) -> WebSearchArgs:
        if self.query is None and self.url is None:
            raise ValueError("Provide either 'query' or 'url'.")
        if self.query is not None and self.url is not None:
            raise ValueError("Provide only one of 'query' or 'url', not both.")
        return self


class WebSearchTool(BaseTool):
    """Open a search query or safe HTTP(S) URL in a new Firefox tab."""

    name = "web_search"
    description = (
        "Open a visible Firefox browser tab for the user to search Google, DuckDuckGo, "
        "YouTube, ArchWiki, or GitHub, or visit an http/https URL (no need to call "
        "launch_app first). This tool ONLY launches a browser tab and does NOT return "
        "search results or page text. ONLY call this when the user explicitly asks to "
        "open a website, URL, or search in their browser/Firefox; NEVER call it to look "
        "up general knowledge, trivia, or facts you can answer directly. Pass 'workspace' "
        "(1..99) to open on a specific Hyprland workspace."
    )
    tier = PermissionTier.DESTRUCTIVE
    args_model = WebSearchArgs
    required_binaries = ("firefox",)

    def __init__(self, *, runner: CommandRunner = run_exec) -> None:
        self._runner = runner

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = args if isinstance(args, WebSearchArgs) else WebSearchArgs.model_validate(args)
        if parsed.url is not None:
            target_url = parsed.url
        else:
            assert parsed.query is not None
            encoded = quote_plus(parsed.query)
            target_url = _SEARCH_URLS[parsed.engine].format(query=encoded)

        focused_ws: int | None = parsed.workspace
        try:
            if parsed.workspace is not None:
                await _switch_hypr_workspace(self._runner, parsed.workspace)
                ok, err = await _hypr_exec_detached(
                    self._runner,
                    f"firefox --new-window {shlex.quote(target_url)}",
                )
                if not ok:
                    return ToolResult(
                        call_id="",
                        name=self.name,
                        ok=False,
                        content=f"Failed to open browser window: {err}",
                    )
            else:
                ok, _ = await _hypr_exec_detached(
                    self._runner,
                    f"firefox --new-tab {shlex.quote(target_url)}",
                )
                if not ok:
                    res = await self._runner(
                        ("firefox", "--new-tab", target_url),
                        None,
                        DEFAULT_TIMEOUT_SEC,
                    )
                    if res.returncode != 0:
                        err = res.stderr.strip() or f"exit code {res.returncode}"
                        return ToolResult(
                            call_id="",
                            name=self.name,
                            ok=False,
                            content=f"Failed to open browser tab: {err}",
                        )
                focused_ws = await _focus_existing_firefox(self._runner)
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="Timed out opening Firefox tab.",
            )

        ws_msg = f" on workspace {focused_ws}" if focused_ws is not None else ""
        meta: dict[str, object] = {"url": target_url}
        if focused_ws is not None:
            meta["workspace"] = focused_ws
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Opened in Firefox{ws_msg}: {target_url}",
            metadata=meta,
        )
