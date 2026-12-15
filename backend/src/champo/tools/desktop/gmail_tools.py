"""Strict read-only Gmail IMAP tools (EXAMINE + BODY.PEEK, zero write operations)."""

from __future__ import annotations

import asyncio
import contextlib
import email
import html
import imaplib
import logging
import os
import re
import shutil
from email.header import decode_header
from email.message import Message as EmailMessage
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.runner import truncate_output

_IMAP_HOST = "imap.gmail.com"
_IMAP_PORT = 993
_IMAP_TIMEOUT_SEC = 15.0

_HTML_SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style)[^>]*>.*?</(?:script|style)>",
    re.DOTALL | re.I,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_NL_RE = re.compile(r"\n{3,}")


def _gmail_credentials() -> tuple[str, str] | None:
    addr = os.environ.get("CHAMPO_GMAIL_ADDRESS", "").strip()
    pwd = os.environ.get("CHAMPO_GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not addr or not pwd:
        return None
    return addr, pwd


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _strip_html(raw_html: str) -> str:
    cleaned = _HTML_SCRIPT_STYLE_RE.sub(" ", raw_html)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    return _MULTI_NL_RE.sub("\n\n", "\n".join(lines))


def _extract_body_text(msg: EmailMessage) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            ctype = part.get_content_type().lower()
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if msg.get_content_type().lower() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        return "\n\n".join(p.strip() for p in plain_parts if p.strip())
    if html_parts:
        return _strip_html("\n".join(html_parts))
    return "(no readable text body)"


def _open_readonly_imap(mailbox: str) -> imaplib.IMAP4_SSL:
    creds = _gmail_credentials()
    if creds is None:
        raise RuntimeError(
            "Gmail credentials not configured. Add CHAMPO_GMAIL_ADDRESS and "
            "CHAMPO_GMAIL_APP_PASSWORD to ~/.config/champo/secrets.env."
        )
    addr, pwd = creds
    conn = imaplib.IMAP4_SSL(_IMAP_HOST, _IMAP_PORT, timeout=_IMAP_TIMEOUT_SEC)
    conn.login(addr, pwd)
    # readonly=True issues IMAP EXAMINE — strictly read-only, never marks messages read.
    status, _ = conn.select(mailbox, readonly=True)
    if status != "OK":
        conn.logout()
        raise RuntimeError(f"Could not open mailbox '{mailbox}' in read-only mode.")
    return conn


def _fetch_header_summaries(
    conn: imaplib.IMAP4_SSL,
    uids: list[bytes],
) -> list[dict[str, str]]:
    if not uids:
        return []
    summaries: list[dict[str, str]] = []
    # Fetch newest first
    for uid_b in reversed(uids):
        uid_str = uid_b.decode("ascii", errors="ignore")
        status, data = conn.uid(
            "FETCH",
            uid_str,
            "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])",
        )
        if status != "OK" or not data:
            continue
        raw_header = b""
        flags_meta = ""
        for item in data:
            if isinstance(item, tuple):
                flags_meta = item[0].decode("utf-8", errors="ignore")
                raw_header = item[1]
                break
        parsed = email.message_from_bytes(raw_header)
        is_unread = "\\Seen" not in flags_meta
        summaries.append(
            {
                "uid": uid_str,
                "from": _decode_mime_header(parsed.get("From")),
                "subject": _decode_mime_header(parsed.get("Subject")) or "(no subject)",
                "date": _decode_mime_header(parsed.get("Date")),
                "unread": "unread" if is_unread else "read",
            }
        )
    return summaries


def _format_summaries(title: str, items: list[dict[str, str]]) -> str:
    if not items:
        return f"{title}\n(no matching emails)"
    lines = [title]
    for it in items:
        tag = "[UNREAD] " if it["unread"] == "unread" else ""
        lines.append(
            f"- UID {it['uid']}: {tag}**{it['subject']}** — From: {it['from']} ({it['date']})"
        )
    return "\n".join(lines)


class GmailListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mailbox: str = Field(default="INBOX", description="IMAP mailbox name (default: INBOX).")
    limit: int = Field(default=10, ge=1, le=25, description="Max number of recent emails.")
    unread_only: bool = Field(default=False, description="Only list unread emails.")


class GmailListMessagesTool(BaseTool):
    """Tier-0 read-only Gmail inbox listing tool (Google Gemini-only)."""

    name = "gmail_list_messages"
    description = (
        "Read-only: list recent emails from Gmail (subject, sender, date, UID) without "
        "marking anything as read. Processed strictly by Google Gemini."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GmailListArgs

    def _sync_list(self, typed: GmailListArgs) -> str:
        conn = _open_readonly_imap(typed.mailbox)
        try:
            criteria = "UNSEEN" if typed.unread_only else "ALL"
            status, data = conn.uid("SEARCH", criteria)
            if status != "OK" or not data or not data[0]:
                return f"Gmail ({typed.mailbox}): no messages found."
            all_uids = data[0].split()
            recent = all_uids[-typed.limit :]
            items = _fetch_header_summaries(conn, recent)
            label = f"Gmail {typed.mailbox} ({'unread' if typed.unread_only else 'recent'}):"
            return _format_summaries(label, items)
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(GmailListArgs, args)
        try:
            out = await asyncio.to_thread(self._sync_list, typed)
            return ToolResult(call_id="", name=self.name, ok=True, content=out)
        except Exception as exc:
            return ToolResult(call_id="", name=self.name, ok=False, content=f"Gmail error: {exc}")


class GmailSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        min_length=1,
        max_length=256,
        description="Search query (supports Gmail syntax like 'from:gcash' or keywords).",
    )
    mailbox: str = Field(default="INBOX", description="IMAP mailbox to search (default: INBOX).")
    limit: int = Field(default=10, ge=1, le=25, description="Max matching emails to return.")


class GmailSearchTool(BaseTool):
    """Tier-0 read-only Gmail search tool (Google Gemini-only)."""

    name = "gmail_search"
    description = (
        "Read-only: search Gmail messages by sender, subject, or keyword without modifying "
        "read status. Returns matching UIDs, subjects, senders, and dates."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GmailSearchArgs

    def _sync_search(self, typed: GmailSearchArgs) -> str:
        conn = _open_readonly_imap(typed.mailbox)
        try:
            safe_q = typed.query.replace('"', "").strip()
            # Gmail supports X-GM-RAW for full Gmail search syntax; fallback to standard TEXT.
            status, data = conn.uid("SEARCH", "X-GM-RAW", f'"{safe_q}"')
            if status != "OK":
                status, data = conn.uid("SEARCH", "TEXT", f'"{safe_q}"')
            if status != "OK" or not data or not data[0]:
                return f"No Gmail messages matching '{safe_q}'."
            uids = data[0].split()[-typed.limit :]
            items = _fetch_header_summaries(conn, uids)
            return _format_summaries(f"Gmail search '{safe_q}':", items)
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(GmailSearchArgs, args)
        try:
            out = await asyncio.to_thread(self._sync_search, typed)
            return ToolResult(call_id="", name=self.name, ok=True, content=out)
        except Exception as exc:
            return ToolResult(call_id="", name=self.name, ok=False, content=f"Gmail error: {exc}")


class GmailReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str = Field(
        min_length=1,
        max_length=32,
        pattern=r"^\d+$",
        description="Numeric IMAP UID from gmail_list_messages or gmail_search.",
    )
    mailbox: str = Field(default="INBOX", description="IMAP mailbox name (default: INBOX).")
    max_chars: int = Field(default=4000, ge=200, le=12000, description="Max body characters.")


class GmailReadMessageTool(BaseTool):
    """Tier-0 read-only Gmail message reader using BODY.PEEK[] (Google Gemini-only)."""

    name = "gmail_read_message"
    description = (
        "Read-only: fetch the full headers and text body of a single Gmail message by UID "
        "without marking it as read."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GmailReadArgs

    def _sync_read(self, typed: GmailReadArgs) -> str:
        conn = _open_readonly_imap(typed.mailbox)
        try:
            status, data = conn.uid("FETCH", typed.uid, "(BODY.PEEK[])")
            if status != "OK" or not data:
                return f"Email UID {typed.uid} not found in {typed.mailbox}."
            raw_bytes = b""
            for item in data:
                if isinstance(item, tuple):
                    raw_bytes = item[1]
                    break
            if not raw_bytes:
                return f"Email UID {typed.uid} returned empty payload."
            parsed = email.message_from_bytes(raw_bytes)
            subj = _decode_mime_header(parsed.get("Subject")) or "(no subject)"
            sender = _decode_mime_header(parsed.get("From"))
            date_str = _decode_mime_header(parsed.get("Date"))
            body = truncate_output(_extract_body_text(parsed), max_chars=typed.max_chars)
            return f"Subject: {subj}\nFrom: {sender}\nDate: {date_str}\n\n{body}"
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    async def execute(self, args: BaseModel) -> ToolResult:
        typed = cast(GmailReadArgs, args)
        try:
            out = await asyncio.to_thread(self._sync_read, typed)
            return ToolResult(call_id="", name=self.name, ok=True, content=out)
        except Exception as exc:
            return ToolResult(call_id="", name=self.name, ok=False, content=f"Gmail error: {exc}")


def is_gmail_tool(name: str) -> bool:
    """Return True for any read-only Gmail tool that must remain strictly Google Gemini-only."""
    return name.startswith("gmail_")


def register_gmail_tools(registry: Any) -> None:
    """Register read-only Gmail IMAP tools into the provided ToolRegistry."""
    registry.register(GmailListMessagesTool())
    registry.register(GmailSearchTool())
    registry.register(GmailReadMessageTool())


_gmail_logger = logging.getLogger("champo.gmail_notifier")


def _poll_unseen_sync(seen_uids: set[str], *, baseline_only: bool) -> list[dict[str, str]]:
    """Sync IMAP poll returning newly arrived unread email summaries (updates seen_uids)."""
    conn = _open_readonly_imap("INBOX")
    try:
        status, data = conn.uid("SEARCH", "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return []
        current_uids = [u.decode("ascii", errors="ignore") for u in data[0].split()]
        if baseline_only:
            seen_uids.update(current_uids)
            return []
        new_uid_bytes = [u.encode("ascii") for u in current_uids if u not in seen_uids]
        seen_uids.update(current_uids)
        if not new_uid_bytes:
            return []
        return _fetch_header_summaries(conn, new_uid_bytes[-10:])
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


class GmailInboxNotifier:
    """Lightweight zero-token background IMAP poller pushing native notify-send alerts."""

    def __init__(self, *, interval_sec: float = 300.0) -> None:
        self._interval_sec = max(30.0, interval_sec)
        self._seen_uids: set[str] = set()
        self._initialized = False
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start background polling if Gmail credentials and notify-send are available."""
        if self._task is not None or _gmail_credentials() is None:
            return
        self._task = asyncio.create_task(self._run_loop(), name="champo-gmail-notifier")

    async def stop(self) -> None:
        """Stop the background polling task cleanly."""
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _send_desktop_notification(self, title: str, body: str) -> None:
        notify_bin = shutil.which("notify-send")
        if notify_bin is None:
            return
        proc = await asyncio.create_subprocess_exec(
            notify_bin,
            "-a",
            "Champo",
            "-i",
            "mail-unread",
            title,
            body,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    async def poll_once(self) -> list[dict[str, str]]:
        """Run a single poll cycle; first run establishes baseline without notifying."""
        baseline = not self._initialized
        items = await asyncio.to_thread(
            _poll_unseen_sync,
            self._seen_uids,
            baseline_only=baseline,
        )
        self._initialized = True
        if not items:
            return []

        if len(items) <= 3:
            for it in items:
                sender = it.get("from", "Unknown").split("<")[0].strip().strip('"') or it.get(
                    "from", "Gmail"
                )
                subject = it.get("subject", "(no subject)")
                await self._send_desktop_notification(f"New email · {sender}", subject)
        else:
            latest = items[0]
            sender = latest.get("from", "Gmail").split("<")[0].strip().strip('"') or "Gmail"
            await self._send_desktop_notification(
                f"{len(items)} new emails",
                f"Latest from {sender}: {latest.get('subject', '(no subject)')}",
            )
        return items

    async def _run_loop(self) -> None:
        # Short initial delay so daemon startup finishes cleanly before first IMAP check.
        await asyncio.sleep(5.0)
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _gmail_logger.debug("Gmail background poll skipped: %s", exc)
            await asyncio.sleep(self._interval_sec)
