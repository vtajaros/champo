"""Local RAG / Obsidian vault SQLite+FTS5 index and Tier-0 note tools."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, field_validator

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.registry import ToolRegistry

_SKIP_DIRS: frozenset[str] = frozenset({".git", ".obsidian", "node_modules", ".venv"})
_ALLOWED_SUFFIXES: frozenset[str] = frozenset({".md", ".txt"})
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_FTS_TOKEN_RE = re.compile(r"\w+", flags=re.UNICODE)
_MAX_CHUNK_CHARS = 1200

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY,
        mtime_ns INTEGER NOT NULL,
        size_bytes INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chunks (
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
        heading TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
        heading,
        content,
        content='chunks',
        content_rowid='rowid'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks
    BEGIN
        INSERT INTO chunks_fts(rowid, heading, content)
        VALUES (NEW.rowid, NEW.heading, NEW.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks
    BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, heading, content)
        VALUES ('delete', OLD.rowid, OLD.heading, OLD.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks
    BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, heading, content)
        VALUES ('delete', OLD.rowid, OLD.heading, OLD.content);
        INSERT INTO chunks_fts(rowid, heading, content)
        VALUES (NEW.rowid, NEW.heading, NEW.content);
    END
    """,
)


def _default_knowledge_db_path() -> Path:
    return Path.home() / ".local" / "share" / "champo" / "knowledge.db"


def _extract_fts_tokens(query: str) -> list[str]:
    return [f'"{tok.replace(chr(34), chr(34) * 2)}"' for tok in _FTS_TOKEN_RE.findall(query)]


def _split_oversized_text(text: str, max_chars: int) -> list[str]:
    """Split a long block of text into pieces of at most ``max_chars`` characters."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        split_at = window.rfind("\n\n")
        if split_at < max_chars // 3:
            split_at = window.rfind("\n")
        if split_at < max_chars // 3:
            split_at = window.rfind(" ")
        if split_at < max_chars // 3:
            split_at = max_chars
        part = remaining[:split_at].strip()
        if part:
            chunks.append(part)
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _chunk_markdown(text: str, max_chars: int = _MAX_CHUNK_CHARS) -> list[tuple[str, str]]:
    """Split Markdown or plain text by ``#`` headings into bounded ``(heading, content)`` chunks."""
    sections: list[tuple[str, list[str]]] = []
    current_heading = ""
    current_lines: list[str] = []

    for line in text.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            if current_lines or current_heading:
                sections.append((current_heading, current_lines))
            current_heading = match.group(1).strip()
            current_lines = []
        else:
            current_lines.append(line)

    if current_lines or current_heading:
        sections.append((current_heading, current_lines))

    chunks: list[tuple[str, str]] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            if heading:
                chunks.append((heading, heading))
            continue
        for piece in _split_oversized_text(body, max_chars=max_chars):
            chunks.append((heading, piece))
    return chunks


