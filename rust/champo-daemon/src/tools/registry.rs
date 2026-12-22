use crate::providers::ToolDefinition;
use crate::tools::{ConfirmationRequest, Tool, ToolStatusUpdate};
use champo_proto::{now_ms, PermissionTier, ToolCall, ToolResult};
use serde_json::{Map, Value};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::oneshot;
use tokio::time::timeout;
use uuid::Uuid;

const SUMMARY_MAX_LEN: usize = 160;
const TIMEOUT_DENY_MESSAGE: &str = "Tool execution timed out waiting for confirmation (auto-denied).";
const USER_DENY_MESSAGE: &str = "Tool execution denied by user.";

fn summarize(text: &str) -> String {
    let first_line = text.trim().lines().next().unwrap_or("");
    if first_line.chars().count() <= SUMMARY_MAX_LEN {
        first_line.to_string()
    } else {
        let prefix: String = first_line.chars().take(SUMMARY_MAX_LEN - 3).collect();
        format!("{prefix}...")
    }
}

/// Tracks pending Tier-2 confirmations with idempotent resolution and snapshot replay.
#[derive(Default)]
pub struct ConfirmationGate {
    pending: Mutex<HashMap<String, (ConfirmationRequest, oneshot::Sender<bool>)>>,
}

impl ConfirmationGate {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn create_pending(
        &self,
        tool: &dyn Tool,
        call_id: &str,
        arguments: &Map<String, Value>,
        timeout_sec: f64,
    ) -> (ConfirmationRequest, oneshot::Receiver<bool>) {
        let created_ms = now_ms();
        let timeout_ms = (timeout_sec.max(0.0) * 1000.0).round() as i64;
        let confirm_id = format!("cf_{}", &Uuid::new_v4().simple().to_string()[..12]);
        let request = ConfirmationRequest {
            confirm_id: confirm_id.clone(),
            call_id: call_id.to_string(),
            tool_name: tool.name().to_string(),
            tier: tool.tier(),
            description: tool.description().to_string(),
            arguments: arguments.clone(),
            expires_at_ms: created_ms + timeout_ms,
            remaining_ms: timeout_ms,
            auto_open: true,
        };
        let (tx, rx) = oneshot::channel();
        self.pending
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(confirm_id, (request.clone(), tx));
        (request, rx)
    }

    pub fn resolve(&self, confirm_id: &str, approved: bool) -> bool {
        let entry = self
            .pending
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(confirm_id);
        match entry {
            Some((_, tx)) => tx.send(approved).is_ok(),
            None => false,
        }
    }

    pub fn discard(&self, confirm_id: &str) {
        self.pending
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(confirm_id);
    }

    pub fn cancel_all(&self) {
        let entries: Vec<_> = self
            .pending
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .drain()
            .collect();
        for (_, (_, tx)) in entries {
            let _ = tx.send(false);
        }
    }

    pub fn list_pending(&self) -> Vec<ConfirmationRequest> {
        let current = now_ms();
        self.pending
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .values()
            .map(|(req, _)| {
                let mut cloned = req.clone();
                cloned.remaining_ms = (req.expires_at_ms - current).max(0);
                cloned
            })
            .collect()
    }
}

/// Central registry and safe execution dispatcher for all CHAMPO tools.
#[derive(Default)]
pub struct ToolRegistry {
    tools: std::sync::RwLock<HashMap<String, Arc<dyn Tool>>>,
}

