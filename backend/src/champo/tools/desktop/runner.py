"""Safe subprocess execution and $HOME path sandboxing for desktop automation tools."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TIMEOUT_SEC = 10.0
DEFAULT_MAX_OUTPUT_CHARS = 4000
_TRUNCATION_SUFFIX = "\n...[truncated]"


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Normalized stdout/stderr/exit-code result from an argv subprocess call."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[tuple[str, ...], bytes | None, float], Awaitable[CommandResult]]


def truncate_output(text: str, max_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> str:
    """Truncate text to at most ``max_chars`` characters with a clean suffix."""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATION_SUFFIX):
        return text[:max_chars]
    return f"{text[: max_chars - len(_TRUNCATION_SUFFIX)]}{_TRUNCATION_SUFFIX}"


async def run_exec(
    argv: tuple[str, ...],
    stdin_bytes: bytes | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> CommandResult:
    """Run a command via ``asyncio.create_subprocess_exec`` with strict timeout enforcement.

    Never invokes a shell. On timeout, kills and reaps the child process before raising
    ``TimeoutError``.
    """
    if not argv:
        raise ValueError("argv must contain at least one executable argument.")

    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_raw, stderr_raw = await asyncio.wait_for(
            proc.communicate(input=stdin_bytes),
            timeout=timeout_sec,
        )
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        raise

    return CommandResult(
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=stdout_raw.decode("utf-8", errors="replace"),
        stderr=stderr_raw.decode("utf-8", errors="replace"),
    )


def resolve_home_path(raw_path: str, *, home: Path | None = None) -> Path:
    """Resolve a user-supplied path and ensure it stays strictly inside ``$HOME``.

    Expands leading ``~`` relative to ``home`` (or ``Path.home()``), resolves all symlinks,
    and raises ``ValueError`` if the resolved target escapes ``home``.
    """
    cleaned = raw_path.strip()
    if not cleaned:
        raise ValueError("Path must not be empty.")

    home_dir = (home if home is not None else Path.home()).resolve()

    if cleaned == "~":
        candidate = home_dir
    elif cleaned.startswith("~/"):
        candidate = home_dir / cleaned[2:]
    elif cleaned.startswith("~"):
        # Reject ~otheruser expansion attempts to keep sandboxing strict and predictable.
        raise ValueError(f"Path '{raw_path}' escapes home directory '{home_dir}'.")
    else:
        raw = Path(cleaned)
        candidate = raw if raw.is_absolute() else (home_dir / raw)

    resolved = candidate.resolve()
    if not resolved.is_relative_to(home_dir):
        raise ValueError(f"Path '{raw_path}' escapes home directory '{home_dir}'.")
    return resolved
