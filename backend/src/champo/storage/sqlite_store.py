"""SQLite + FTS5 persistent memory store for sessions, messages, preferences, and reminders."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, cast

import aiosqlite
from pydantic import BaseModel

from champo.core.errors import ChampoError, ErrorCode
from champo.core.models import Message, Role, Session, ToolCall, ToolResult

_MAX_TITLE_CHARS = 80
_FTS_TOKEN_RE = re.compile(r"\w+", flags=re.UNICODE)


def _default_now_ms() -> int:
    return int(time.time() * 1000)


def _build_safe_fts_query(query: str) -> str | None:
    """Convert raw user query text into a syntax-safe FTS5 quoted-token MATCH expression."""
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return None
    escaped = [f'"{tok.replace(chr(34), chr(34) * 2)}"' for tok in tokens]
    return " ".join(escaped)


def _derive_session_title(content: str) -> str:
    """Create a concise single-line session title from the first user message."""
    collapsed = " ".join(content.split())
    if len(collapsed) <= _MAX_TITLE_CHARS:
        return collapsed
    return collapsed[: _MAX_TITLE_CHARS - 1].rstrip() + "…"


class ReminderRecord(BaseModel):
    """Persisted user reminder / task item."""

    id: str
    text: str
    due_at_ms: int | None = None
    status: Literal["pending", "completed"] = "pending"
    created_at_ms: int
    completed_at_ms: int | None = None


class MemorySearchHit(BaseModel):
    """Single FTS5 conversation history search match."""

    session_id: str
    message_id: str
    seq: int
    role: Role
    content: str
    created_at_ms: int


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL DEFAULT '',
        provider_scope TEXT,
        summary TEXT NOT NULL DEFAULT '',
        summary_through_seq INTEGER NOT NULL DEFAULT 0,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 0,
        is_pinned INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        tool_calls_json TEXT NOT NULL DEFAULT '[]',
        tool_result_json TEXT,
        provider TEXT,
        model TEXT,
        attachments_json TEXT NOT NULL DEFAULT '[]',
        provider_metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at_ms INTEGER NOT NULL,
        UNIQUE(session_id, seq)
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        content,
        content='messages',
        content_rowid='rowid'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages
    WHEN NEW.role IN ('user', 'assistant')
    BEGIN
        INSERT INTO messages_fts(rowid, content) VALUES (NEW.rowid, NEW.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages
    WHEN OLD.role IN ('user', 'assistant')
    BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
        VALUES ('delete', OLD.rowid, OLD.content);
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS preferences (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reminders (
        id TEXT PRIMARY KEY,
        text TEXT NOT NULL,
        due_at_ms INTEGER,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at_ms INTEGER NOT NULL,
        completed_at_ms INTEGER
    )
    """,
)


