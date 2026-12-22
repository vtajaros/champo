use crate::tools::registry::ToolRegistry;
use crate::tools::runner::{run_exec, truncate_output, DEFAULT_MAX_OUTPUT_CHARS, DEFAULT_TIMEOUT_SEC};
use crate::tools::{arg_i64, arg_str, err_result, ok_result, ok_result_meta, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use serde_json::{json, Map, Value};
use std::sync::Arc;

pub fn register(registry: &ToolRegistry) {
    registry.register(Arc::new(ListWindowsTool));
    registry.register(Arc::new(SwitchWorkspaceTool));
    registry.register(Arc::new(FocusWindowTool));
    registry.register(Arc::new(CloseWindowTool));
}

fn is_valid_hex_addr(s: &str) -> bool {
    s.starts_with("0x") && s.len() > 2 && s[2..].chars().all(|c| c.is_ascii_hexdigit())
}

struct ListWindowsTool;

#[async_trait]
impl Tool for ListWindowsTool {
    fn name(&self) -> &str {
        "list_windows"
    }
    fn description(&self) -> &str {
        "List all currently open Hyprland windows with their workspace number, application class, title, and window address."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["hyprctl"]
    }
    fn parameters_schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    async fn execute(&self, _args: &Map<String, Value>) -> ToolResult {
        let res = match run_exec(&["hyprctl", "-j", "clients"], None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) => r,
            Err(e) => return err_result(self.name(), e),
        };
        if res.returncode != 0 {
            return err_result(self.name(), format!("Failed to list windows: {}", res.stderr.trim()));
        }
        let Ok(Value::Array(clients)) = serde_json::from_str::<Value>(&res.stdout) else {
            return ok_result(self.name(), "No open windows.");
        };
        let mut lines = Vec::new();
        for c in clients {
            let ws = c.pointer("/workspace/id").and_then(Value::as_i64).map(|n| n.to_string()).unwrap_or_else(|| "?".into());
            let cls = c.get("class").and_then(Value::as_str).unwrap_or("unknown");
            let title = c.get("title").and_then(Value::as_str).unwrap_or("");
            let addr = c.get("address").and_then(Value::as_str).unwrap_or("");
            lines.push(format!("[ws {ws}] {cls} — {title} ({addr})"));
        }
        if lines.is_empty() {
            return ok_result(self.name(), "No open windows.");
        }
        let mut meta = Map::new();
        meta.insert("count".into(), json!(lines.len()));
        ok_result_meta(
            self.name(),
            truncate_output(&lines.join("\n"), DEFAULT_MAX_OUTPUT_CHARS),
            meta,
        )
    }
}

struct SwitchWorkspaceTool;

#[async_trait]
impl Tool for SwitchWorkspaceTool {
    fn name(&self) -> &str {
        "switch_workspace"
    }
    fn description(&self) -> &str {
        "Switch Hyprland to a target workspace number (1–20)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["hyprctl"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "workspace": {"type": "integer", "minimum": 1, "maximum": 20}
            },
            "required": ["workspace"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(ws) = arg_i64(args, "workspace").filter(|&w| (1..=20).contains(&w)) else {
            return err_result(self.name(), "workspace must be an integer between 1 and 20.");
        };
        let ws_str = ws.to_string();
        match run_exec(&["hyprctl", "dispatch", "workspace", &ws_str], None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => ok_result(self.name(), format!("Switched to workspace {ws}.")),
            Ok(r) => err_result(self.name(), format!("Failed to switch workspace: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct FocusWindowTool;

#[async_trait]
impl Tool for FocusWindowTool {
    fn name(&self) -> &str {
        "focus_window"
    }
    fn description(&self) -> &str {
        "Focus a Hyprland window by hex address (0x...) or application window_class."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["hyprctl"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "address": {"type": ["string", "null"], "description": "Hex window address (e.g. 0x55a1...)."},
                "window_class": {"type": ["string", "null"], "description": "Window class regex (e.g. firefox, kitty)."}
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let selector = if let Some(addr) = arg_str(args, "address").map(str::trim).filter(|s| !s.is_empty()) {
            if !is_valid_hex_addr(addr) {
                return err_result(self.name(), format!("Invalid hex window address: '{addr}'"));
            }
            format!("address:{addr}")
        } else if let Some(cls) = arg_str(args, "window_class").map(str::trim).filter(|s| !s.is_empty()) {
            if !cls
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
            {
                return err_result(
                    self.name(),
                    format!("Invalid window_class (allowed: A-Z, a-z, 0-9, ., _, -): '{cls}'"),
                );
            }
            format!("class:^{cls}$")
        } else {
            return err_result(self.name(), "Provide either 'address' or 'window_class'.");
        };
        match run_exec(&["hyprctl", "dispatch", "focuswindow", &selector], None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => ok_result(self.name(), format!("Focused window ({selector}).")),
            Ok(r) => err_result(self.name(), format!("Failed to focus window: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct CloseWindowTool;

#[async_trait]
impl Tool for CloseWindowTool {
    fn name(&self) -> &str {
        "close_window"
    }
    fn description(&self) -> &str {
        "Close a Hyprland window by its hex address (requires Tier-2 user approval)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Destructive
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["hyprctl"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": "Hex window address (0x...)."}
            },
            "required": ["address"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(addr) = arg_str(args, "address").map(str::trim).filter(|s| is_valid_hex_addr(s)) else {
            return err_result(self.name(), "Invalid or missing hex 'address'.");
        };
        let selector = format!("address:{addr}");
        match run_exec(&["hyprctl", "dispatch", "closewindow", &selector], None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => ok_result(self.name(), format!("Closed window {addr}.")),
            Ok(r) => err_result(self.name(), format!("Failed to close window: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}
