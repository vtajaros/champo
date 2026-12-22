pub mod builtin;
pub mod desktop;
pub mod mcp;
pub mod memory;
pub mod rag;
pub mod registry;
pub mod runner;

use crate::providers::ToolDefinition;
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use serde_json::{Map, Value};

#[derive(Debug, Clone)]
pub struct ToolStatusUpdate {
    pub call_id: String,
    pub tool_name: String,
    pub tier: PermissionTier,
    pub status: &'static str,
    pub summary: String,
    pub toast: bool,
    pub detail: String,
    pub output_dir: Option<String>,
}

#[derive(Debug, Clone)]
pub struct ConfirmationRequest {
    pub confirm_id: String,
    pub call_id: String,
    pub tool_name: String,
    pub tier: PermissionTier,
    pub description: String,
    pub arguments: Map<String, Value>,
    pub expires_at_ms: i64,
    pub remaining_ms: i64,
    pub auto_open: bool,
}

#[async_trait]
pub trait Tool: Send + Sync {
    fn name(&self) -> &str;
    fn description(&self) -> &str;
    fn tier(&self) -> PermissionTier;
    fn parameters_schema(&self) -> Value;

    fn required_binaries(&self) -> &'static [&'static str] {
        &[]
    }

    fn dev_only(&self) -> bool {
        false
    }

    fn check_dependencies(&self) -> Vec<&'static str> {
        self.required_binaries()
            .iter()
            .copied()
            .filter(|bin| runner::which(bin).is_none())
            .collect()
    }

    fn to_definition(&self) -> ToolDefinition {
        ToolDefinition {
            name: self.name().to_string(),
            description: self.description().to_string(),
            parameters_schema: self.parameters_schema(),
        }
    }

    async fn execute(&self, args: &Map<String, Value>) -> ToolResult;
}

pub fn ok_result(name: &str, content: impl Into<String>) -> ToolResult {
    ToolResult {
        call_id: String::new(),
        name: name.to_string(),
        ok: true,
        content: content.into(),
        metadata: Map::new(),
    }
}

pub fn ok_result_meta(
    name: &str,
    content: impl Into<String>,
    metadata: Map<String, Value>,
) -> ToolResult {
    ToolResult {
        call_id: String::new(),
        name: name.to_string(),
        ok: true,
        content: content.into(),
        metadata,
    }
}

pub fn err_result(name: &str, content: impl Into<String>) -> ToolResult {
    ToolResult {
        call_id: String::new(),
        name: name.to_string(),
        ok: false,
        content: content.into(),
        metadata: Map::new(),
    }
}

pub fn arg_str<'a>(args: &'a Map<String, Value>, key: &str) -> Option<&'a str> {
    args.get(key).and_then(Value::as_str)
}

pub fn arg_i64(args: &Map<String, Value>, key: &str) -> Option<i64> {
    args.get(key).and_then(Value::as_i64)
}

pub fn arg_f64(args: &Map<String, Value>, key: &str) -> Option<f64> {
    args.get(key).and_then(Value::as_f64)
}

pub fn arg_bool(args: &Map<String, Value>, key: &str) -> Option<bool> {
    args.get(key).and_then(Value::as_bool)
}
