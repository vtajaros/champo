use crate::storage::SqliteMemoryStore;
use crate::tools::registry::ToolRegistry;
use crate::tools::{arg_i64, arg_str, err_result, ok_result, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use chrono::DateTime;
use serde_json::{json, Map, Value};
use std::sync::Arc;

pub fn register_memory_tools(registry: &ToolRegistry, store: SqliteMemoryStore) {
    registry.register(Arc::new(RememberPreferenceTool { store: store.clone() }));
    registry.register(Arc::new(RecallPreferencesTool { store: store.clone() }));
    registry.register(Arc::new(SearchMemoryTool { store: store.clone() }));
    registry.register(Arc::new(AddReminderTool { store: store.clone() }));
    registry.register(Arc::new(ListRemindersTool { store: store.clone() }));
    registry.register(Arc::new(CompleteReminderTool { store }));
}

struct RememberPreferenceTool {
    store: SqliteMemoryStore,
}

#[async_trait]
impl Tool for RememberPreferenceTool {
    fn name(&self) -> &str {
        "remember_preference"
    }
    fn description(&self) -> &str {
        "Save or update a lasting user preference or personal fact (e.g., name, editor, favorite theme)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Short preference key (e.g. 'user_name', 'editor')."},
                "value": {"type": "string", "description": "Preference value to remember."}
            },
            "required": ["key", "value"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(key) = arg_str(args, "key").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'key' argument.");
        };
        let Some(val) = arg_str(args, "value").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'value' argument.");
        };
        match self.store.set_preference(key, val).await {
            Ok(()) => ok_result(self.name(), format!("Saved preference '{key}' = '{val}'.")),
            Err(e) => err_result(self.name(), format!("Failed to save preference: {e}")),
        }
    }
}

struct RecallPreferencesTool {
    store: SqliteMemoryStore,
}

#[async_trait]
impl Tool for RecallPreferencesTool {
    fn name(&self) -> &str {
        "recall_preferences"
    }
    fn description(&self) -> &str {
        "List all saved user preferences and personal facts."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    async fn execute(&self, _args: &Map<String, Value>) -> ToolResult {
        match self.store.list_preferences().await {
            Ok(prefs) if prefs.is_empty() => ok_result(self.name(), "No saved preferences yet."),
            Ok(prefs) => {
                let lines: Vec<String> = prefs
                    .into_iter()
                    .map(|(k, v)| format!("- {k}: {v}"))
                    .collect();
                ok_result(self.name(), lines.join("\n"))
            }
            Err(e) => err_result(self.name(), format!("Failed to recall preferences: {e}")),
        }
    }
}

struct SearchMemoryTool {
    store: SqliteMemoryStore,
}

#[async_trait]
impl Tool for SearchMemoryTool {
    fn name(&self) -> &str {
        "search_memory"
    }
    fn description(&self) -> &str {
        "Full-text search past conversation messages stored in local SQLite FTS5 memory."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords to search in past conversations."},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50}
            },
            "required": ["query"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(query) = arg_str(args, "query").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'query' argument.");
        };
        let limit = arg_i64(args, "limit").unwrap_or(10).clamp(1, 50) as usize;
        match self.store.search_messages(query, limit).await {
            Ok(hits) if hits.is_empty() => {
                ok_result(self.name(), format!("No past memory matches found for '{query}'."))
            }
            Ok(hits) => {
                let lines: Vec<String> = hits
                    .into_iter()
                    .map(|h| {
                        let snippet: String = h.content.chars().take(240).collect();
                        format!("[{} #{}] {}: {}", h.session_id, h.seq, h.role.as_str(), snippet)
                    })
                    .collect();
                ok_result(self.name(), lines.join("\n"))
            }
            Err(e) => err_result(self.name(), format!("Memory search failed: {e}")),
        }
    }
}

struct AddReminderTool {
    store: SqliteMemoryStore,
}