impl ToolRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn register(&self, tool: Arc<dyn Tool>) {
        let name = tool.name().to_string();
        self.tools
            .write()
            .unwrap_or_else(|e| e.into_inner())
            .insert(name, tool);
    }

    pub fn get(&self, name: &str, include_dev: bool) -> Option<Arc<dyn Tool>> {
        let guard = self.tools.read().unwrap_or_else(|e| e.into_inner());
        let tool = guard.get(name)?;
        if tool.dev_only() && !include_dev {
            return None;
        }
        Some(Arc::clone(tool))
    }

    pub fn list_definitions(&self, include_dev: bool) -> Vec<ToolDefinition> {
        let guard = self.tools.read().unwrap_or_else(|e| e.into_inner());
        let mut defs: Vec<ToolDefinition> = guard
            .values()
            .filter(|t| include_dev || !t.dev_only())
            .filter(|t| t.check_dependencies().is_empty())
            .map(|t| t.to_definition())
            .collect();
        defs.sort_by(|a, b| a.name.cmp(&b.name));
        defs
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn execute_call<FStatus, FConfirm, FutS, FutC>(
        &self,
        call: &ToolCall,
        include_dev: bool,
        gate: &ConfirmationGate,
        confirm_timeout_sec: f64,
        on_status: FStatus,
        on_confirm_request: FConfirm,
    ) -> ToolResult
    where
        FStatus: Fn(ToolStatusUpdate) -> FutS,
        FutS: std::future::Future<Output = ()>,
        FConfirm: Fn(ConfirmationRequest) -> FutC,
        FutC: std::future::Future<Output = ()>,
    {
        let Some(tool) = self.get(&call.name, include_dev) else {
            let msg = format!("Unknown or disabled tool '{}'.", call.name);
            on_status(ToolStatusUpdate {
                call_id: call.id.clone(),
                tool_name: call.name.clone(),
                tier: PermissionTier::ReadOnly,
                status: "failed",
                summary: summarize(&msg),
                toast: false,
                detail: String::new(),
                output_dir: None,
            })
            .await;
            return ToolResult {
                call_id: call.id.clone(),
                name: call.name.clone(),
                ok: false,
                content: msg,
                metadata: Map::new(),
            };
        };

        let tier = tool.tier();
        let missing = tool.check_dependencies();
        if !missing.is_empty() {
            let msg = format!(
                "Tool '{}' unavailable: missing binaries: {}",
                call.name,
                missing.join(", ")
            );
            on_status(ToolStatusUpdate {
                call_id: call.id.clone(),
                tool_name: call.name.clone(),
                tier,
                status: "failed",
                summary: summarize(&msg),
                toast: tier != PermissionTier::ReadOnly,
                detail: String::new(),
                output_dir: None,
            })
            .await;
            return ToolResult {
                call_id: call.id.clone(),
                name: call.name.clone(),
                ok: false,
                content: msg,
                metadata: Map::new(),
            };
        }

        // Tier-2 destructive gate: pause and wait for explicit user approval (60s fail-closed).
        if tier == PermissionTier::Destructive {
            let (req, rx) =
                gate.create_pending(tool.as_ref(), &call.id, &call.arguments, confirm_timeout_sec);
            let confirm_id = req.confirm_id.clone();
            struct PendingConfirmGuard<'a> {
                gate: &'a ConfirmationGate,
                confirm_id: String,
            }
            impl Drop for PendingConfirmGuard<'_> {
                fn drop(&mut self) {
                    self.gate.discard(&self.confirm_id);
                }
            }
            let _confirm_guard = PendingConfirmGuard {
                gate,
                confirm_id: confirm_id.clone(),
            };

            on_status(ToolStatusUpdate {
                call_id: call.id.clone(),
                tool_name: call.name.clone(),
                tier,
                status: "awaiting_confirm",
                summary: format!("Awaiting approval for {}", call.name),
                toast: true,
                detail: String::new(),
                output_dir: None,
            })
            .await;
            on_confirm_request(req).await;

            let secs = if confirm_timeout_sec.is_finite() {
                confirm_timeout_sec.max(0.1)
            } else {
                60.0
            };
            let dur = Duration::from_secs_f64(secs);
            match timeout(dur, rx).await {
                Ok(Ok(true)) => {}
                Ok(Ok(false)) | Ok(Err(_)) => {
                    on_status(ToolStatusUpdate {
                        call_id: call.id.clone(),
                        tool_name: call.name.clone(),
                        tier,
                        status: "denied",
                        summary: USER_DENY_MESSAGE.to_string(),
                        toast: true,
                        detail: String::new(),
                        output_dir: None,
                    })
                    .await;
                    return ToolResult {
                        call_id: call.id.clone(),
                        name: call.name.clone(),
                        ok: false,
                        content: USER_DENY_MESSAGE.to_string(),
                        metadata: Map::new(),
                    };
                }
                Err(_) => {
                    on_status(ToolStatusUpdate {
                        call_id: call.id.clone(),
                        tool_name: call.name.clone(),
                        tier,
                        status: "timed_out",
                        summary: TIMEOUT_DENY_MESSAGE.to_string(),
                        toast: true,
                        detail: String::new(),
                        output_dir: None,
                    })
                    .await;
                    return ToolResult {
                        call_id: call.id.clone(),
                        name: call.name.clone(),
                        ok: false,
                        content: TIMEOUT_DENY_MESSAGE.to_string(),
                        metadata: Map::new(),
                    };
                }
            }
        }

        on_status(ToolStatusUpdate {
            call_id: call.id.clone(),
            tool_name: call.name.clone(),
            tier,
            status: "running",
            summary: format!("Running {}...", call.name),
            toast: false,
            detail: String::new(),
            output_dir: None,
        })
        .await;

        let mut res = tool.execute(&call.arguments).await;
        res.call_id = call.id.clone();
        res.name = call.name.clone();

        let output_dir = res
            .metadata
            .get("output_dir")
            .and_then(Value::as_str)
            .map(ToString::to_string);
        let detail = res
            .metadata
            .get("detail")
            .and_then(Value::as_str)
            .map(ToString::to_string)
            .unwrap_or_default();

        on_status(ToolStatusUpdate {
            call_id: call.id.clone(),
            tool_name: call.name.clone(),
            tier,
            status: if res.ok { "succeeded" } else { "failed" },
            summary: summarize(&res.content),
            toast: tier != PermissionTier::ReadOnly,
            detail,
            output_dir,
        })
        .await;

        res
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::storage::SqliteMemoryStore;
    use crate::tools::builtin::register_builtin_tools;
    use crate::tools::desktop::register_desktop_tools;
    use crate::tools::memory::register_memory_tools;
    use crate::tools::rag::{register_rag_tools, LocalKnowledgeIndex};
    use serde_json::json;
    use tempfile::tempdir;

    #[tokio::test]
    async fn registers_all_41_tools_and_enforces_tier2_confirmation_gate() {
        let dir = tempdir().unwrap();
        let store = SqliteMemoryStore::open(dir.path().join("champo.db")).unwrap();
        let rag = LocalKnowledgeIndex::open(dir.path().join("knowledge.db")).unwrap();
        let reg = ToolRegistry::new();
        register_builtin_tools(&reg);
        register_desktop_tools(&reg);
        register_memory_tools(&reg, store);
        register_rag_tools(&reg, rag, vec![]);

        let total = reg.tools.read().unwrap().len();
        assert_eq!(total, 41, "expected all 41 tools registered");

        let gate = Arc::new(ConfirmationGate::new());

        // Tier-0 executes immediately
        let time_call = ToolCall {
            id: "c1".into(),
            name: "get_current_time".into(),
            arguments: Map::new(),
            provider_metadata: Map::new(),
        };
        let res = reg
            .execute_call(&time_call, true, &gate, 5.0, |_| async {}, |_| async {})
            .await;
        assert!(res.ok);

        // Tier-2 pauses until approved via ConfirmationGate
        let gate_clone = Arc::clone(&gate);
        let admin_call = ToolCall {
            id: "c2".into(),
            name: "dry_run_admin_action".into(),
            arguments: serde_json::from_value(json!({"target": "cache"})).unwrap(),
            provider_metadata: Map::new(),
        };
        let res2 = reg
            .execute_call(
                &admin_call,
                true,
                &gate,
                5.0,
                |_| async {},
                move |req| {
                    let g = Arc::clone(&gate_clone);
                    async move {
                        assert!(g.resolve(&req.confirm_id, true));
                    }
                },
            )
            .await;
        assert!(res2.ok);
        assert!(res2.content.contains("cache"));
    }
}
