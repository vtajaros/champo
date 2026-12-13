"""Unit tests for LocalKnowledgeIndex and RAG / Obsidian vault tools."""

from __future__ import annotations

import os
from pathlib import Path

from google.genai import types

from champo.core.models import PermissionTier, ToolCall
from champo.providers.gemini_provider import sanitize_schema_for_gemini
from champo.tools.rag_tools import (
    LocalKnowledgeIndex,
    ReadNoteTool,
    SearchNotesTool,
    register_rag_tools,
)
from champo.tools.registry import ToolRegistry


async def test_knowledge_index_incremental_sync_modify_and_delete(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".obsidian").mkdir()
    (vault / ".git").mkdir()
    (vault / "node_modules").mkdir()
    (vault / ".venv").mkdir()

    # Ignored directories and non-note files should never be indexed
    (vault / ".obsidian" / "workspace.md").write_text(
        "# Ignored\nSecret obsidian state",
        encoding="utf-8",
    )
    (vault / ".git" / "COMMIT_EDITMSG.txt").write_text("ignored commit", encoding="utf-8")
    (vault / "node_modules" / "readme.md").write_text("ignored node module", encoding="utf-8")
    (vault / ".venv" / "notes.txt").write_text("ignored venv", encoding="utf-8")
    (vault / "image.png").write_bytes(b"\x89PNG\r\n")

    note_a = vault / "hyprland.md"
    note_a.write_text(
        "# Hyprland Setup\nUse Super+Shift+C to toggle Champo.\n\n"
        "## Waybar\nStatus pills live in Quickshell.\n",
        encoding="utf-8",
    )
    note_b = vault / "scratch.txt"
    note_b.write_text("Arch Linux pacman tips and systemd user units.", encoding="utf-8")

    db_path = tmp_path / "knowledge.db"
    index = LocalKnowledgeIndex(db_path=db_path)
    try:
        indexed_first = await index.sync([vault])
        assert indexed_first == 2
        assert (db_path.stat().st_mode & 0o777) == 0o600

        # Second sync with no changes must skip all files
        indexed_second = await index.sync([vault])
        assert indexed_second == 0

        # Ignored files must not show up in search
        assert await index.search("Secret obsidian state") == []
        assert await index.search("ignored node module") == []

        # Search finds heading and excerpt
        hits = await index.search("Super+Shift+C Quickshell")
        assert len(hits) >= 1
        assert hits[0]["path"] == str(note_a)
        assert "excerpt" in hits[0]

        # Modify note_a (ensure mtime_ns/size changes) -> only note_a re-indexed
        note_a.write_text(
            "# Hyprland Setup\nUpdated binding for Champo drawer with Wayland layer-shell.\n",
            encoding="utf-8",
        )
        stat = note_a.stat()
        os.utime(note_a, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        indexed_third = await index.sync([vault])
        assert indexed_third == 1

        hits_updated = await index.search("layer-shell")
        assert len(hits_updated) == 1
        assert hits_updated[0]["heading"] == "Hyprland Setup"

        # Delete note_b -> removed from index
        note_b.unlink()
        await index.sync([vault])
        assert await index.search("pacman tips") == []
    finally:
        await index.close()


async def test_knowledge_index_punctuation_safe_bm25_search_and_chunking(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    long_section = " ".join(f"token{i}" for i in range(400))
    note = vault / "architecture.md"
    note.write_text(
        f"# Overview\nChampo uses NDJSON-v1 over Unix sockets.\n\n## Deep Dive\n{long_section}\n",
        encoding="utf-8",
    )

    index = LocalKnowledgeIndex(db_path=tmp_path / "knowledge.db")
    try:
        await index.sync([vault])

        # Punctuation / FTS5 operators should not raise syntax errors
        hits = await index.search('NDJSON-v1 (Unix): "sockets" OR NOT *')
        assert len(hits) >= 1
        assert hits[0]["heading"] == "Overview"
        assert "NDJSON-v1" in hits[0]["excerpt"]

        # Pure punctuation query returns empty cleanly
        assert await index.search("!!! --- ???") == []

        # Long section chunked cleanly without exceeding ~1200 chars per chunk
        deep_hits = await index.search("token399")
        assert len(deep_hits) == 1
        assert deep_hits[0]["heading"] == "Deep Dive"
        assert len(deep_hits[0]["excerpt"]) <= 1250
    finally:
        await index.close()


async def test_rag_tools_search_read_and_gemini_schema(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "recipes.md"
    note.write_text("# Coffee\nPour-over ratio is 1:16 at 93C.\n", encoding="utf-8")
    secret_file = tmp_path / "secrets.env"
    secret_file.write_text("API_KEY=do-not-read", encoding="utf-8")

    index = LocalKnowledgeIndex(db_path=tmp_path / "knowledge.db")
    registry = ToolRegistry()
    register_rag_tools(registry, index, [vault])

    try:
        search_tool = registry.get("search_notes")
        read_tool = registry.get("read_note")
        assert isinstance(search_tool, SearchNotesTool)
        assert isinstance(read_tool, ReadNoteTool)
        assert search_tool.tier is PermissionTier.READ_ONLY
        assert read_tool.tier is PermissionTier.READ_ONLY

        # Verify Gemini schema compatibility for both tools
        for tool in (search_tool, read_tool):
            defn = tool.to_definition()
            sanitized = sanitize_schema_for_gemini(defn.parameters_schema)
            parsed = types.Schema.model_validate(sanitized)
            assert parsed.type == types.Type.OBJECT

        # Execute search_notes (triggers incremental sync)
        search_res = await registry.execute_call(
            ToolCall(id="c1", name="search_notes", arguments={"query": "Pour-over 93C", "limit": 5})
        )
        assert search_res.ok is True
        assert "recipes.md" in search_res.content
        assert "Coffee" in search_res.content

        # Execute read_note on valid .md note
        read_res = await registry.execute_call(
            ToolCall(id="c2", name="read_note", arguments={"path": str(note), "max_chars": 500})
        )
        assert read_res.ok is True
        assert "1:16 at 93C" in read_res.content

        # Execute read_note on non-.md/.txt file must be rejected safely
        denied_res = await registry.execute_call(
            ToolCall(id="c3", name="read_note", arguments={"path": str(secret_file)})
        )
        assert denied_res.ok is False
        assert "API_KEY" not in denied_res.content
    finally:
        await index.close()


def test_build_runtime_wires_ollama_and_rag_tools(tmp_path: Path) -> None:
    from champo.__main__ import build_runtime
    from champo.config import ChampoConfig

    cfg = ChampoConfig(
        socket_path=tmp_path / "champo.sock",
        db_path=tmp_path / "champo.db",
        knowledge_db_path=tmp_path / "knowledge.db",
        knowledge_dirs=[tmp_path],
        default_provider="ollama",
        default_ollama_model="llama3.2:3b",
    )
    orchestrator, _, provider_manager = build_runtime(cfg)
    assert "ollama" in provider_manager.providers
    assert provider_manager.active_provider == "ollama"
    assert provider_manager.active_model == "llama3.2:3b"
    assert orchestrator.tool_registry.get("search_notes") is not None
    assert orchestrator.tool_registry.get("read_note") is not None

