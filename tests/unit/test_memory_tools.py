"""Unit tests for Phase 4 persistent memory tools and Gemini schema compatibility."""

from __future__ import annotations

from pathlib import Path

from google.genai import types

from champo.core.models import Message, PermissionTier, Role, ToolCall
from champo.providers.gemini_provider import sanitize_schema_for_gemini
from champo.storage.sqlite_store import SqliteMemoryStore
from champo.tools.memory_tools import register_memory_tools
from champo.tools.registry import ToolRegistry


async def _make_store_and_registry(tmp_path: Path) -> tuple[SqliteMemoryStore, ToolRegistry]:
    store = SqliteMemoryStore(db_path=tmp_path / "champo.db")
    await store.initialize()
    registry = ToolRegistry()
    register_memory_tools(registry, store)
    return store, registry


async def test_all_memory_tools_registered_with_correct_tiers_and_gemini_schemas(
    tmp_path: Path,
) -> None:
    store, registry = await _make_store_and_registry(tmp_path)
    try:
        expected_tiers = {
            "remember_preference": PermissionTier.REVERSIBLE,
            "recall_preferences": PermissionTier.READ_ONLY,
            "search_memory": PermissionTier.READ_ONLY,
            "add_reminder": PermissionTier.REVERSIBLE,
            "list_reminders": PermissionTier.READ_ONLY,
            "complete_reminder": PermissionTier.REVERSIBLE,
        }
        for name, tier in expected_tiers.items():
            tool = registry.get(name)
            assert tool is not None, f"Tool '{name}' was not registered"
            assert tool.tier is tier

            defn = tool.to_definition()
            sanitized = sanitize_schema_for_gemini(defn.parameters_schema)
            parsed = types.Schema.model_validate(sanitized)
            assert parsed.type == types.Type.OBJECT
    finally:
        await store.close()


async def test_remember_and_recall_preferences_tools(tmp_path: Path) -> None:
    store, registry = await _make_store_and_registry(tmp_path)
    try:
        empty_res = await registry.execute_call(
            ToolCall(id="c1", name="recall_preferences", arguments={})
        )
        assert empty_res.ok is True
        assert empty_res.metadata["preferences"] == {}

        save_res = await registry.execute_call(
            ToolCall(
                id="c2",
                name="remember_preference",
                arguments={"key": "shell", "value": "fish"},
            )
        )
        assert save_res.ok is True
        assert await store.get_preference("shell") == "fish"

        recall_res = await registry.execute_call(
            ToolCall(id="c3", name="recall_preferences", arguments={})
        )
        assert recall_res.ok is True
        assert recall_res.metadata["preferences"] == {"shell": "fish"}
        assert "shell" in recall_res.content
        assert "fish" in recall_res.content
    finally:
        await store.close()


async def test_search_memory_tool(tmp_path: Path) -> None:
    store, registry = await _make_store_and_registry(tmp_path)
    try:
        sess = await store.get_or_create_active()
        await store.append_message(
            sess.id,
            Message(
                id="m1",
                session_id=sess.id,
                role=Role.USER,
                content="My Wayland compositor is Hyprland with Quickshell.",
                created_at_ms=1000,
            ),
        )
        await store.reset_session()

        res = await registry.execute_call(
            ToolCall(id="c1", name="search_memory", arguments={"query": "Hyprland", "limit": 5})
        )
        assert res.ok is True
        assert "Hyprland" in res.content
        assert len(res.metadata["hits"]) == 1

        miss = await registry.execute_call(
            ToolCall(id="c2", name="search_memory", arguments={"query": "nonexistent_term_xyz"})
        )
        assert miss.ok is True
        assert miss.metadata["hits"] == []
    finally:
        await store.close()


async def test_reminder_tools_lifecycle(tmp_path: Path) -> None:
    store, registry = await _make_store_and_registry(tmp_path)
    try:
        add1 = await registry.execute_call(
            ToolCall(
                id="c1",
                name="add_reminder",
                arguments={
                    "text": "Renew Arch mirrorlist",
                    "due_iso": "2026-12-20T10:00:00Z",
                },
            )
        )
        assert add1.ok is True
        rem1_id = add1.metadata["reminder"]["id"]
        assert add1.metadata["reminder"]["due_at_ms"] is not None

        add2 = await registry.execute_call(
            ToolCall(
                id="c2",
                name="add_reminder",
                arguments={"text": "Clean espresso grinder"},
            )
        )
        assert add2.ok is True
        rem2_id = add2.metadata["reminder"]["id"]

        bad_due = await registry.execute_call(
            ToolCall(
                id="c_bad",
                name="add_reminder",
                arguments={"text": "Invalid date", "due_iso": "not-a-date"},
            )
        )
        assert bad_due.ok is False

        pending = await registry.execute_call(
            ToolCall(id="c3", name="list_reminders", arguments={"status": "pending"})
        )
        assert pending.ok is True
        assert [r["id"] for r in pending.metadata["reminders"]] == [rem1_id, rem2_id]

        comp = await registry.execute_call(
            ToolCall(id="c4", name="complete_reminder", arguments={"reminder_id": rem1_id})
        )
        assert comp.ok is True
        assert comp.metadata["reminder"]["status"] == "completed"

        missing_comp = await registry.execute_call(
            ToolCall(
                id="c5",
                name="complete_reminder",
                arguments={"reminder_id": "rem_does_not_exist"},
            )
        )
        assert missing_comp.ok is False

        completed_list = await registry.execute_call(
            ToolCall(id="c6", name="list_reminders", arguments={"status": "completed"})
        )
        assert completed_list.ok is True
        assert [r["id"] for r in completed_list.metadata["reminders"]] == [rem1_id]

        all_list = await registry.execute_call(
            ToolCall(id="c7", name="list_reminders", arguments={"status": "all"})
        )
        assert all_list.ok is True
        assert len(all_list.metadata["reminders"]) == 2
    finally:
        await store.close()
