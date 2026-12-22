use crate::config::McpServerConfig;
use crate::tools::registry::ToolRegistry;
use crate::tools::{err_result, ok_result, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, Command};
use tokio::sync::{oneshot, Mutex};
use tokio::time::timeout;
use tracing::{info, warn};

const MCP_PROTOCOL_VERSION: &str = "2024-11-05";
const MCP_REQUEST_TIMEOUT: Duration = Duration::from_secs(15);

fn sanitize_ident(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for ch in raw.trim().chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' {
            out.push(ch);
        } else {
            out.push('_');
        }
    }
    let trimmed = out.trim_matches('_').to_string();
    if trimmed.is_empty() {
        "unnamed".to_string()
    } else {
        trimmed
    }
}

pub struct McpStdioClient {
    name: String,
    stdin: Mutex<ChildStdin>,
    pending: Arc<Mutex<HashMap<u64, oneshot::Sender<Value>>>>,
    next_id: AtomicU64,
    child: Mutex<Option<Child>>,
}

impl McpStdioClient {
    pub async fn connect(cfg: &McpServerConfig) -> Result<Arc<Self>, String> {
        let mut cmd = Command::new(&cfg.command);
        cmd.args(&cfg.args)
            .envs(&cfg.env)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true);
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Failed to spawn MCP server '{}': {e}", cfg.name))?;
        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| format!("MCP server '{}' has no stdin", cfg.name))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| format!("MCP server '{}' has no stdout", cfg.name))?;

        let pending: Arc<Mutex<HashMap<u64, oneshot::Sender<Value>>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let pending_reader = Arc::clone(&pending);
        tokio::spawn(async move {
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            while let Ok(n) = reader.read_line(&mut line).await {
                if n == 0 {
                    break;
                }
                if let Ok(val) = serde_json::from_str::<Value>(line.trim()) {
                    if let Some(id) = val.get("id").and_then(Value::as_u64) {
                        if let Some(tx) = pending_reader.lock().await.remove(&id) {
                            let _ = tx.send(val);
                        }
                    }
                }
                line.clear();
            }
            pending_reader.lock().await.clear();
        });

        let client = Arc::new(Self {
            name: cfg.name.clone(),
            stdin: Mutex::new(stdin),
            pending,
            next_id: AtomicU64::new(1),
            child: Mutex::new(Some(child)),
        });

        let _ = client
            .request(
                "initialize",
                json!({
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "champo", "version": "0.1.0"}
                }),
            )
            .await?;
        let _ = client.notify("notifications/initialized", json!({})).await;
        Ok(client)
    }

    async fn notify(&self, method: &str, params: Value) -> Result<(), String> {
        let msg = json!({"jsonrpc": "2.0", "method": method, "params": params});
        let mut line = serde_json::to_string(&msg).map_err(|e| e.to_string())?;
        line.push('\n');
        let mut stdin = self.stdin.lock().await;
        stdin
            .write_all(line.as_bytes())
            .await
            .map_err(|e| e.to_string())?;
        stdin.flush().await.map_err(|e| e.to_string())
    }

    pub async fn request(&self, method: &str, params: Value) -> Result<Value, String> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let (tx, rx) = oneshot::channel();
        self.pending.lock().await.insert(id, tx);

        let msg = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        let mut line = serde_json::to_string(&msg).map_err(|e| e.to_string())?;
        line.push('\n');
        {
            let mut stdin = self.stdin.lock().await;
            if let Err(e) = stdin.write_all(line.as_bytes()).await {
                self.pending.lock().await.remove(&id);
                return Err(e.to_string());
            }
            let _ = stdin.flush().await;
        }

        let resp = match timeout(MCP_REQUEST_TIMEOUT, rx).await {
            Ok(Ok(v)) => v,
            Ok(Err(_)) => {
                self.pending.lock().await.remove(&id);
                return Err(format!("MCP server '{}' closed", self.name));
            }
            Err(_) => {
                self.pending.lock().await.remove(&id);
                return Err(format!("MCP request '{method}' timed out"));
            }
        };

        if let Some(err) = resp.get("error") {
            return Err(format!("MCP error: {err}"));
        }
        Ok(resp.get("result").cloned().unwrap_or(Value::Null))
    }

    pub async fn list_tools(&self) -> Result<Vec<Value>, String> {
        let res = self.request("tools/list", json!({})).await?;
        Ok(res
            .get("tools")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default())
    }

    pub async fn call_tool(&self, name: &str, arguments: &Map<String, Value>) -> Result<String, String> {
        let res = self
            .request(
                "tools/call",
                json!({"name": name, "arguments": Value::Object(arguments.clone())}),
            )
            .await?;
        let is_err = res.get("isError").and_then(Value::as_bool).unwrap_or(false);
        let text = if let Some(arr) = res.get("content").and_then(Value::as_array) {
            let parts: Vec<String> = arr
                .iter()
                .map(|item| {
                    if let Some(txt) = item.get("text").and_then(Value::as_str) {
                        txt.to_string()
                    } else {
                        item.to_string()
                    }
                })
                .collect();
            if !parts.is_empty() {
                parts.join("\n")
            } else {
                res.to_string()
            }
        } else {
            res.to_string()
        };
        if is_err {
            Err(text)
        } else {
            Ok(text)
        }
    }

    pub async fn close(&self) {
        if let Some(mut child) = self.child.lock().await.take() {
            let _ = child.kill().await;
        }
    }
}

