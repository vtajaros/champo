"""Phase 4 persistent memory tools (preferences, FTS5 search, reminders)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from champo.core.models import PermissionTier, ToolResult
from champo.storage.sqlite_store import SqliteMemoryStore
from champo.tools.base import BaseTool
from champo.tools.registry import ToolRegistry


def _parse_iso_to_ms(raw: str) -> int:
    """Parse an ISO-8601 timestamp string into epoch milliseconds."""
    dt = datetime.fromisoformat(raw.strip())
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return int(dt.timestamp() * 1000)


class RememberPreferenceArgs(BaseModel):
    """Arguments for saving a user preference."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=120, description="Short preference key.")
    value: str = Field(min_length=1, max_length=500, description="Preference value to remember.")

    @field_validator("key", "value")
    @classmethod
    def _strip_non_empty(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Value must not be empty.")
        return cleaned


class RecallPreferencesArgs(BaseModel):
    """Arguments for listing saved user preferences (no parameters)."""

    model_config = ConfigDict(extra="forbid")


class SearchMemoryArgs(BaseModel):
    """Arguments for searching past conversation history via FTS5."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=300, description="Search keywords or phrase.")
    limit: int = Field(
        default=8,
        ge=1,
        le=20,
        description="Maximum number of matching messages to return (1-20).",
    )


class AddReminderArgs(BaseModel):
    """Arguments for creating a persistent reminder or task."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=500, description="Reminder or task description.")
    due_iso: str | None = Field(
        default=None,
        description="Optional due date/time in ISO-8601 format (e.g., '2026-12-20T10:00:00Z').",
    )

    @field_validator("text")
    @classmethod
    def _validate_text(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Reminder text must not be empty.")
        return cleaned

    @field_validator("due_iso")
    @classmethod
    def _validate_due_iso(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        try:
            _parse_iso_to_ms(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid ISO-8601 timestamp for due_iso: '{cleaned}'") from exc
        return cleaned


class ListRemindersArgs(BaseModel):
    """Arguments for listing saved reminders."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["pending", "completed", "all"] = Field(
        default="pending",
        description="Filter reminders by status: 'pending', 'completed', or 'all'.",
    )


class CompleteReminderArgs(BaseModel):
    """Arguments for marking a reminder completed."""

    model_config = ConfigDict(extra="forbid")

    reminder_id: str = Field(
        min_length=1,
        max_length=120,
        description="ID of the reminder to mark as completed.",
    )


class RememberPreferenceTool(BaseTool):
    """Persist a user preference key-value pair in SQLite memory."""

    name = "remember_preference"
    description = (
        "Remember a durable user preference (such as preferred editor, timezone, "
        "formatting style, or personal workflow detail) across sessions."
    )
    tier = PermissionTier.REVERSIBLE
    args_model = RememberPreferenceArgs

    def __init__(self, memory_store: SqliteMemoryStore) -> None:
        self._store = memory_store

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, RememberPreferenceArgs)
            else RememberPreferenceArgs.model_validate(args)
        )
        await self._store.set_preference(parsed.key, parsed.value)
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Saved preference '{parsed.key}' = '{parsed.value}'.",
            metadata={"key": parsed.key, "value": parsed.value},
        )


class RecallPreferencesTool(BaseTool):
    """List all persisted user preferences."""

    name = "recall_preferences"
    description = "Retrieve all saved user preferences from persistent memory."
    tier = PermissionTier.READ_ONLY
    args_model = RecallPreferencesArgs

    def __init__(self, memory_store: SqliteMemoryStore) -> None:
        self._store = memory_store

    async def execute(self, args: BaseModel) -> ToolResult:
        _ = (
            args
            if isinstance(args, RecallPreferencesArgs)
            else RecallPreferencesArgs.model_validate(args)
        )
        prefs = await self._store.list_preferences()
        if not prefs:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=True,
                content="No user preferences saved yet.",
                metadata={"preferences": {}},
            )
        lines = [f"- {k}: {v}" for k, v in prefs.items()]
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content="Saved preferences:\n" + "\n".join(lines),
            metadata={"preferences": prefs},
        )


class SearchMemoryTool(BaseTool):
    """Full-text search across past conversation history."""

    name = "search_memory"
    description = (
        "Search past conversation messages across all saved sessions using full-text search."
    )
    tier = PermissionTier.READ_ONLY
    args_model = SearchMemoryArgs

    def __init__(self, memory_store: SqliteMemoryStore) -> None:
        self._store = memory_store

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, SearchMemoryArgs)
            else SearchMemoryArgs.model_validate(args)
        )
        hits = await self._store.search_messages(parsed.query, limit=parsed.limit)
        if not hits:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=True,
                content=f"No past messages matched '{parsed.query}'.",
                metadata={"query": parsed.query, "hits": []},
            )
        lines = [
            f"- [{h.role.value} | {h.session_id}#{h.seq}] {h.content}"
            for h in hits
        ]
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Found {len(hits)} matching message(s):\n" + "\n".join(lines),
            metadata={
                "query": parsed.query,
                "hits": [h.model_dump(mode="json") for h in hits],
            },
        )


class AddReminderTool(BaseTool):
    """Create a persistent reminder or task."""

    name = "add_reminder"
    description = "Add a persistent reminder or task with an optional ISO-8601 due time."
    tier = PermissionTier.REVERSIBLE
    args_model = AddReminderArgs

    def __init__(self, memory_store: SqliteMemoryStore) -> None:
        self._store = memory_store

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, AddReminderArgs)
            else AddReminderArgs.model_validate(args)
        )
        due_at_ms = _parse_iso_to_ms(parsed.due_iso) if parsed.due_iso is not None else None
        record = await self._store.add_reminder(parsed.text, due_at_ms=due_at_ms)
        due_note = f" (due {parsed.due_iso})" if parsed.due_iso else ""
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Added reminder [{record.id}]: {record.text}{due_note}.",
            metadata={"reminder": record.model_dump(mode="json")},
        )


class ListRemindersTool(BaseTool):
    """List persisted reminders filtered by status."""

    name = "list_reminders"
    description = "List saved reminders or tasks filtered by pending, completed, or all."
    tier = PermissionTier.READ_ONLY
    args_model = ListRemindersArgs

    def __init__(self, memory_store: SqliteMemoryStore) -> None:
        self._store = memory_store

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, ListRemindersArgs)
            else ListRemindersArgs.model_validate(args)
        )
        records = await self._store.list_reminders(status=parsed.status)
        if not records:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=True,
                content=f"No {parsed.status} reminders found.",
                metadata={"status": parsed.status, "reminders": []},
            )
        lines: list[str] = []
        for rec in records:
            due_part = ""
            if rec.due_at_ms is not None:
                due_dt = datetime.fromtimestamp(rec.due_at_ms / 1000, tz=UTC).isoformat(
                    timespec="minutes"
                )
                due_part = f" (due {due_dt})"
            lines.append(f"- [{rec.id}] ({rec.status}) {rec.text}{due_part}")
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Reminders ({parsed.status}):\n" + "\n".join(lines),
            metadata={
                "status": parsed.status,
                "reminders": [r.model_dump(mode="json") for r in records],
            },
        )


class CompleteReminderTool(BaseTool):
    """Mark a persisted reminder as completed."""

    name = "complete_reminder"
    description = "Mark an existing reminder or task as completed by its reminder_id."
    tier = PermissionTier.REVERSIBLE
    args_model = CompleteReminderArgs

    def __init__(self, memory_store: SqliteMemoryStore) -> None:
        self._store = memory_store

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, CompleteReminderArgs)
            else CompleteReminderArgs.model_validate(args)
        )
        updated = await self._store.complete_reminder(parsed.reminder_id)
        if updated is None:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Reminder not found: '{parsed.reminder_id}'.",
                metadata={"reminder_id": parsed.reminder_id},
            )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Completed reminder [{updated.id}]: {updated.text}.",
            metadata={"reminder": updated.model_dump(mode="json")},
        )


def register_memory_tools(registry: ToolRegistry, memory_store: SqliteMemoryStore) -> None:
    """Register all Phase 4 persistent memory tools on the given ToolRegistry."""
    registry.register(RememberPreferenceTool(memory_store))
    registry.register(RecallPreferencesTool(memory_store))
    registry.register(SearchMemoryTool(memory_store))
    registry.register(AddReminderTool(memory_store))
    registry.register(ListRemindersTool(memory_store))
    registry.register(CompleteReminderTool(memory_store))
