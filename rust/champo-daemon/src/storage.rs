use champo_proto::{
    now_ms, ChampoError, ErrorCode, Message, Role, Session, SessionListItem, ToolCall, ToolResult,
};
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use uuid::Uuid;

const MAX_TITLE_CHARS: usize = 80;

const SCHEMA_STATEMENTS: &[&str] = &[
    r#"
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
    "#,
    r#"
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
    "#,
    r#"
    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        content,
        content='messages',
        content_rowid='rowid'
    )
    "#,
    r#"
    CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages
    WHEN NEW.role IN ('user', 'assistant')
    BEGIN
        INSERT INTO messages_fts(rowid, content) VALUES (NEW.rowid, NEW.content);
    END
    "#,
    r#"
    CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages
    WHEN OLD.role IN ('user', 'assistant')
    BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
        VALUES ('delete', OLD.rowid, OLD.content);
    END
    "#,
    r#"
    CREATE TABLE IF NOT EXISTS preferences (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    "#,
    r#"
    CREATE TABLE IF NOT EXISTS reminders (
        id TEXT PRIMARY KEY,
        text TEXT NOT NULL,
        due_at_ms INTEGER,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at_ms INTEGER NOT NULL,
        completed_at_ms INTEGER
    )
    "#,
];

/// Persisted user reminder / task item.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ReminderRecord {
    pub id: String,
    pub text: String,
    pub due_at_ms: Option<i64>,
    pub status: String,
    pub created_at_ms: i64,
    pub completed_at_ms: Option<i64>,
}

/// Single FTS5 conversation history search match.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MemorySearchHit {
    pub session_id: String,
    pub message_id: String,
    pub seq: i64,
    pub role: Role,
    pub content: String,
    pub created_at_ms: i64,
}

fn new_id(prefix: &str) -> String {
    let hex = Uuid::new_v4().simple().to_string();
    format!("{prefix}_{}", &hex[..12])
}

/// Convert raw user query text into a syntax-safe FTS5 quoted-token MATCH expression.
pub fn build_safe_fts_query(query: &str) -> Option<String> {
    let mut tokens = Vec::new();
    let mut current = String::new();
    for ch in query.chars() {
        if ch.is_alphanumeric() || ch == '_' {
            current.push(ch);
        } else if !current.is_empty() {
            tokens.push(std::mem::take(&mut current));
        }
    }
    if !current.is_empty() {
        tokens.push(current);
    }
    if tokens.is_empty() {
        return None;
    }
    let escaped: Vec<String> = tokens
        .into_iter()
        .map(|tok| format!("\"{}\"", tok.replace('"', "\"\"")))
        .collect();
    Some(escaped.join(" "))
}

/// Create a concise single-line session title from the first user message.
pub fn derive_session_title(content: &str) -> String {
    let collapsed: String = content.split_whitespace().collect::<Vec<_>>().join(" ");
    let char_count = collapsed.chars().count();
    if char_count <= MAX_TITLE_CHARS {
        return collapsed;
    }
    let truncated: String = collapsed.chars().take(MAX_TITLE_CHARS - 1).collect();
    format!("{}…", truncated.trim_end())
}

fn row_to_session(row: &Row<'_>) -> rusqlite::Result<Session> {
    Ok(Session {
        id: row.get("id")?,
        provider_scope: row.get("provider_scope")?,
        summary: row.get::<_, Option<String>>("summary")?.unwrap_or_default(),
        summary_through_seq: row.get::<_, Option<i64>>("summary_through_seq")?.unwrap_or(0),
        created_at_ms: row.get("created_at_ms")?,
        updated_at_ms: row.get("updated_at_ms")?,
    })
}