class SqliteMemoryStore:
    """Async SQLite + FTS5 persistence store implementing SessionStore and memory APIs.

    Security invariant: API keys and secrets must NEVER be stored in this database.
    """

    def __init__(
        self,
        db_path: Path,
        now_ms: Callable[[], int] = _default_now_ms,
    ) -> None:
        self._db_path = db_path
        self._now_ms = now_ms
        self._conn: aiosqlite.Connection | None = None
        self._init_lock = asyncio.Lock()

    @property
    def db_path(self) -> Path:
        return self._db_path

    async def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            await self.initialize()
        assert self._conn is not None
        return self._conn

    async def initialize(self) -> None:
        """Open the SQLite connection, apply pragmas & 0600 permissions, and ensure schema."""
        async with self._init_lock:
            if self._conn is not None:
                return

            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(str(self._db_path))
            conn.row_factory = aiosqlite.Row

            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.execute("PRAGMA synchronous=NORMAL")

            for stmt in _SCHEMA_STATEMENTS:
                await conn.execute(stmt)
            # Idempotent migrations for existing databases.
            col_cur = await conn.execute("PRAGMA table_info(sessions)")
            existing_cols = {str(r["name"]) for r in await col_cur.fetchall()}
            if "is_pinned" not in existing_cols:
                await conn.execute(
                    "ALTER TABLE sessions ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0"
                )
            if "summary" not in existing_cols:
                await conn.execute(
                    "ALTER TABLE sessions ADD COLUMN summary TEXT NOT NULL DEFAULT ''"
                )
            if "summary_through_seq" not in existing_cols:
                await conn.execute(
                    "ALTER TABLE sessions ADD COLUMN summary_through_seq INTEGER NOT NULL DEFAULT 0"
                )
            await conn.commit()

            if self._db_path.exists():
                os.chmod(self._db_path, 0o600)
            self._conn = conn

    async def close(self) -> None:
        """Close the underlying SQLite connection cleanly."""
        conn = self._conn
        self._conn = None
        if conn is not None:
            await conn.close()

    @staticmethod
    def _row_to_session(row: aiosqlite.Row) -> Session:
        keys = set(row.keys())
        return Session(
            id=str(row["id"]),
            provider_scope=str(row["provider_scope"])
            if row["provider_scope"] is not None
            else None,
            summary=str(row["summary"]) if "summary" in keys and row["summary"] is not None else "",
            summary_through_seq=(
                int(row["summary_through_seq"])
                if "summary_through_seq" in keys and row["summary_through_seq"] is not None
                else 0
            ),
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    @staticmethod
    def _row_to_message(row: aiosqlite.Row) -> Message:
        raw_tool_calls = json.loads(str(row["tool_calls_json"]))
        tool_calls = [ToolCall.model_validate(item) for item in raw_tool_calls]

        raw_tool_result = row["tool_result_json"]
        tool_result = (
            ToolResult.model_validate(json.loads(str(raw_tool_result)))
            if raw_tool_result is not None
            else None
        )

        attachments = cast(list[dict[str, Any]], json.loads(str(row["attachments_json"])))
        provider_metadata = cast(
            dict[str, Any], json.loads(str(row["provider_metadata_json"]))
        )

        return Message(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            seq=int(row["seq"]),
            role=Role(str(row["role"])),
            content=str(row["content"]),
            tool_calls=tool_calls,
            tool_result=tool_result,
            provider=str(row["provider"]) if row["provider"] is not None else None,
            model=str(row["model"]) if row["model"] is not None else None,
            created_at_ms=int(row["created_at_ms"]),
            attachments=attachments,
            provider_metadata=provider_metadata,
        )

    @staticmethod
    def _row_to_reminder(row: aiosqlite.Row) -> ReminderRecord:
        status_str = str(row["status"])
        status: Literal["pending", "completed"] = (
            "completed" if status_str == "completed" else "pending"
        )
        return ReminderRecord(
            id=str(row["id"]),
            text=str(row["text"]),
            due_at_ms=int(row["due_at_ms"]) if row["due_at_ms"] is not None else None,
            status=status,
            created_at_ms=int(row["created_at_ms"]),
            completed_at_ms=(
                int(row["completed_at_ms"]) if row["completed_at_ms"] is not None else None
            ),
        )

    # --- SessionStore Protocol implementation ---

    async def get_or_create_active(self) -> Session:
        """Return the persisted active session, or create and activate a new one."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            """
            SELECT id, provider_scope, summary, summary_through_seq, created_at_ms, updated_at_ms
            FROM sessions
            WHERE is_active = 1
            ORDER BY updated_at_ms DESC
            LIMIT 1
            """
        )
        row = await cursor.fetchone()
        if row is not None:
            return self._row_to_session(row)

        now = self._now_ms()
        session = Session(
            id=f"sess_{uuid.uuid4().hex[:12]}",
            provider_scope=None,
            created_at_ms=now,
            updated_at_ms=now,
        )
        await conn.execute(
            """
            INSERT INTO sessions
                (id, title, provider_scope, created_at_ms, updated_at_ms, is_active)
            VALUES (?, '', ?, ?, ?, 1)
            """,
            (session.id, session.provider_scope, session.created_at_ms, session.updated_at_ms),
        )
        await conn.commit()
        return session

    async def create_session(self, provider_scope: str | None = None) -> Session:
        """Create and persist a new inactive session."""
        conn = await self._require_conn()
        now = self._now_ms()
        session = Session(
            id=f"sess_{uuid.uuid4().hex[:12]}",
            provider_scope=provider_scope,
            created_at_ms=now,
            updated_at_ms=now,
        )
        await conn.execute(
            """
            INSERT INTO sessions
                (id, title, provider_scope, created_at_ms, updated_at_ms, is_active)
            VALUES (?, '', ?, ?, ?, 0)
            """,
            (session.id, session.provider_scope, session.created_at_ms, session.updated_at_ms),
        )
        await conn.commit()
        return session

    async def get_session(self, session_id: str) -> Session | None:
        """Fetch a session by ID, or None if not found."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            """
            SELECT id, provider_scope, summary, summary_through_seq, created_at_ms, updated_at_ms
            FROM sessions
            WHERE id = ?
            """,
            (session_id,),
        )
        row = await cursor.fetchone()
        return self._row_to_session(row) if row is not None else None

    async def set_provider_scope(
        self,
        session_id: str,
        provider_scope: str | None,
    ) -> Session:
        """Update the provider scope of an existing session."""
        conn = await self._require_conn()
        existing = await self.get_session(session_id)
        if existing is None:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")

        now = self._now_ms()
        await conn.execute(
            """
            UPDATE sessions
            SET provider_scope = ?, updated_at_ms = ?
            WHERE id = ?
            """,
            (provider_scope, now, session_id),
        )
        await conn.commit()
        return existing.model_copy(
            update={"provider_scope": provider_scope, "updated_at_ms": now},
            deep=True,
        )

    async def update_summary(
        self,
        session_id: str,
        summary: str,
        summary_through_seq: int,
    ) -> Session:
        """Persist an updated rolling thread summary and its watermark sequence."""
        conn = await self._require_conn()
        existing = await self.get_session(session_id)
        if existing is None:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")

        now = self._now_ms()
        await conn.execute(
            """
            UPDATE sessions
            SET summary = ?, summary_through_seq = ?, updated_at_ms = ?
            WHERE id = ?
            """,
            (summary, summary_through_seq, now, session_id),
        )
        await conn.commit()
        return existing.model_copy(
            update={
                "summary": summary,
                "summary_through_seq": summary_through_seq,
                "updated_at_ms": now,
            },
            deep=True,
        )

    async def append_message(self, session_id: str, message: Message) -> Message:
        """Append a message with monotonic per-session seq and auto-populate session title."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            "SELECT id, title FROM sessions WHERE id = ?",
            (session_id,),
        )
        session_row = await cursor.fetchone()
        if session_row is None:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")

        if message.session_id != session_id:
            raise ChampoError(
                ErrorCode.INVALID_REQUEST,
                f"Message session_id '{message.session_id}' does not match '{session_id}'",
            )

        seq_cursor = await conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM messages WHERE session_id = ?",
            (session_id,),
        )
        seq_row = await seq_cursor.fetchone()
        next_seq = int(seq_row["next_seq"]) if seq_row is not None else 1

        tool_calls_json = json.dumps(
            [tc.model_dump(mode="json") for tc in message.tool_calls],
            separators=(",", ":"),
        )
        tool_result_json = (
            json.dumps(message.tool_result.model_dump(mode="json"), separators=(",", ":"))
            if message.tool_result is not None
            else None
        )
        attachments_json = json.dumps(message.attachments, separators=(",", ":"))
        provider_metadata_json = json.dumps(message.provider_metadata, separators=(",", ":"))

        await conn.execute(
            """
            INSERT INTO messages (
                id, session_id, seq, role, content,
                tool_calls_json, tool_result_json,
                provider, model, attachments_json, provider_metadata_json,
                created_at_ms
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.id,
                session_id,
                next_seq,
                message.role.value,
                message.content,
                tool_calls_json,
                tool_result_json,
                message.provider,
                message.model,
                attachments_json,
                provider_metadata_json,
                message.created_at_ms,
            ),
        )

        now = self._now_ms()
        current_title = str(session_row["title"])
        if not current_title and message.role is Role.USER and message.content.strip():
            new_title = _derive_session_title(message.content)
            await conn.execute(
                "UPDATE sessions SET title = ?, updated_at_ms = ? WHERE id = ?",
                (new_title, now, session_id),
            )
        else:
            await conn.execute(
                "UPDATE sessions SET updated_at_ms = ? WHERE id = ?",
                (now, session_id),
            )

        await conn.commit()
        return message.model_copy(update={"seq": next_seq}, deep=True)

    async def list_messages(
        self,
        session_id: str,
        *,
        limit: int = 50,
        before_seq: int | None = None,
    ) -> tuple[list[Message], bool]:
        """Return up to limit messages in ascending seq order and whether older rows exist."""
        conn = await self._require_conn()
        if await self.get_session(session_id) is None:
            raise ChampoError(ErrorCode.NOT_FOUND, f"Session not found: {session_id}")
        if limit <= 0:
            raise ChampoError(ErrorCode.INVALID_REQUEST, "limit must be a positive integer")

        fetch_limit = limit + 1
        if before_seq is None:
            cursor = await conn.execute(
                """
                SELECT id, session_id, seq, role, content,
                       tool_calls_json, tool_result_json,
                       provider, model, attachments_json, provider_metadata_json,
                       created_at_ms
                FROM messages
                WHERE session_id = ?
                ORDER BY seq DESC
                LIMIT ?
                """,
                (session_id, fetch_limit),
            )
        else:
            cursor = await conn.execute(
                """
                SELECT id, session_id, seq, role, content,
                       tool_calls_json, tool_result_json,
                       provider, model, attachments_json, provider_metadata_json,
                       created_at_ms
                FROM messages
                WHERE session_id = ? AND seq < ?
                ORDER BY seq DESC
                LIMIT ?
                """,
                (session_id, before_seq, fetch_limit),
            )

        rows = list(await cursor.fetchall())
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        page_rows.reverse()
        return [self._row_to_message(row) for row in page_rows], has_more

    async def reset_session(self, provider_scope: str | None = None) -> Session:
        """Create and activate a fresh session while keeping prior sessions searchable."""
        conn = await self._require_conn()
        now = self._now_ms()
        session = Session(
            id=f"sess_{uuid.uuid4().hex[:12]}",
            provider_scope=provider_scope,
            created_at_ms=now,
            updated_at_ms=now,
        )
        await conn.execute("UPDATE sessions SET is_active = 0 WHERE is_active = 1")
        await conn.execute(
            """
            INSERT INTO sessions
                (id, title, provider_scope, created_at_ms, updated_at_ms, is_active)
            VALUES (?, '', ?, ?, ?, 1)
            """,
            (session.id, session.provider_scope, session.created_at_ms, session.updated_at_ms),
        )
        await conn.commit()
        return session

    # --- Session management ---

    async def list_sessions(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """List persisted sessions ordered by updated_at_ms DESC with message counts."""
        conn = await self._require_conn()
        safe_limit = max(1, limit)
        cursor = await conn.execute(
            """
            SELECT
                s.id,
                s.title,
                s.provider_scope,
                s.created_at_ms,
                s.updated_at_ms,
                s.is_active,
                s.is_pinned,
                COUNT(m.id) AS message_count
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            GROUP BY s.id
            ORDER BY s.is_pinned DESC, s.updated_at_ms DESC, s.rowid DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        rows = await cursor.fetchall()
        return [
            {
                "id": str(row["id"]),
                "title": str(row["title"]),
                "provider_scope": (
                    str(row["provider_scope"]) if row["provider_scope"] is not None else None
                ),
                "created_at_ms": int(row["created_at_ms"]),
                "updated_at_ms": int(row["updated_at_ms"]),
                "is_active": bool(row["is_active"]),
                "is_pinned": bool(row["is_pinned"]),
                "message_count": int(row["message_count"]),
            }
            for row in rows
        ]

    async def rename_session(self, session_id: str, title: str) -> bool:
        """Update the display title of a persisted session."""
        conn = await self._require_conn()
        clean_title = title.strip()[:120]
        cursor = await conn.execute(
            "UPDATE sessions SET title = ? WHERE id = ?",
            (clean_title, session_id),
        )
        await conn.commit()
        return bool(cursor.rowcount and cursor.rowcount > 0)

    async def pin_session(self, session_id: str, pinned: bool) -> bool:
        """Pin or unpin a persisted session so pinned chats stay at the top of History."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            "UPDATE sessions SET is_pinned = ? WHERE id = ?",
            (1 if pinned else 0, session_id),
        )
        await conn.commit()
        return bool(cursor.rowcount and cursor.rowcount > 0)

    async def switch_session(self, session_id: str) -> Session:
        """Mark target session active; raises KeyError if session_id does not exist."""
        conn = await self._require_conn()
        target = await self.get_session(session_id)
        if target is None:
            raise KeyError(session_id)

        await conn.execute("UPDATE sessions SET is_active = 0 WHERE is_active = 1")
        await conn.execute("UPDATE sessions SET is_active = 1 WHERE id = ?", (session_id,))
        await conn.commit()
        return target

    async def delete_session(self, session_id: str) -> bool:
        """Delete a session and its messages; ensure an active session still exists."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            "SELECT is_active FROM sessions WHERE id = ?",
            (session_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False

        was_active = bool(row["is_active"])
        await conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

        if was_active:
            next_cursor = await conn.execute(
                """
                SELECT id FROM sessions
                ORDER BY updated_at_ms DESC, rowid DESC
                LIMIT 1
                """
            )
            next_row = await next_cursor.fetchone()
            if next_row is not None:
                await conn.execute(
                    "UPDATE sessions SET is_active = 1 WHERE id = ?",
                    (str(next_row["id"]),),
                )
            else:
                now = self._now_ms()
                new_id = f"sess_{uuid.uuid4().hex[:12]}"
                await conn.execute(
                    """
                    INSERT INTO sessions
                        (id, title, provider_scope, created_at_ms, updated_at_ms, is_active)
                    VALUES (?, '', NULL, ?, ?, 1)
                    """,
                    (new_id, now, now),
                )

        await conn.commit()
        return True

    # --- FTS5 search ---

    async def search_messages(self, query: str, *, limit: int = 10) -> list[MemorySearchHit]:
        """Full-text search across user and assistant messages using SQLite FTS5."""
        conn = await self._require_conn()
        fts_query = _build_safe_fts_query(query)
        if fts_query is None:
            return []

        safe_limit = max(1, limit)
        cursor = await conn.execute(
            """
            SELECT m.session_id, m.id, m.seq, m.role, m.content, m.created_at_ms
            FROM messages_fts f
            JOIN messages m ON m.rowid = f.rowid
            WHERE messages_fts MATCH ?
            ORDER BY bm25(messages_fts), m.created_at_ms DESC
            LIMIT ?
            """,
            (fts_query, safe_limit),
        )
        rows = await cursor.fetchall()
        return [
            MemorySearchHit(
                session_id=str(row["session_id"]),
                message_id=str(row["id"]),
                seq=int(row["seq"]),
                role=Role(str(row["role"])),
                content=str(row["content"]),
                created_at_ms=int(row["created_at_ms"]),
            )
            for row in rows
        ]

    # --- Preferences ---

    async def set_preference(self, key: str, value: str) -> None:
        """Create or update a persisted user preference."""
        conn = await self._require_conn()
        now = self._now_ms()
        await conn.execute(
            """
            INSERT INTO preferences (key, value, updated_at_ms)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at_ms = excluded.updated_at_ms
            """,
            (key, value, now),
        )
        await conn.commit()

    async def get_preference(self, key: str) -> str | None:
        """Fetch a single preference value by key, or None if absent."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            "SELECT value FROM preferences WHERE key = ?",
            (key,),
        )
        row = await cursor.fetchone()
        return str(row["value"]) if row is not None else None

    async def list_preferences(self) -> dict[str, str]:
        """Return all persisted user preferences sorted by key."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            "SELECT key, value FROM preferences ORDER BY key ASC"
        )
        rows = await cursor.fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    async def delete_preference(self, key: str) -> bool:
        """Delete a preference by key; return True if a row was removed."""
        conn = await self._require_conn()
        cursor = await conn.execute("DELETE FROM preferences WHERE key = ?", (key,))
        await conn.commit()
        return cursor.rowcount > 0

    # --- Reminders / Tasks ---

    async def add_reminder(
        self,
        text: str,
        *,
        due_at_ms: int | None = None,
    ) -> ReminderRecord:
        """Create and persist a new pending reminder."""
        conn = await self._require_conn()
        now = self._now_ms()
        record = ReminderRecord(
            id=f"rem_{uuid.uuid4().hex[:12]}",
            text=text,
            due_at_ms=due_at_ms,
            status="pending",
            created_at_ms=now,
            completed_at_ms=None,
        )
        await conn.execute(
            """
            INSERT INTO reminders (id, text, due_at_ms, status, created_at_ms, completed_at_ms)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.text,
                record.due_at_ms,
                record.status,
                record.created_at_ms,
                record.completed_at_ms,
            ),
        )
        await conn.commit()
        return record

    async def list_reminders(
        self,
        *,
        status: Literal["pending", "completed", "all"] = "pending",
    ) -> list[ReminderRecord]:
        """List reminders filtered by status, ordered by created_at_ms ASC."""
        conn = await self._require_conn()
        if status == "all":
            cursor = await conn.execute(
                """
                SELECT id, text, due_at_ms, status, created_at_ms, completed_at_ms
                FROM reminders
                ORDER BY created_at_ms ASC, rowid ASC
                """
            )
        else:
            cursor = await conn.execute(
                """
                SELECT id, text, due_at_ms, status, created_at_ms, completed_at_ms
                FROM reminders
                WHERE status = ?
                ORDER BY created_at_ms ASC, rowid ASC
                """,
                (status,),
            )
        rows = await cursor.fetchall()
        return [self._row_to_reminder(row) for row in rows]

    async def complete_reminder(self, reminder_id: str) -> ReminderRecord | None:
        """Mark a reminder completed and return the updated record, or None if not found."""
        conn = await self._require_conn()
        cursor = await conn.execute(
            """
            SELECT id, text, due_at_ms, status, created_at_ms, completed_at_ms
            FROM reminders
            WHERE id = ?
            """,
            (reminder_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None

        now = self._now_ms()
        await conn.execute(
            """
            UPDATE reminders
            SET status = 'completed', completed_at_ms = ?
            WHERE id = ?
            """,
            (now, reminder_id),
        )
        await conn.commit()
        return ReminderRecord(
            id=str(row["id"]),
            text=str(row["text"]),
            due_at_ms=int(row["due_at_ms"]) if row["due_at_ms"] is not None else None,
            status="completed",
            created_at_ms=int(row["created_at_ms"]),
            completed_at_ms=now,
        )

    async def delete_reminder(self, reminder_id: str) -> bool:
        """Delete a reminder by ID; return True if a row was removed."""
        conn = await self._require_conn()
        cursor = await conn.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
        await conn.commit()
        return cursor.rowcount > 0
