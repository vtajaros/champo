use crate::storage::build_safe_fts_query;
use crate::tools::registry::ToolRegistry;
use crate::tools::runner::{resolve_home_path, truncate_output};
use crate::tools::{arg_i64, arg_str, err_result, ok_result, Tool};
use async_trait::async_trait;
use champo_proto::{ChampoError, PermissionTier, ToolResult};
use rusqlite::{params, Connection};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

const MAX_CHUNK_CHARS: usize = 1200;
const SKIP_DIRS: &[&str] = &[".git", ".obsidian", "node_modules", ".venv"];

const RAG_SCHEMA: &[&str] = &[
    r#"
    CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY,
        mtime_ns INTEGER NOT NULL,
        size_bytes INTEGER NOT NULL
    )
    "#,
    r#"
    CREATE TABLE IF NOT EXISTS chunks (
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
        heading TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL
    )
    "#,
    r#"
    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
        heading,
        content,
        content='chunks',
        content_rowid='rowid'
    )
    "#,
    r#"
    CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks
    BEGIN
        INSERT INTO chunks_fts(rowid, heading, content)
        VALUES (NEW.rowid, NEW.heading, NEW.content);
    END
    "#,
    r#"
    CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks
    BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, heading, content)
        VALUES ('delete', OLD.rowid, OLD.heading, OLD.content);
    END
    "#,
    r#"
    CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks
    BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, heading, content)
        VALUES ('delete', OLD.rowid, OLD.heading, OLD.content);
        INSERT INTO chunks_fts(rowid, heading, content)
        VALUES (NEW.rowid, NEW.heading, NEW.content);
    END
    "#,
];

fn chunk_markdown(text: &str) -> Vec<(String, String)> {
    let mut sections: Vec<(String, Vec<String>)> = Vec::new();
    let mut current_heading = String::new();
    let mut current_lines: Vec<String> = Vec::new();

    for line in text.lines() {
        let trimmed = line.trim_start();
        if trimmed.starts_with('#') {
            let hashes = trimmed.chars().take_while(|&c| c == '#').count();
            if (1..=6).contains(&hashes) && trimmed[hashes..].starts_with(' ') {
                if !current_lines.is_empty() || !current_heading.is_empty() {
                    sections.push((current_heading, std::mem::take(&mut current_lines)));
                }
                current_heading = trimmed[hashes..].trim().trim_end_matches('#').trim().to_string();
                continue;
            }
        }
        current_lines.push(line.to_string());
    }
    if !current_lines.is_empty() || !current_heading.is_empty() {
        sections.push((current_heading, current_lines));
    }

    let mut chunks = Vec::new();
    for (heading, lines) in sections {
        let body = lines.join("\n").trim().to_string();
        if body.is_empty() {
            if !heading.is_empty() {
                chunks.push((heading.clone(), heading));
            }
            continue;
        }
        let mut remaining = body.as_str();
        while remaining.chars().count() > MAX_CHUNK_CHARS {
            let split_byte = remaining
                .char_indices()
                .nth(MAX_CHUNK_CHARS)
                .map(|(i, _)| i)
                .unwrap_or(remaining.len());
            let window = &remaining[..split_byte];
            let cut = window
                .rfind("\n\n")
                .or_else(|| window.rfind('\n'))
                .or_else(|| window.rfind(' '))
                .filter(|&pos| pos >= split_byte / 3)
                .unwrap_or(split_byte);
            let piece = remaining[..cut].trim();
            if !piece.is_empty() {
                chunks.push((heading.clone(), piece.to_string()));
            }
            remaining = remaining[cut..].trim();
        }
        if !remaining.is_empty() {
            chunks.push((heading, remaining.to_string()));
        }
    }
    chunks
}

fn walk_note_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(ft) = entry.file_type() else {
            continue;
        };
        if ft.is_symlink() {
            continue;
        }
        let path = entry.path();
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if ft.is_dir() {
            if !SKIP_DIRS.contains(&name_str.as_ref()) {
                walk_note_files(&path, out);
            }
        } else if ft.is_file() {
            if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
                if matches!(ext.to_ascii_lowercase().as_str(), "md" | "txt") {
                    out.push(path);
                }
            }
        }
    }
}

#[derive(Clone)]
pub struct LocalKnowledgeIndex {
    conn: Arc<Mutex<Connection>>,
}