def _scan_roots(roots: Sequence[Path]) -> dict[str, tuple[int, int]]:
    """Synchronously walk existing roots for ``.md`` and ``.txt`` files."""
    found: dict[str, tuple[int, int]] = {}
    for root in roots:
        resolved_root = root.expanduser()
        if not resolved_root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(resolved_root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            base = Path(dirpath)
            for fname in filenames:
                fpath = base / fname
                if fpath.suffix.lower() not in _ALLOWED_SUFFIXES:
                    continue
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                found[str(fpath)] = (st.st_mtime_ns, st.st_size)
    return found


def _read_text_file(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


class LocalKnowledgeIndex:
    """SQLite + FTS5 incremental knowledge index for Markdown and text vaults."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = (db_path or _default_knowledge_db_path()).expanduser()
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def db_path(self) -> Path:
        return self._db_path

    async def initialize(self) -> None:
        """Open SQLite DB in WAL mode, ensure schema & triggers, and set 0600 permissions."""
        async with self._lock:
            await self._ensure_connection_locked()

    async def _ensure_connection_locked(self) -> aiosqlite.Connection:
        if self._conn is not None:
            return self._conn

        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self._db_path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        for stmt in _SCHEMA_STATEMENTS:
            await conn.execute(stmt)
        await conn.commit()

        if self._db_path.exists():
            os.chmod(self._db_path, 0o600)

        self._conn = conn
        return conn

    async def sync(self, roots: Sequence[Path]) -> int:
        """Incrementally index new/modified notes and prune deleted files under ``roots``."""
        scanned = await asyncio.to_thread(_scan_roots, list(roots))

        async with self._lock:
            conn = await self._ensure_connection_locked()
            cursor = await conn.execute("SELECT path, mtime_ns, size_bytes FROM files")
            rows = await cursor.fetchall()
            await cursor.close()

            existing: dict[str, tuple[int, int]] = {
                str(r["path"]): (int(r["mtime_ns"]), int(r["size_bytes"])) for r in rows
            }

            deleted = [p for p in existing if p not in scanned]
            for path_str in deleted:
                await conn.execute("DELETE FROM files WHERE path = ?", (path_str,))

            changed = [
                (path_str, meta)
                for path_str, meta in scanned.items()
                if existing.get(path_str) != meta
            ]

            indexed_count = 0
            for path_str, (mtime_ns, size_bytes) in changed:
                try:
                    raw_text = await asyncio.to_thread(_read_text_file, Path(path_str))
                except OSError:
                    continue
                chunks = _chunk_markdown(raw_text)
                await conn.execute("DELETE FROM files WHERE path = ?", (path_str,))
                await conn.execute(
                    "INSERT INTO files(path, mtime_ns, size_bytes) VALUES (?, ?, ?)",
                    (path_str, mtime_ns, size_bytes),
                )
                if chunks:
                    await conn.executemany(
                        "INSERT INTO chunks(path, heading, content) VALUES (?, ?, ?)",
                        [(path_str, heading, content) for heading, content in chunks],
                    )
                indexed_count += 1

            if deleted or indexed_count:
                await conn.commit()
            return indexed_count

    async def search(self, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        """Run a punctuation-safe FTS5 BM25 search returning path, heading, and excerpt."""
        tokens = _extract_fts_tokens(query)
        if not tokens:
            return []

        clamped_limit = max(1, min(limit, 50))
        sql = """
            SELECT c.path, c.heading, c.content
            FROM chunks_fts
            JOIN chunks c ON c.rowid = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
            ORDER BY bm25(chunks_fts)
            LIMIT ?
        """

        async with self._lock:
            conn = await self._ensure_connection_locked()
            and_expr = " ".join(tokens)
            cursor = await conn.execute(sql, (and_expr, clamped_limit))
            rows = list(await cursor.fetchall())
            await cursor.close()

            if not rows and len(tokens) > 1:
                or_expr = " OR ".join(tokens)
                cursor = await conn.execute(sql, (or_expr, clamped_limit))
                rows = list(await cursor.fetchall())
                await cursor.close()

        return [
            {
                "path": str(row["path"]),
                "heading": str(row["heading"]),
                "excerpt": str(row["content"]),
            }
            for row in rows
        ]

    async def close(self) -> None:
        """Close the underlying SQLite connection."""
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None


class SearchNotesArgs(BaseModel):
    """Arguments for searching local Markdown and text notes."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        min_length=1,
        max_length=300,
        description="Keywords or topic to search across local Obsidian/Markdown notes.",
    )
    limit: int = Field(
        default=6,
        ge=1,
        le=15,
        description="Maximum number of ranked note excerpts to return (1-15).",
    )

    @field_validator("query")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Search query must not be empty.")
        return cleaned


class ReadNoteArgs(BaseModel):
    """Arguments for reading a local Markdown or text note."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        min_length=1,
        max_length=1000,
        description="Path to the .md or .txt note file to read.",
    )
    max_chars: int = Field(
        default=6000,
        ge=200,
        le=12000,
        description="Maximum number of characters to return (200-12000).",
    )

    @field_validator("path")
    @classmethod
    def _strip_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Note path must not be empty.")
        return cleaned


class SearchNotesTool(BaseTool):
    """Incrementally sync and search local Markdown/Obsidian notes via FTS5 BM25."""

    name = "search_notes"
    description = (
        "Search local Obsidian vault and Markdown/text notes using full-text BM25 ranking. "
        "Returns matching file paths, section headings, and excerpts."
    )
    tier = PermissionTier.READ_ONLY
    args_model = SearchNotesArgs

    def __init__(self, index: LocalKnowledgeIndex, roots: Sequence[Path]) -> None:
        self._index = index
        self._roots = tuple(roots)

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, SearchNotesArgs) else SearchNotesArgs.model_validate(args)
        )
        await self._index.sync(self._roots)
        hits = await self._index.search(parsed.query, limit=parsed.limit)
        if not hits:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=True,
                content=f"No notes matched '{parsed.query}'.",
                metadata={"query": parsed.query, "hits": []},
            )

        lines: list[str] = []
        for idx, hit in enumerate(hits, start=1):
            heading = f" :: {hit['heading']}" if hit["heading"] else ""
            lines.append(f"{idx}. {hit['path']}{heading}\n{hit['excerpt']}")

        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Found {len(hits)} matching note excerpt(s):\n\n" + "\n\n".join(lines),
            metadata={"query": parsed.query, "hits": hits},
        )


class ReadNoteTool(BaseTool):
    """Safely read a local ``.md`` or ``.txt`` note file."""

    name = "read_note"
    description = "Read the contents of a local Markdown (.md) or text (.txt) note safely."
    tier = PermissionTier.READ_ONLY
    args_model = ReadNoteArgs

    def __init__(self, roots: Sequence[Path] = ()) -> None:
        self._roots = tuple(roots)

    def _resolve_note_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path).expanduser()
        if candidate.is_absolute():
            return candidate
        for root in self._roots:
            joined = root.expanduser() / candidate
            if joined.is_file():
                return joined
        return candidate

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = args if isinstance(args, ReadNoteArgs) else ReadNoteArgs.model_validate(args)
        target = self._resolve_note_path(parsed.path)

        if target.suffix.lower() not in _ALLOWED_SUFFIXES:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=(
                    f"Refused to read '{target}': only .md and .txt note files are allowed."
                ),
                metadata={"path": str(target)},
            )

        if not target.is_file():
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Note not found: '{target}'.",
                metadata={"path": str(target)},
            )

        try:
            text = await asyncio.to_thread(_read_text_file, target)
        except OSError as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to read note '{target}': {exc}",
                metadata={"path": str(target)},
            )

        truncated = len(text) > parsed.max_chars
        body = text[: parsed.max_chars]
        if truncated:
            body += f"\n\n[Truncated at {parsed.max_chars} chars of {len(text)} total]"

        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=body,
            metadata={"path": str(target), "truncated": truncated, "total_chars": len(text)},
        )


def register_rag_tools(
    registry: ToolRegistry,
    index: LocalKnowledgeIndex,
    roots: Sequence[Path],
) -> None:
    """Register Tier-0 local RAG / Obsidian vault tools on the given ToolRegistry."""
    registry.register(SearchNotesTool(index=index, roots=roots))
    registry.register(ReadNoteTool(roots=roots))
