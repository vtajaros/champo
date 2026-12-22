use crate::tools::registry::ToolRegistry;
use crate::tools::{arg_str, err_result, ok_result_meta, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use chrono::{Local, Utc};
use chrono_tz::Tz;
use serde_json::{json, Map, Value};
use std::fs;
use std::sync::Arc;

pub fn register_builtin_tools(registry: &ToolRegistry) {
    registry.register(Arc::new(GetCurrentTimeTool));
    registry.register(Arc::new(GetSystemSummaryTool));
    registry.register(Arc::new(DryRunAdminActionTool));
}

pub struct GetCurrentTimeTool;

#[async_trait]
impl Tool for GetCurrentTimeTool {
    fn name(&self) -> &str {
        "get_current_time"
    }
    fn description(&self) -> &str {
        "Get the current date and time in ISO-8601 and human-readable format for the local timezone or a requested IANA timezone."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "timezone": {
                    "type": ["string", "null"],
                    "description": "Optional IANA timezone name (e.g., 'UTC', 'Asia/Manila', 'America/New_York'). Omit to use the local system timezone."
                }
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        if let Some(tz_raw) = arg_str(args, "timezone") {
            let trimmed = tz_raw.trim();
            if trimmed.is_empty() {
                return err_result(
                    self.name(),
                    "Timezone must be a non-empty IANA timezone name or null.",
                );
            }
            let Ok(tz) = trimmed.parse::<Tz>() else {
                return err_result(
                    self.name(),
                    format!("Unknown or invalid IANA timezone: '{trimmed}'"),
                );
            };
            let now = Utc::now().with_timezone(&tz);
            let iso = now.format("%Y-%m-%dT%H:%M:%S%:z").to_string();
            let human = now.format("%A, %B %d, %Y %H:%M:%S %Z").to_string();
            let mut meta = Map::new();
            meta.insert("iso".into(), json!(iso));
            meta.insert("human".into(), json!(human));
            meta.insert("timezone".into(), json!(trimmed));
            return ok_result_meta(self.name(), format!("{iso} ({human})"), meta);
        }

        let now = Local::now();
        let iso = now.format("%Y-%m-%dT%H:%M:%S%:z").to_string();
        let human = now.format("%A, %B %d, %Y %H:%M:%S %Z").to_string();
        let mut meta = Map::new();
        meta.insert("iso".into(), json!(iso));
        meta.insert("human".into(), json!(human));
        meta.insert("timezone".into(), json!("local"));
        ok_result_meta(self.name(), format!("{iso} ({human})"), meta)
    }
}

pub struct GetSystemSummaryTool;

fn format_uptime(seconds: u64) -> String {
    let days = seconds / 86_400;
    let rem = seconds % 86_400;
    let hours = rem / 3_600;
    let rem = rem % 3_600;
    let minutes = rem / 60;
    let secs = rem % 60;
    let mut parts = Vec::new();
    if days > 0 {
        parts.push(format!("{days}d"));
    }
    if hours > 0 || days > 0 {
        parts.push(format!("{hours}h"));
    }
    if minutes > 0 || hours > 0 || days > 0 {
        parts.push(format!("{minutes}m"));
    } else {
        parts.push(format!("{secs}s"));
    }
    parts.join(" ")
}

fn read_proc_mem_mb() -> (u64, u64, f64) {
    let Ok(text) = fs::read_to_string("/proc/meminfo") else {
        return (0, 0, 0.0);
    };
    let mut total_kb = 0u64;
    let mut avail_kb = 0u64;
    for line in text.lines() {
        if let Some(rest) = line.strip_prefix("MemTotal:") {
            total_kb = rest.split_whitespace().next().and_then(|s| s.parse().ok()).unwrap_or(0);
        } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
            avail_kb = rest.split_whitespace().next().and_then(|s| s.parse().ok()).unwrap_or(0);
        }
    }
    let used_kb = total_kb.saturating_sub(avail_kb);
    let pct = if total_kb > 0 {
        (used_kb as f64 / total_kb as f64) * 100.0
    } else {
        0.0
    };
    (used_kb / 1024, total_kb / 1024, pct)
}

fn read_proc_uptime_sec() -> u64 {
    fs::read_to_string("/proc/uptime")
        .ok()
        .and_then(|s| s.split_whitespace().next()?.parse::<f64>().ok())
        .map(|f| f.max(0.0) as u64)
        .unwrap_or(0)
}

fn read_load_cpu_pct() -> f64 {
    let Ok(loadavg) = fs::read_to_string("/proc/loadavg") else {
        return 0.0;
    };
    let load1 = loadavg
        .split_whitespace()
        .next()
        .and_then(|s| s.parse::<f64>().ok())
        .unwrap_or(0.0);
    let cpus = std::thread::available_parallelism()
        .map(|n| n.get() as f64)
        .unwrap_or(1.0);
    ((load1 / cpus) * 100.0).clamp(0.0, 100.0)
}

fn read_kernel_release() -> String {
    fs::read_to_string("/proc/sys/kernel/osrelease")
        .map(|s| s.trim().to_string())
        .unwrap_or_else(|_| "unknown".to_string())
}

#[async_trait]
impl Tool for GetSystemSummaryTool {
    fn name(&self) -> &str {
        "get_system_summary"
    }
    fn description(&self) -> &str {
        "Return a read-only summary of the host operating system, kernel version, CPU usage percentage, RAM usage in MB, and system uptime."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    async fn execute(&self, _args: &Map<String, Value>) -> ToolResult {
        let os_name = "Linux";
        let kernel = read_kernel_release();
        let arch = std::env::consts::ARCH;
        let cpu_pct = read_load_cpu_pct();
        let (ram_used_mb, ram_total_mb, ram_pct) = read_proc_mem_mb();
        let uptime_sec = read_proc_uptime_sec();
        let uptime_human = format_uptime(uptime_sec);

        let content = format!(
            "OS: {os_name} {kernel} ({arch}) | CPU: {cpu_pct:.1}% | RAM: {ram_used_mb} / {ram_total_mb} MB ({ram_pct:.1}%) | Uptime: {uptime_human}"
        );
        let mut meta = Map::new();
        meta.insert("os".into(), json!(os_name));
        meta.insert("kernel".into(), json!(kernel));
        meta.insert("arch".into(), json!(arch));
        meta.insert("cpu_percent".into(), json!(cpu_pct));
        meta.insert("ram_used_mb".into(), json!(ram_used_mb));
        meta.insert("ram_total_mb".into(), json!(ram_total_mb));
        meta.insert("ram_percent".into(), json!(ram_pct));
        meta.insert("uptime_seconds".into(), json!(uptime_sec));
        ok_result_meta(self.name(), content, meta)
    }
}

pub struct DryRunAdminActionTool;

#[async_trait]
impl Tool for DryRunAdminActionTool {
    fn name(&self) -> &str {
        "dry_run_admin_action"
    }
    fn description(&self) -> &str {
        "Dev-only dry-run tool to verify Tier-2 approval flow."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Destructive
    }
    fn dev_only(&self) -> bool {
        true
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Logical target identifier for the simulated administrative action."}
            },
            "required": ["target"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(target) = arg_str(args, "target").filter(|s| !s.trim().is_empty()) else {
            return err_result(self.name(), "Missing required 'target' argument.");
        };
        let mut meta = Map::new();
        meta.insert("target".into(), json!(target));
        meta.insert("dry_run".into(), json!(true));
        ok_result_meta(
            self.name(),
            format!("Dry-run admin action confirmed for target '{target}' (no side effects performed)."),
            meta,
        )
    }
}