impl LocalKnowledgeIndex {
    pub fn open(db_path: impl AsRef<Path>) -> Result<Self, ChampoError> {
        let db_path = db_path.as_ref();
        if let Some(parent) = db_path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let conn = Connection::open(db_path)
            .map_err(|e| ChampoError::unknown(format!("Failed to open knowledge.db: {e}")))?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;
             PRAGMA foreign_keys=ON;
             PRAGMA synchronous=NORMAL;
             PRAGMA busy_timeout=5000;",
        )
        .map_err(|e| ChampoError::unknown(format!("knowledge.db pragma error: {e}")))?;
        for stmt in RAG_SCHEMA {
            conn.execute_batch(stmt)
                .map_err(|e| ChampoError::unknown(format!("knowledge.db schema error: {e}")))?;
        }
        if db_path.exists() {
            let _ = fs::set_permissions(db_path, fs::Permissions::from_mode(0o600));
        }
        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
        })
    }

    pub async fn sync_dirs(&self, dirs: Vec<PathBuf>) -> Result<usize, ChampoError> {
        let conn_arc = Arc::clone(&self.conn);
        tokio::task::spawn_blocking(move || {
            let mut discovered = Vec::new();
            for d in &dirs {
                if d.is_dir() {
                    walk_note_files(d, &mut discovered);
                }
            }
            let conn = conn_arc.lock().unwrap_or_else(|e| e.into_inner());
            let mut existing: HashMap<String, (i64, i64)> = HashMap::new();
            {
                let mut stmt = conn
                    .prepare("SELECT path, mtime_ns, size_bytes FROM files")
                    .map_err(|e| ChampoError::unknown(e.to_string()))?;
                let rows = stmt
                    .query_map([], |r| {
                        Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, i64>(2)?))
                    })
                    .map_err(|e| ChampoError::unknown(e.to_string()))?;
                for r in rows.flatten() {
                    existing.insert(r.0, (r.1, r.2));
                }
            }

            let mut seen = HashSet::new();
            let mut indexed = 0usize;
            let tx = conn
                .unchecked_transaction()
                .map_err(|e| ChampoError::unknown(e.to_string()))?;
            for path in discovered {
                let p_str = path.to_string_lossy().into_owned();
                seen.insert(p_str.clone());
                let Ok(meta) = fs::metadata(&path) else {
                    continue;
                };
                let mtime_ns = meta
                    .mtime()
                    .saturating_mul(1_000_000_000)
                    .saturating_add(meta.mtime_nsec());
                let size_bytes = meta.size() as i64;
                if existing.get(&p_str) == Some(&(mtime_ns, size_bytes)) {
                    continue;
                }
                let Ok(text) = fs::read_to_string(&path) else {
                    continue;
                };
                let chunks = chunk_markdown(&text);
                let _ = tx.execute("DELETE FROM files WHERE path = ?1", params![p_str]);
                let _ = tx.execute(
                    "INSERT INTO files (path, mtime_ns, size_bytes) VALUES (?1, ?2, ?3)",
                    params![p_str, mtime_ns, size_bytes],
                );
                for (heading, content) in chunks {
                    let _ = tx.execute(
                        "INSERT INTO chunks (path, heading, content) VALUES (?1, ?2, ?3)",
                        params![p_str, heading, content],
                    );
                }
                indexed += 1;
            }

            for old_path in existing.keys() {
                if !seen.contains(old_path) {
                    let _ = tx.execute("DELETE FROM files WHERE path = ?1", params![old_path]);
                }
            }
            tx.commit().map_err(|e| ChampoError::unknown(e.to_string()))?;
            Ok(indexed)
        })
        .await
        .map_err(|e| ChampoError::unknown(format!("RAG sync join error: {e}")))?
    }

    pub async fn search(
        &self,
        query: &str,
        limit: usize,
    ) -> Result<Vec<(String, String, String)>, ChampoError> {
        let Some(fts) = build_safe_fts_query(query) else {
            return Ok(Vec::new());
        };
        let conn_arc = Arc::clone(&self.conn);
        let lim = limit.max(1) as i64;
        tokio::task::spawn_blocking(move || {
            let conn = conn_arc.lock().unwrap_or_else(|e| e.into_inner());
            let mut stmt = conn
                .prepare(
                    "SELECT c.path, c.heading, c.content
                     FROM chunks_fts f
                     JOIN chunks c ON c.rowid = f.rowid
                     WHERE chunks_fts MATCH ?1
                     ORDER BY bm25(chunks_fts)
                     LIMIT ?2",
                )
                .map_err(|e| ChampoError::unknown(e.to_string()))?;
            let rows = stmt
                .query_map(params![fts, lim], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                })
                .map_err(|e| ChampoError::unknown(e.to_string()))?;
            Ok(rows.flatten().collect())
        })
        .await
        .map_err(|e| ChampoError::unknown(e.to_string()))?
    }
}

pub fn register_rag_tools(
    registry: &ToolRegistry,
    index: LocalKnowledgeIndex,
    knowledge_dirs: Vec<PathBuf>,
) {
    registry.register(Arc::new(SearchNotesTool {
        index,
        knowledge_dirs: knowledge_dirs.clone(),
    }));
    registry.register(Arc::new(ReadNoteTool { knowledge_dirs }));
}

struct SearchNotesTool {
    index: LocalKnowledgeIndex,
    knowledge_dirs: Vec<PathBuf>,
}