#[async_trait]
impl Tool for AddReminderTool {
    fn name(&self) -> &str {
        "add_reminder"
    }
    fn description(&self) -> &str {
        "Create a persistent reminder or task item stored in CHAMPO's local memory."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Reminder text."},
                "due_iso": {"type": ["string", "null"], "description": "Optional ISO-8601 due timestamp."}
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(text) = arg_str(args, "text").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'text' argument.");
        };
        let due_at_ms = match arg_str(args, "due_iso")
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            Some(iso) => match DateTime::parse_from_rfc3339(iso) {
                Ok(dt) => Some(dt.timestamp_millis()),
                Err(_) => {
                    return err_result(
                        self.name(),
                        format!(
                            "Invalid 'due_iso' timestamp '{iso}'. Expected RFC3339 / ISO-8601 format (e.g. 2026-12-25T15:00:00Z)."
                        ),
                    );
                }
            },
            None => None,
        };
        match self.store.add_reminder(text, due_at_ms).await {
            Ok(rec) => ok_result(
                self.name(),
                format!("Added reminder {} — {}", rec.id, rec.text),
            ),
            Err(e) => err_result(self.name(), format!("Failed to add reminder: {e}")),
        }
    }
}

struct ListRemindersTool {
    store: SqliteMemoryStore,
}

#[async_trait]
impl Tool for ListRemindersTool {
    fn name(&self) -> &str {
        "list_reminders"
    }
    fn description(&self) -> &str {
        "List persisted reminders filtered by status ('pending', 'completed', or 'all')."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["pending", "completed", "all"], "default": "pending"}
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let status = arg_str(args, "status").unwrap_or("pending");
        match self.store.list_reminders(status).await {
            Ok(items) if items.is_empty() => {
                ok_result(self.name(), format!("No {status} reminders found."))
            }
            Ok(items) => {
                let lines: Vec<String> = items
                    .into_iter()
                    .map(|r| format!("- [{}] {} ({})", r.status, r.text, r.id))
                    .collect();
                ok_result(self.name(), lines.join("\n"))
            }
            Err(e) => err_result(self.name(), format!("Failed to list reminders: {e}")),
        }
    }
}

struct CompleteReminderTool {
    store: SqliteMemoryStore,
}

#[async_trait]
impl Tool for CompleteReminderTool {
    fn name(&self) -> &str {
        "complete_reminder"
    }
    fn description(&self) -> &str {
        "Mark a persisted reminder as completed by its reminder_id."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "reminder_id": {"type": "string", "description": "ID of the reminder to complete."}
            },
            "required": ["reminder_id"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(rid) = arg_str(args, "reminder_id")
            .map(str::trim)
            .filter(|s| !s.is_empty())
        else {
            return err_result(self.name(), "Missing required 'reminder_id' argument.");
        };
        match self.store.complete_reminder(rid).await {
            Ok(Some(rec)) => ok_result(
                self.name(),
                format!("Completed reminder {} — {}", rec.id, rec.text),
            ),
            Ok(None) => err_result(self.name(), format!("Reminder not found: '{rid}'.")),
            Err(e) => err_result(self.name(), format!("Failed to complete reminder: {e}")),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[tokio::test]
    async fn add_reminder_rejects_invalid_due_iso_instead_of_dropping_it() {
        let dir = tempdir().unwrap();
        let store = SqliteMemoryStore::open(dir.path().join("rem.db")).unwrap();
        let tool = AddReminderTool { store: store.clone() };

        let mut args = Map::new();
        args.insert("text".into(), json!("Buy milk"));
        args.insert("due_iso".into(), json!("not-a-timestamp"));
        let res = tool.execute(&args).await;
        assert!(!res.ok, "invalid due_iso must return a tool error");
        assert!(store.list_reminders("all").await.unwrap().is_empty());

        args.insert("due_iso".into(), json!("2026-12-25T15:00:00Z"));
        let ok_res = tool.execute(&args).await;
        assert!(ok_res.ok);
        let items = store.list_reminders("all").await.unwrap();
        assert_eq!(items.len(), 1);
        assert!(items[0].due_at_ms.is_some());
    }
}