struct McpToolAdapter {
    registered_name: String,
    remote_name: String,
    description: String,
    schema: Value,
    client: Arc<McpStdioClient>,
}

#[async_trait]
impl Tool for McpToolAdapter {
    fn name(&self) -> &str {
        &self.registered_name
    }
    fn description(&self) -> &str {
        &self.description
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Destructive
    }
    fn parameters_schema(&self) -> Value {
        self.schema.clone()
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        match self.client.call_tool(&self.remote_name, args).await {
            Ok(out) => ok_result(&self.registered_name, out),
            Err(e) => err_result(&self.registered_name, e),
        }
    }
}

pub struct McpManager {
    configs: Vec<McpServerConfig>,
    clients: Mutex<Vec<Arc<McpStdioClient>>>,
}

impl McpManager {
    pub fn new(configs: Vec<McpServerConfig>) -> Self {
        Self {
            configs,
            clients: Mutex::new(Vec::new()),
        }
    }

    pub async fn start(&self, registry: &ToolRegistry) {
        for cfg in &self.configs {
            if !cfg.enabled {
                continue;
            }
            match McpStdioClient::connect(cfg).await {
                Ok(client) => match client.list_tools().await {
                    Ok(tools) => {
                        let count = tools.len();
                        for t in tools {
                            let Some(remote_name) = t.get("name").and_then(Value::as_str) else {
                                continue;
                            };
                            let registered_name = format!(
                                "mcp_{}_{}",
                                sanitize_ident(&cfg.name),
                                sanitize_ident(remote_name)
                            );
                            let desc = t
                                .get("description")
                                .and_then(Value::as_str)
                                .unwrap_or("External MCP tool.")
                                .to_string();
                            let schema = t
                                .get("inputSchema")
                                .cloned()
                                .unwrap_or_else(|| json!({"type": "object", "properties": {}}));
                            registry.register(Arc::new(McpToolAdapter {
                                registered_name,
                                remote_name: remote_name.to_string(),
                                description: desc,
                                schema,
                                client: Arc::clone(&client),
                            }));
                        }
                        info!(server = %cfg.name, tools = count, "Connected MCP server");
                        self.clients.lock().await.push(client);
                    }
                    Err(err) => {
                        warn!(server = %cfg.name, error = %err, "MCP list_tools failed; closing client");
                        client.close().await;
                    }
                },
                Err(err) => {
                    warn!(server = %cfg.name, error = %err, "Failed to connect MCP server");
                }
            }
        }
    }

    pub async fn close(&self) {
        let clients = std::mem::take(&mut *self.clients.lock().await);
        for c in clients {
            c.close().await;
        }
    }
}