fn row_to_message(row: &Row<'_>) -> rusqlite::Result<Message> {
    let role_str: String = row.get("role")?;
    let role = Role::from_db(&role_str).unwrap_or(Role::User);

    let tool_calls_str: String = row.get("tool_calls_json")?;
    let tool_calls: Vec<ToolCall> = serde_json::from_str(&tool_calls_str).unwrap_or_default();

    let tool_result_str: Option<String> = row.get("tool_result_json")?;
    let tool_result: Option<ToolResult> = tool_result_str
        .as_deref()
        .and_then(|s| serde_json::from_str(s).ok());

    let attachments_str: String = row.get("attachments_json")?;
    let attachments: Vec<Value> = serde_json::from_str(&attachments_str).unwrap_or_default();

    let metadata_str: String = row.get("provider_metadata_json")?;
    let provider_metadata: Map<String, Value> =
        serde_json::from_str(&metadata_str).unwrap_or_default();

    Ok(Message {
        id: row.get("id")?,
        session_id: row.get("session_id")?,
        seq: row.get("seq")?,
        role,
        content: row.get("content")?,
        tool_calls,
        tool_result,
        provider: row.get("provider")?,
        model: row.get("model")?,
        created_at_ms: row.get("created_at_ms")?,
        attachments,
        provider_metadata,
    })
}

fn row_to_reminder(row: &Row<'_>) -> rusqlite::Result<ReminderRecord> {
    let raw_status: String = row.get("status")?;
    let status = if raw_status == "completed" {
        "completed".to_string()
    } else {
        "pending".to_string()
    };
    Ok(ReminderRecord {
        id: row.get("id")?,
        text: row.get("text")?,
        due_at_ms: row.get("due_at_ms")?,
        status,
        created_at_ms: row.get("created_at_ms")?,
        completed_at_ms: row.get("completed_at_ms")?,
    })
}

fn db_err(err: rusqlite::Error) -> ChampoError {
    ChampoError::new(ErrorCode::Unknown, format!("SQLite error: {err}"))
}

/// SQLite + FTS5 persistent store, 100% schema-compatible with Python `SqliteMemoryStore`.
#[derive(Clone)]
pub struct SqliteMemoryStore {
    db_path: PathBuf,
    conn: Arc<Mutex<Connection>>,
}

impl SqliteMemoryStore {
    /// Open or create the SQLite database, apply WAL + FK pragmas, ensure schema, and chmod 0600.
    pub fn open(db_path: impl AsRef<Path>) -> Result<Self, ChampoError> {
        let db_path = db_path.as_ref().to_path_buf();
        if let Some(parent) = db_path.parent() {
            let existed = parent.exists();
            fs::create_dir_all(parent).map_err(|e| {
                ChampoError::unknown(format!(
                    "Failed to create db directory {}: {e}",
                    parent.display()
                ))
            })?;
            if !existed {
                let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
            }
        }

        let conn = Connection::open(&db_path).map_err(db_err)?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;
             PRAGMA foreign_keys=ON;
             PRAGMA recursive_triggers=ON;
             PRAGMA synchronous=NORMAL;
             PRAGMA busy_timeout=5000;",
        )
        .map_err(db_err)?;

        for stmt in SCHEMA_STATEMENTS {
            conn.execute_batch(stmt).map_err(db_err)?;
        }

        // Idempotent migrations for existing databases.
        let existing_cols: HashSet<String> = {
            let mut stmt = conn.prepare("PRAGMA table_info(sessions)").map_err(db_err)?;
            let rows = stmt
                .query_map([], |row| row.get::<_, String>(1))
                .map_err(db_err)?;
            rows.filter_map(Result::ok).collect()
        };
        if !existing_cols.contains("is_pinned") {
            conn.execute(
                "ALTER TABLE sessions ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0",
                [],
            )
            .map_err(db_err)?;
        }
        if !existing_cols.contains("summary") {
            conn.execute(
                "ALTER TABLE sessions ADD COLUMN summary TEXT NOT NULL DEFAULT ''",
                [],
            )
            .map_err(db_err)?;
        }
        if !existing_cols.contains("summary_through_seq") {
            conn.execute(
                "ALTER TABLE sessions ADD COLUMN summary_through_seq INTEGER NOT NULL DEFAULT 0",
                [],
            )
            .map_err(db_err)?;
        }

        if db_path.exists() {
            let _ = fs::set_permissions(&db_path, fs::Permissions::from_mode(0o600));
        }

