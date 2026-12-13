"""Headless NDJSON v1 CLI client and interactive REPL (`champo-cli`)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import TracebackType
from typing import Any, TextIO

from champo.ipc.protocol import MAX_NDJSON_LINE_BYTES, encode_ndjson


def default_socket_path() -> Path:
    """Resolve the default CHAMPO Unix domain socket path."""
    xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime_dir:
        return Path(xdg_runtime_dir) / "champo.sock"
    return Path(f"/run/user/{os.getuid()}/champo.sock")


async def _default_confirm_prompt(
    event: dict[str, Any],
    *,
    stderr: TextIO,
) -> bool:
    """Prompt on TTY for Tier-2 confirmation, or fail closed if non-interactive."""
    tool_name = event.get("tool_name", "unknown")
    description = event.get("description", "")
    arguments = json.dumps(event.get("arguments", {}), ensure_ascii=False)
    stderr.write(
        f"\n[Tier-2 Confirm] {tool_name}: {description}\n"
        f"  arguments: {arguments}\n"
    )
    stderr.flush()

    if not sys.stdin.isatty():
        stderr.write("  non-interactive stdin: auto-denying.\n")
        stderr.flush()
        return False

    def _ask_sync() -> bool:
        try:
            answer = input("Approve? [y/N]: ").strip().lower()
        except EOFError:
            return False
        return answer in ("y", "yes")

    return await asyncio.to_thread(_ask_sync)


class ChampoSocketClient:
    """Async NDJSON v1 Unix socket client for CHAMPO."""

    def __init__(self, socket_path: Path | None = None) -> None:
        self._socket_path = socket_path if socket_path is not None else default_socket_path()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._buffered: deque[dict[str, Any]] = deque()
        self._req_counter: int = 0
        self.initial_snapshot: dict[str, Any] | None = None

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    async def __aenter__(self) -> ChampoSocketClient:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def connect(self) -> None:
        """Open the Unix socket connection and consume the initial handshake snapshot."""
        self._reader, self._writer = await asyncio.open_unix_connection(
            str(self._socket_path),
            limit=MAX_NDJSON_LINE_BYTES,
        )
        first = await self._read_wire_event(timeout_sec=5.0)
        if first is not None and first.get("type") == "snapshot":
            self.initial_snapshot = first
        elif first is not None:
            self._buffered.append(first)

    async def close(self) -> None:
        """Close the underlying Unix socket cleanly."""
        if self._writer is not None:
            if not self._writer.is_closing():
                self._writer.close()
            with contextlib.suppress(OSError):
                await self._writer.wait_closed()
            self._writer = None
        self._reader = None

    async def _read_wire_event(
        self,
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any] | None:
        if self._reader is None:
            raise RuntimeError("Client is not connected.")
        coro = self._reader.readline()
        raw = (
            await asyncio.wait_for(coro, timeout=timeout_sec)
            if timeout_sec is not None
            else await coro
        )
        if not raw:
            return None
        parsed: dict[str, Any] = json.loads(raw.decode("utf-8"))
        return parsed

    async def read_event(self, *, timeout_sec: float | None = None) -> dict[str, Any] | None:
        """Return the next buffered or incoming server event, or None on EOF."""
        if self._buffered:
            return self._buffered.popleft()
        return await self._read_wire_event(timeout_sec=timeout_sec)

    async def send_raw(self, payload: dict[str, Any]) -> None:
        """Write a single NDJSON object to the socket."""
        if self._writer is None:
            raise RuntimeError("Client is not connected.")
        self._writer.write(encode_ndjson(payload))
        await self._writer.drain()

    async def send_request(
        self,
        op: str,
        *,
        on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        timeout_sec: float = 10.0,
        **fields: Any,
    ) -> dict[str, Any]:
        """Send an operation and await its correlated 'response' frame."""
        self._req_counter += 1
        req_id = f"cli-{self._req_counter}"
        payload: dict[str, Any] = {"op": op, "req_id": req_id, **fields}
        await self.send_raw(payload)

        deadline = asyncio.get_running_loop().time() + timeout_sec
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for response to '{op}' ({req_id}).")
            event = await self._read_wire_event(timeout_sec=remaining)
            if event is None:
                raise ConnectionError("Server closed connection while awaiting response.")
            if event.get("type") == "response" and event.get("req_id") == req_id:
                return event
            if on_event is not None:
                await on_event(event)
            else:
                self._buffered.append(event)

    async def ping(self) -> dict[str, Any]:
        """Send a ping request and return the response envelope."""
        return await self.send_request("ping")

    async def get_snapshot(self) -> dict[str, Any]:
        """Request a fresh snapshot and return it."""
        latest: list[dict[str, Any]] = []

        async def _capture(evt: dict[str, Any]) -> None:
            if evt.get("type") == "snapshot":
                latest.append(evt)
            else:
                self._buffered.append(evt)

        await self.send_request("snapshot.get", on_event=_capture)
        if latest:
            return latest[-1]
        if self.initial_snapshot is not None:
            return self.initial_snapshot
        raise RuntimeError("Server did not return a snapshot.")

    async def ask(
        self,
        text: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        stdout: TextIO = sys.stdout,
        stderr: TextIO = sys.stderr,
        confirm_callback: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        """Send a prompt, stream chunks, handle tool confirmations, and return chat.done."""
        resp = await self.send_request(
            "chat.send",
            text=text,
            provider=provider,
            model=model,
        )
        if not resp.get("ok"):
            code = resp.get("error_code") or "UNKNOWN"
            msg = resp.get("error") or "chat.send failed"
            raise RuntimeError(f"[{code}] {msg}")

        data = resp.get("data") or {}
        turn_id = data.get("turn_id")
        printed_chunk = False

        while True:
            event = await self.read_event()
            if event is None:
                raise ConnectionError("Server closed connection before chat.done.")

            evt_type = event.get("type")
            if evt_type == "chat.chunk" and event.get("turn_id") == turn_id:
                delta = str(event.get("delta", ""))
                stdout.write(delta)
                stdout.flush()
                printed_chunk = True
            elif evt_type == "tool.status" and event.get("turn_id") == turn_id:
                tool_name = event.get("tool_name", "")
                status = event.get("status", "")
                summary = event.get("summary", "")
                stderr.write(f"[tool:{tool_name}] {status}: {summary}\n")
                stderr.flush()
            elif evt_type == "tool.confirm_request" and event.get("turn_id") == turn_id:
                confirm_id = str(event.get("confirm_id", ""))
                if confirm_callback is not None:
                    approved = await confirm_callback(event)
                else:
                    approved = await _default_confirm_prompt(event, stderr=stderr)
                await self.send_request(
                    "tool.confirm",
                    confirm_id=confirm_id,
                    approved=approved,
                )
            elif evt_type == "error":
                code = event.get("code", "UNKNOWN")
                msg = event.get("message", "")
                stderr.write(f"[error:{code}] {msg}\n")
                stderr.flush()
            elif evt_type == "chat.done" and event.get("turn_id") == turn_id:
                if printed_chunk:
                    stdout.write("\n")
                    stdout.flush()
                return event


async def _run_repl(client: ChampoSocketClient) -> None:
    """Interactive REPL supporting slash commands and streaming turns."""
    await client.send_request("client.hello", role="cli", subscribe=None)
    snap = client.initial_snapshot or {}
    provider = snap.get("active_provider", "groq")
    model = snap.get("active_model", "")
    sys.stdout.write(
        f"CHAMPO CLI connected ({provider} / {model}). "
        "Commands: /provider, /model, /reset, /cancel, /status, /quit\n"
    )
    sys.stdout.flush()

    while True:
        try:
            line = await asyncio.to_thread(input, "champo> ")
        except (EOFError, KeyboardInterrupt):
            sys.stdout.write("\n")
            return

        text = line.strip()
        if not text:
            continue

        if text in ("/quit", "/exit"):
            return

        if text == "/status":
            latest = await client.get_snapshot()
            sys.stdout.write(json.dumps(latest, indent=2, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if text == "/reset":
            resp = await client.send_request("chat.reset")
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if text == "/cancel":
            resp = await client.send_request("chat.cancel")
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if text.startswith("/provider"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2:
                sys.stderr.write("Usage: /provider <groq|gemini>\n")
                continue
            target_provider = parts[1].strip()
            resp = await client.send_request(
                "provider.set",
                provider=target_provider,
            )
            if resp.get("ok") and (resp.get("data") or {}).get("pending_transfer"):
                choice = await asyncio.to_thread(
                    input,
                    "Mid-thread switch: [c]arry over or [i]solated (start fresh)? [i]: ",
                )
                decision = "carry_over" if choice.strip().lower().startswith("c") else "isolated"
                resp = await client.send_request(
                    "provider.set",
                    provider=target_provider,
                    transfer_decision=decision,
                )
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if text.startswith("/model"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2:
                sys.stderr.write("Usage: /model <model_id>\n")
                continue
            resp = await client.send_request("provider.set", model=parts[1].strip())
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        try:
            await client.ask(text)
        except RuntimeError as err:
            sys.stderr.write(f"{err}\n")
            sys.stderr.flush()


async def _run_cli(args: argparse.Namespace) -> int:
    async with ChampoSocketClient(socket_path=args.socket) as client:
        cmd = args.command
        if cmd == "ping":
            resp = await client.ping()
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            return 0 if resp.get("ok") else 1

        if cmd == "status":
            snap = client.initial_snapshot or await client.get_snapshot()
            sys.stdout.write(json.dumps(snap, indent=2, ensure_ascii=False) + "\n")
            return 0

        if cmd == "ask":
            prompt = " ".join(args.prompt).strip()
            if not prompt:
                sys.stderr.write("Prompt must not be empty.\n")
                return 2
            done = await client.ask(prompt)
            return 0 if not done.get("cancelled") else 1

        await _run_repl(client)
        return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="champo-cli",
        description="Headless NDJSON v1 CLI client for CHAMPO.",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=None,
        help="Path to CHAMPO Unix domain socket (defaults to $XDG_RUNTIME_DIR/champo.sock).",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("ping", help="Ping the running CHAMPO daemon.")
    sub.add_parser("status", help="Print the current daemon state snapshot as JSON.")
    ask_parser = sub.add_parser("ask", help="Send a single prompt and stream the response.")
    ask_parser.add_argument("prompt", nargs="+", help="Prompt text to send to CHAMPO.")
    return parser


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for `champo-cli`."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        code = asyncio.run(_run_cli(args))
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        sys.stderr.write(f"Could not connect to CHAMPO daemon: {exc}\n")
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    raise SystemExit(code)


if __name__ == "__main__":
    main()