#[async_trait]
impl Tool for SearchNotesTool {
    fn name(&self) -> &str {
        "search_notes"
    }
    fn description(&self) -> &str {
        "Search local Markdown/Obsidian notes using the SQLite FTS5 knowledge index."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords for local notes."},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20}
            },
            "required": ["query"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(query) = arg_str(args, "query").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'query' argument.");
        };
        let limit = arg_i64(args, "limit").unwrap_or(5).clamp(1, 20) as usize;
        let _ = self.index.sync_dirs(self.knowledge_dirs.clone()).await;
        match self.index.search(query, limit).await {
            Ok(hits) if hits.is_empty() => {
                ok_result(self.name(), format!("No local notes matched '{query}'."))
            }
            Ok(hits) => {
                let formatted: Vec<String> = hits
                    .into_iter()
                    .map(|(path, heading, content)| {
                        let hdr = if heading.is_empty() {
                            path
                        } else {
                            format!("{path} § {heading}")
                        };
                        format!("### {hdr}\n{}", truncate_output(&content, 600))
                    })
                    .collect();
                ok_result(self.name(), truncate_output(&formatted.join("\n\n"), 4000))
            }
            Err(e) => err_result(self.name(), format!("Note search failed: {e}")),
        }
    }
}

struct ReadNoteTool {
    knowledge_dirs: Vec<PathBuf>,
}

#[async_trait]
impl Tool for ReadNoteTool {
    fn name(&self) -> &str {
        "read_note"
    }
    fn description(&self) -> &str {
        "Read the contents of a Markdown/text note inside the user's local knowledge directories."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the note file (absolute or relative to knowledge dir)."},
                "max_chars": {"type": "integer", "default": 4000, "minimum": 200, "maximum": 16000}
            },
            "required": ["path"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        const MAX_NOTE_READ_BYTES: u64 = 128 * 1024;
        let Some(raw) = arg_str(args, "path").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'path' argument.");
        };
        let max_chars = arg_i64(args, "max_chars").unwrap_or(4000).clamp(200, 16000) as usize;
        let canonical_dirs: Vec<PathBuf> = self
            .knowledge_dirs
            .iter()
            .filter_map(|d| fs::canonicalize(d).ok())
            .collect();

        let is_allowed_note = |p: &Path| -> bool {
            let ext_ok = p
                .extension()
                .and_then(|e| e.to_str())
                .map(|e| e.eq_ignore_ascii_case("md") || e.eq_ignore_ascii_case("txt"))
                .unwrap_or(false);
            ext_ok && p.is_file() && canonical_dirs.iter().any(|d| p.starts_with(d))
        };

        let mut resolved: Option<PathBuf> = None;
        if let Ok(p) = resolve_home_path(raw, None) {
            if let Ok(canon) = fs::canonicalize(&p) {
                if is_allowed_note(&canon) {
                    resolved = Some(canon);
                }
            }
        }
        if resolved.is_none() && !Path::new(raw).is_absolute() {
            for dir in &canonical_dirs {
                let cand = dir.join(raw);
                if let Ok(canon) = fs::canonicalize(&cand) {
                    if is_allowed_note(&canon) {
                        resolved = Some(canon);
                        break;
                    }
                }
            }
        }
        let Some(resolved) = resolved else {
            return err_result(
                self.name(),
                format!("Note not found inside allowed knowledge directories (.md/.txt only): '{raw}'."),
            );
        };

        use tokio::io::AsyncReadExt;
        match tokio::fs::File::open(&resolved).await {
            Ok(file) => {
                let mut buf = Vec::new();
                if let Err(e) = file.take(MAX_NOTE_READ_BYTES).read_to_end(&mut buf).await {
                    return err_result(self.name(), format!("Failed to read note: {e}"));
                }
                let text = String::from_utf8_lossy(&buf);
                ok_result(self.name(), truncate_output(&text, max_chars))
            }
            Err(e) => err_result(self.name(), format!("Failed to read note: {e}")),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn read_note_blocks_traversal_and_non_note_extensions() {
        let tmp = tempfile::tempdir().unwrap();
        let notes_dir = tmp.path().join("notes");
        fs::create_dir_all(&notes_dir).unwrap();
        fs::write(notes_dir.join("ok.md"), "# Hello Note").unwrap();
        fs::write(notes_dir.join("secret.env"), "API_KEY=secret").unwrap();

        let tool = ReadNoteTool {
            knowledge_dirs: vec![notes_dir.clone()],
        };

        // Allowed .md inside knowledge_dir
        let mut args = Map::new();
        args.insert("path".into(), json!("ok.md"));
        let res = tool.execute(&args).await;
        assert!(res.ok, "expected ok.md to succeed: {}", res.content);
        assert!(res.content.contains("Hello Note"));

        // Reject absolute /etc/passwd traversal
        let mut args_etc = Map::new();
        args_etc.insert("path".into(), json!("/etc/passwd"));
        assert!(!tool.execute(&args_etc).await.ok);

        // Reject relative .. traversal
        let mut args_rel = Map::new();
        args_rel.insert("path".into(), json!("../../../../etc/passwd"));
        assert!(!tool.execute(&args_rel).await.ok);

        // Reject non-.md/.txt inside knowledge_dir
        let mut args_env = Map::new();
        args_env.insert("path".into(), json!("secret.env"));
        assert!(!tool.execute(&args_env).await.ok);
    }
}