        Ok(Self {
            db_path,
            conn: Arc::new(Mutex::new(conn)),
        })
    }

    pub fn db_path(&self) -> &Path {
        &self.db_path
    }

    async fn run<F, T>(&self, f: F) -> Result<T, ChampoError>
    where
        F: FnOnce(&mut Connection) -> Result<T, ChampoError> + Send + 'static,
        T: Send + 'static,
    {
        let conn = Arc::clone(&self.conn);
        tokio::task::spawn_blocking(move || {
            let mut guard = conn.lock().unwrap_or_else(|e| e.into_inner());
            f(&mut guard)
        })
        .await
        .map_err(|e| ChampoError::unknown(format!("DB task join error: {e}")))?
    }

    pub async fn get_or_create_active(&self) -> Result<Session, ChampoError> {
        self.run(|conn| {
            let existing = conn
                .query_row(
                    "SELECT id, provider_scope, summary, summary_through_seq, created_at_ms, updated_at_ms
                     FROM sessions
                     WHERE is_active = 1
                     ORDER BY updated_at_ms DESC
                     LIMIT 1",
                    [],
                    row_to_session,
                )
                .optional()
                .map_err(db_err)?;
            if let Some(session) = existing {
                return Ok(session);
            }

            let now = now_ms();
            let session = Session {
                id: new_id("sess"),
                provider_scope: None,
                summary: String::new(),
                summary_through_seq: 0,
                created_at_ms: now,
                updated_at_ms: now,
            };
            conn.execute(
                "INSERT INTO sessions (id, title, provider_scope, created_at_ms, updated_at_ms, is_active)
                 VALUES (?1, '', ?2, ?3, ?4, 1)",
                params![
                    session.id,
                    session.provider_scope,
                    session.created_at_ms,
                    session.updated_at_ms
                ],
            )
            .map_err(db_err)?;
            Ok(session)
        })
        .await
    }

    pub async fn get_session(&self, session_id: &str) -> Result<Option<Session>, ChampoError> {
        let sid = session_id.to_string();
        self.run(move |conn| {
            conn.query_row(
                "SELECT id, provider_scope, summary, summary_through_seq, created_at_ms, updated_at_ms
                 FROM sessions WHERE id = ?1",
                params![sid],
                row_to_session,
            )
            .optional()
            .map_err(db_err)
        })
        .await
    }

    pub async fn set_provider_scope(
        &self,
        session_id: &str,
        provider_scope: Option<String>,
    ) -> Result<(), ChampoError> {
        let sid = session_id.to_string();
        self.run(move |conn| {
            let now = now_ms();
            let changed = conn
                .execute(
                    "UPDATE sessions SET provider_scope = ?1, updated_at_ms = ?2 WHERE id = ?3",
                    params![provider_scope, now, sid],
                )
                .map_err(db_err)?;
            if changed == 0 {
                return Err(ChampoError::not_found(format!("Session not found: {sid}")));
            }
            Ok(())
        })
        .await
    }

    pub async fn update_summary(
        &self,
        session_id: &str,
        summary: &str,
        summary_through_seq: i64,
    ) -> Result<(), ChampoError> {
        let sid = session_id.to_string();
        let sum = summary.to_string();
        self.run(move |conn| {
            let now = now_ms();
            let changed = conn
                .execute(
                    "UPDATE sessions SET summary = ?1, summary_through_seq = ?2, updated_at_ms = ?3 WHERE id = ?4",
                    params![sum, summary_through_seq, now, sid],
                )
                .map_err(db_err)?;
            if changed == 0 {
                return Err(ChampoError::not_found(format!("Session not found: {sid}")));
            }
            Ok(())
        })
        .await
    }

    pub async fn append_message(
        &self,
        session_id: &str,
        mut message: Message,
    ) -> Result<Message, ChampoError> {
        let sid = session_id.to_string();
        if message.session_id != sid {
            return Err(ChampoError::invalid_request(format!(
                "Message session_id '{}' does not match '{}'",
                message.session_id, sid
            )));
        }
        self.run(move |conn| {
            let tx = conn.transaction().map_err(db_err)?;
            let current_title: Option<String> = tx
                .query_row(
                    "SELECT title FROM sessions WHERE id = ?1",
                    params![sid],
                    |row| row.get(0),
                )
                .optional()
                .map_err(db_err)?;
            let Some(current_title) = current_title else {
                return Err(ChampoError::not_found(format!("Session not found: {sid}")));
            };

            let next_seq: i64 = tx
                .query_row(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE session_id = ?1",
                    params![sid],
                    |row| row.get(0),
                )
                .map_err(db_err)?;

            let tool_calls_json =
                serde_json::to_string(&message.tool_calls).unwrap_or_else(|_| "[]".to_string());
            let tool_result_json = message
                .tool_result
                .as_ref()
                .and_then(|tr| serde_json::to_string(tr).ok());
            let attachments_json =
                serde_json::to_string(&message.attachments).unwrap_or_else(|_| "[]".to_string());
            let metadata_json = serde_json::to_string(&message.provider_metadata)
                .unwrap_or_else(|_| "{}".to_string());

            tx.execute(
                "INSERT INTO messages (
                    id, session_id, seq, role, content,
                    tool_calls_json, tool_result_json,
                    provider, model, attachments_json, provider_metadata_json,
                    created_at_ms
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
                params![
                    message.id,
                    sid,
                    next_seq,
                    message.role.as_str(),
                    message.content,
                    tool_calls_json,
                    tool_result_json,
                    message.provider,
                    message.model,
                    attachments_json,
                    metadata_json,
                    message.created_at_ms
                ],
            )
            .map_err(db_err)?;

            let now = now_ms();
            if current_title.is_empty()
                && message.role == Role::User
                && !message.content.trim().is_empty()
            {
                let new_title = derive_session_title(&message.content);
                tx.execute(
                    "UPDATE sessions SET title = ?1, updated_at_ms = ?2 WHERE id = ?3",
                    params![new_title, now, sid],
                )
                .map_err(db_err)?;
            } else {
                tx.execute(
                    "UPDATE sessions SET updated_at_ms = ?1 WHERE id = ?2",
                    params![now, sid],
                )
                .map_err(db_err)?;
            }

            tx.commit().map_err(db_err)?;
            message.seq = next_seq;
            Ok(message)
        })
        .await
    }

    pub async fn list_messages(
        &self,
        session_id: &str,
        limit: usize,
        before_seq: Option<i64>,
    ) -> Result<(Vec<Message>, bool), ChampoError> {
        if limit == 0 {
            return Err(ChampoError::invalid_request(
                "limit must be a positive integer",
            ));
        }
        let sid = session_id.to_string();
        self.run(move |conn| {
            let exists: Option<i64> = conn
                .query_row("SELECT 1 FROM sessions WHERE id = ?1", params![sid], |r| {
                    r.get(0)
                })
                .optional()
                .map_err(db_err)?;
            if exists.is_none() {
                return Err(ChampoError::not_found(format!("Session not found: {sid}")));
            }

            let fetch_limit = (limit + 1) as i64;
            let mut rows = Vec::new();
            if let Some(before) = before_seq {
                let mut stmt = conn
                    .prepare(
                        "SELECT id, session_id, seq, role, content,
                                tool_calls_json, tool_result_json,
                                provider, model, attachments_json, provider_metadata_json,
                                created_at_ms
                         FROM messages
                         WHERE session_id = ?1 AND seq < ?2
                         ORDER BY seq DESC
                         LIMIT ?3",
                    )
                    .map_err(db_err)?;
                let iter = stmt
                    .query_map(params![sid, before, fetch_limit], row_to_message)
                    .map_err(db_err)?;
                for item in iter {
                    rows.push(item.map_err(db_err)?);
                }
            } else {
                let mut stmt = conn
                    .prepare(
                        "SELECT id, session_id, seq, role, content,
                                tool_calls_json, tool_result_json,
                                provider, model, attachments_json, provider_metadata_json,
                                created_at_ms
                         FROM messages
                         WHERE session_id = ?1
                         ORDER BY seq DESC
                         LIMIT ?2",
                    )
                    .map_err(db_err)?;
                let iter = stmt
                    .query_map(params![sid, fetch_limit], row_to_message)
                    .map_err(db_err)?;
                for item in iter {
                    rows.push(item.map_err(db_err)?);
                }
            }

            let has_more = rows.len() > limit;
            rows.truncate(limit);
            rows.reverse();
            Ok((rows, has_more))
        })
        .await
    }

    pub async fn reset_session(&self, provider_scope: Option<String>) -> Result<Session, ChampoError> {
        self.run(move |conn| {
            let tx = conn.transaction().map_err(db_err)?;
            let now = now_ms();
            let session = Session {
                id: new_id("sess"),
                provider_scope,
                summary: String::new(),
                summary_through_seq: 0,
                created_at_ms: now,
                updated_at_ms: now,
            };
            tx.execute("UPDATE sessions SET is_active = 0 WHERE is_active = 1", [])
                .map_err(db_err)?;
            tx.execute(
                "INSERT INTO sessions (id, title, provider_scope, created_at_ms, updated_at_ms, is_active)
                 VALUES (?1, '', ?2, ?3, ?4, 1)",
                params![
                    session.id,
                    session.provider_scope,
                    session.created_at_ms,
                    session.updated_at_ms
                ],
            )
            .map_err(db_err)?;
            tx.commit().map_err(db_err)?;
            Ok(session)
        })
        .await
    }

    pub async fn list_sessions(&self, limit: usize) -> Result<Vec<SessionListItem>, ChampoError> {
        let safe_limit = limit.max(1) as i64;
        self.run(move |conn| {
            let mut stmt = conn
                .prepare(
                    "SELECT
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
                     LIMIT ?1",
                )
                .map_err(db_err)?;
            let iter = stmt
                .query_map(params![safe_limit], |row| {
                    Ok(SessionListItem {
                        id: row.get("id")?,
                        title: row.get("title")?,
                        provider_scope: row.get("provider_scope")?,
                        created_at_ms: row.get("created_at_ms")?,
                        updated_at_ms: row.get("updated_at_ms")?,
                        is_active: row.get::<_, i64>("is_active")? != 0,
                        is_pinned: row.get::<_, i64>("is_pinned")? != 0,
                        message_count: row.get("message_count")?,
                    })
                })
                .map_err(db_err)?;
            let mut out = Vec::new();
            for item in iter {
                out.push(item.map_err(db_err)?);
            }
            Ok(out)
        })
        .await
    }

    pub async fn rename_session(&self, session_id: &str, title: &str) -> Result<bool, ChampoError> {
        let sid = session_id.to_string();
        let clean: String = title.trim().chars().take(120).collect();
        self.run(move |conn| {
            let changed = conn
                .execute(
                    "UPDATE sessions SET title = ?1 WHERE id = ?2",
                    params![clean, sid],
                )
                .map_err(db_err)?;
            Ok(changed > 0)
        })
        .await
    }

    pub async fn pin_session(&self, session_id: &str, pinned: bool) -> Result<bool, ChampoError> {
        let sid = session_id.to_string();
        let flag: i64 = if pinned { 1 } else { 0 };
        self.run(move |conn| {
            let changed = conn
                .execute(
                    "UPDATE sessions SET is_pinned = ?1 WHERE id = ?2",
                    params![flag, sid],
                )
                .map_err(db_err)?;
            Ok(changed > 0)
        })
        .await
    }

    pub async fn switch_session(&self, session_id: &str) -> Result<Session, ChampoError> {
        let sid = session_id.to_string();
        self.run(move |conn| {
            let tx = conn.transaction().map_err(db_err)?;
            let target = tx
                .query_row(
                    "SELECT id, provider_scope, summary, summary_through_seq, created_at_ms, updated_at_ms
                     FROM sessions WHERE id = ?1",
                    params![sid],
                    row_to_session,
                )
                .optional()
                .map_err(db_err)?;
            let Some(target) = target else {
                return Err(ChampoError::not_found(format!("Session not found: {sid}")));
            };
            tx.execute("UPDATE sessions SET is_active = 0 WHERE is_active = 1", [])
                .map_err(db_err)?;
            tx.execute(
                "UPDATE sessions SET is_active = 1 WHERE id = ?1",
                params![sid],
            )
            .map_err(db_err)?;
            tx.commit().map_err(db_err)?;
            Ok(target)
        })
        .await
    }

    pub async fn delete_session(&self, session_id: &str) -> Result<bool, ChampoError> {
        let sid = session_id.to_string();
        self.run(move |conn| {
            let tx = conn.transaction().map_err(db_err)?;
            let was_active: Option<i64> = tx
                .query_row(
                    "SELECT is_active FROM sessions WHERE id = ?1",
                    params![sid],
                    |row| row.get(0),
                )
                .optional()
                .map_err(db_err)?;
            let Some(was_active) = was_active else {
                return Ok(false);
            };
            tx.execute("DELETE FROM sessions WHERE id = ?1", params![sid])
                .map_err(db_err)?;

            if was_active != 0 {
                let next_id: Option<String> = tx
                    .query_row(
                        "SELECT id FROM sessions ORDER BY updated_at_ms DESC, rowid DESC LIMIT 1",
                        [],
                        |row| row.get(0),
                    )
                    .optional()
                    .map_err(db_err)?;
                if let Some(nid) = next_id {
                    tx.execute(
                        "UPDATE sessions SET is_active = 1 WHERE id = ?1",
                        params![nid],
                    )
                    .map_err(db_err)?;
                } else {
                    let now = now_ms();
                    let new_sid = new_id("sess");
                    tx.execute(
                        "INSERT INTO sessions (id, title, provider_scope, created_at_ms, updated_at_ms, is_active)
                         VALUES (?1, '', NULL, ?2, ?3, 1)",
                        params![new_sid, now, now],
                    )
                    .map_err(db_err)?;
                }
            }
            tx.commit().map_err(db_err)?;
            Ok(true)
        })
        .await
    }

    pub async fn search_messages(
        &self,
        query: &str,
        limit: usize,
    ) -> Result<Vec<MemorySearchHit>, ChampoError> {
        let Some(fts_query) = build_safe_fts_query(query) else {
            return Ok(Vec::new());
        };
        let safe_limit = limit.max(1) as i64;
        self.run(move |conn| {
            let mut stmt = conn
                .prepare(
                    "SELECT m.session_id, m.id, m.seq, m.role, m.content, m.created_at_ms
                     FROM messages_fts f
                     JOIN messages m ON m.rowid = f.rowid
                     WHERE messages_fts MATCH ?1
                     ORDER BY bm25(messages_fts), m.created_at_ms DESC
                     LIMIT ?2",
                )
                .map_err(db_err)?;
            let iter = stmt
                .query_map(params![fts_query, safe_limit], |row| {
                    let role_str: String = row.get(3)?;
                    Ok(MemorySearchHit {
                        session_id: row.get(0)?,
                        message_id: row.get(1)?,
                        seq: row.get(2)?,
                        role: Role::from_db(&role_str).unwrap_or(Role::User),
                        content: row.get(4)?,
                        created_at_ms: row.get(5)?,
                    })
                })
                .map_err(db_err)?;
            let mut out = Vec::new();
            for item in iter {
                out.push(item.map_err(db_err)?);
            }
            Ok(out)
        })
        .await
    }

    pub async fn set_preference(&self, key: &str, value: &str) -> Result<(), ChampoError> {
        let k = key.to_string();
        let v = value.to_string();
        self.run(move |conn| {
            let now = now_ms();
            conn.execute(
                "INSERT INTO preferences (key, value, updated_at_ms)
                 VALUES (?1, ?2, ?3)
                 ON CONFLICT(key) DO UPDATE SET
                     value = excluded.value,
                     updated_at_ms = excluded.updated_at_ms",
                params![k, v, now],
            )
            .map_err(db_err)?;
            Ok(())
        })
        .await
    }

    pub async fn list_preferences(&self) -> Result<BTreeMap<String, String>, ChampoError> {
        self.run(|conn| {
            let mut stmt = conn
                .prepare("SELECT key, value FROM preferences ORDER BY key ASC")
                .map_err(db_err)?;
            let iter = stmt
                .query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))
                .map_err(db_err)?;
            let mut out = BTreeMap::new();
            for item in iter {
                let (k, v) = item.map_err(db_err)?;
                out.insert(k, v);
            }
            Ok(out)
        })
        .await
    }

    pub async fn add_reminder(
        &self,
        text: &str,
        due_at_ms: Option<i64>,
    ) -> Result<ReminderRecord, ChampoError> {
        let txt = text.to_string();
        self.run(move |conn| {
            let now = now_ms();
            let rec = ReminderRecord {
                id: new_id("rem"),
                text: txt,
                due_at_ms,
                status: "pending".to_string(),
                created_at_ms: now,
                completed_at_ms: None,
            };
            conn.execute(
                "INSERT INTO reminders (id, text, due_at_ms, status, created_at_ms, completed_at_ms)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![
                    rec.id,
                    rec.text,
                    rec.due_at_ms,
                    rec.status,
                    rec.created_at_ms,
                    rec.completed_at_ms
                ],
            )
            .map_err(db_err)?;
            Ok(rec)
        })
        .await
    }

    pub async fn list_reminders(&self, status: &str) -> Result<Vec<ReminderRecord>, ChampoError> {
        let st = status.to_string();
        self.run(move |conn| {
            let mut out = Vec::new();
            if st == "all" {
                let mut stmt = conn
                    .prepare(
                        "SELECT id, text, due_at_ms, status, created_at_ms, completed_at_ms
                         FROM reminders ORDER BY created_at_ms ASC, rowid ASC",
                    )
                    .map_err(db_err)?;
                let iter = stmt.query_map([], row_to_reminder).map_err(db_err)?;
                for item in iter {
                    out.push(item.map_err(db_err)?);
                }
            } else {
                let mut stmt = conn
                    .prepare(
                        "SELECT id, text, due_at_ms, status, created_at_ms, completed_at_ms
                         FROM reminders WHERE status = ?1 ORDER BY created_at_ms ASC, rowid ASC",
                    )
                    .map_err(db_err)?;
                let iter = stmt.query_map(params![st], row_to_reminder).map_err(db_err)?;
                for item in iter {
                    out.push(item.map_err(db_err)?);
                }
            }
            Ok(out)
        })
        .await
    }

    pub async fn complete_reminder(
        &self,
        reminder_id: &str,
    ) -> Result<Option<ReminderRecord>, ChampoError> {
        let rid = reminder_id.to_string();
        self.run(move |conn| {
            let existing = conn
                .query_row(
                    "SELECT id, text, due_at_ms, status, created_at_ms, completed_at_ms
                     FROM reminders WHERE id = ?1",
                    params![rid],
                    row_to_reminder,
                )
                .optional()
                .map_err(db_err)?;
            let Some(mut rec) = existing else {
                return Ok(None);
            };
            let now = now_ms();
            conn.execute(
                "UPDATE reminders SET status = 'completed', completed_at_ms = ?1 WHERE id = ?2",
                params![now, rid],
            )
            .map_err(db_err)?;
            rec.status = "completed".to_string();
            rec.completed_at_ms = Some(now);
            Ok(Some(rec))
        })
        .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[tokio::test]
    async fn roundtrips_sessions_messages_and_fts5() {
        let dir = tempdir().unwrap();
        let db = SqliteMemoryStore::open(dir.path().join("champo.db")).unwrap();

        let sess = db.get_or_create_active().await.unwrap();
        let msg = Message {
            id: "msg_1".into(),
            session_id: sess.id.clone(),
            seq: 0,
            role: Role::User,
            content: "Hello Champo, remember my Rust port!".into(),
            tool_calls: vec![],
            tool_result: None,
            provider: None,
            model: None,
            created_at_ms: now_ms(),
            attachments: vec![],
            provider_metadata: Map::new(),
        };
        let saved = db.append_message(&sess.id, msg).await.unwrap();
        assert_eq!(saved.seq, 1);

        let (msgs, has_more) = db.list_messages(&sess.id, 50, None).await.unwrap();
        assert_eq!(msgs.len(), 1);
        assert!(!has_more);

        let hits = db.search_messages("Rust port", 10).await.unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].message_id, "msg_1");

        let sessions = db.list_sessions(20).await.unwrap();
        assert_eq!(sessions.len(), 1);
        assert_eq!(sessions[0].title, "Hello Champo, remember my Rust port!");

        // Deleting a session must cascade-delete messages AND purge FTS5 index via recursive_triggers.
        assert!(db.delete_session(&sess.id).await.unwrap());
        let after_del = db.search_messages("Rust port", 10).await.unwrap();
        assert!(
            after_del.is_empty(),
            "FTS5 index should be purged when session is deleted"
        );
    }
}
