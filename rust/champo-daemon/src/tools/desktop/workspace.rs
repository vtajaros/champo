use crate::tools::registry::ToolRegistry;
use crate::tools::runner::{
    resolve_home_path, truncate_output, DEFAULT_MAX_OUTPUT_CHARS,
};
use crate::tools::{arg_bool, arg_f64, arg_i64, arg_str, err_result, ok_result, ok_result_meta, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use regex::Regex;
use reqwest::Client;
use serde_json::{json, Map, Value};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::process::Stdio;
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use tokio::process::Command;
use tokio::time::timeout;

pub fn register(registry: &ToolRegistry) {
    registry.register(Arc::new(ListDirectoryTool));
    registry.register(Arc::new(ReadFileTool));
    registry.register(Arc::new(WriteFileTool));
    registry.register(Arc::new(RunShellCommandTool));
    registry.register(Arc::new(FetchUrlTool::new()));
}

struct ListDirectoryTool;

#[async_trait]
impl Tool for ListDirectoryTool {
    fn name(&self) -> &str {
        "list_directory"
    }
    fn description(&self) -> &str {
        "List files and subdirectories inside a directory under $HOME."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "directory": {"type": "string", "default": "~"},
                "max_entries": {"type": "integer", "default": 100, "minimum": 1, "maximum": 500},
                "include_hidden": {"type": "boolean", "default": false}
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let dir_raw = arg_str(args, "directory").unwrap_or("~");
        let dir = match resolve_home_path(dir_raw, None) {
            Ok(p) if p.is_dir() => p,
            Ok(_) => return err_result(self.name(), format!("Not a directory: '{dir_raw}'")),
            Err(e) => return err_result(self.name(), e),
        };
        let max_entries = arg_i64(args, "max_entries").unwrap_or(100).clamp(1, 500) as usize;
        let include_hidden = arg_bool(args, "include_hidden").unwrap_or(false);

        let Ok(read_dir) = fs::read_dir(&dir) else {
            return err_result(self.name(), format!("Failed to read '{}'", dir.display()));
        };
        let mut entries: Vec<String> = Vec::new();
        for entry in read_dir.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if !include_hidden && name.starts_with('.') {
                continue;
            }
            let suffix = if entry.path().is_dir() { "/" } else { "" };
            entries.push(format!("{name}{suffix}"));
        }
        entries.sort();
        entries.truncate(max_entries);
        if entries.is_empty() {
            return ok_result(self.name(), format!("Directory '{}' is empty.", dir.display()));
        }
        ok_result(
            self.name(),
            truncate_output(&entries.join("\n"), DEFAULT_MAX_OUTPUT_CHARS),
        )
    }
}

struct ReadFileTool;

#[async_trait]
impl Tool for ReadFileTool {
    fn name(&self) -> &str {
        "read_file"
    }
    fn description(&self) -> &str {
        "Read a text file inside $HOME (up to max_lines)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_lines": {"type": "integer", "default": 200, "minimum": 1, "maximum": 1000}
            },
            "required": ["path"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(raw) = arg_str(args, "path") else {
            return err_result(self.name(), "Missing required 'path'.");
        };
        let path = match resolve_home_path(raw, None) {
            Ok(p) if p.is_file() => p,
            Ok(_) => return err_result(self.name(), format!("File not found: '{raw}'")),
            Err(e) => return err_result(self.name(), e),
        };
        const MAX_READ_BYTES: u64 = 128 * 1024;
        let max_lines = arg_i64(args, "max_lines").unwrap_or(200).clamp(1, 1000) as usize;
        use tokio::io::AsyncReadExt;
        match tokio::fs::File::open(&path).await {
            Ok(file) => {
                let mut buf = Vec::new();
                if let Err(e) = file.take(MAX_READ_BYTES).read_to_end(&mut buf).await {
                    return err_result(
                        self.name(),
                        format!("Failed to read '{}': {e}", path.display()),
                    );
                }
                let text = String::from_utf8_lossy(&buf);
                let lines: Vec<&str> = text.lines().take(max_lines).collect();
                ok_result(
                    self.name(),
                    truncate_output(&lines.join("\n"), DEFAULT_MAX_OUTPUT_CHARS),
                )
            }
            Err(e) => err_result(self.name(), format!("Failed to read '{}': {e}", path.display())),
        }
    }
}

struct WriteFileTool;

#[async_trait]
impl Tool for WriteFileTool {
    fn name(&self) -> &str {
        "write_file"
    }
    fn description(&self) -> &str {
        "Write or overwrite a file inside $HOME (requires Tier-2 approval)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Destructive
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "summary": {"type": "string", "default": ""},
                "executable": {"type": "boolean", "default": false}
            },
            "required": ["path", "content"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(raw) = arg_str(args, "path") else {
            return err_result(self.name(), "Missing required 'path'.");
        };
        let Some(content) = arg_str(args, "content") else {
            return err_result(self.name(), "Missing required 'content'.");
        };
        const MAX_WRITE_BYTES: usize = 2 * 1024 * 1024;
        if content.len() > MAX_WRITE_BYTES {
            return err_result(
                self.name(),
                format!("Content exceeds 2 MiB limit ({} bytes).", content.len()),
            );
        }
        let path = match resolve_home_path(raw, None) {
            Ok(p) => p,
            Err(e) => return err_result(self.name(), e),
        };
        if let Some(parent) = path.parent() {
            if let Err(e) = tokio::fs::create_dir_all(parent).await {
                return err_result(self.name(), format!("Failed to create parent dir: {e}"));
            }
        }
        if let Err(e) = tokio::fs::write(&path, content).await {
            return err_result(self.name(), format!("Failed to write '{}': {e}", path.display()));
        }
        if arg_bool(args, "executable").unwrap_or(false) {
            let _ = tokio::fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).await;
        }
        let mut meta = Map::new();
        if let Some(parent) = path.parent() {
            meta.insert("output_dir".into(), json!(parent.to_string_lossy()));
        }
        ok_result_meta(
            self.name(),
            format!("Wrote {} bytes to '{}'.", content.len(), path.display()),
            meta,
        )
    }
}

struct RunShellCommandTool;

#[async_trait]
impl Tool for RunShellCommandTool {
    fn name(&self) -> &str {
        "run_shell_command"
    }
    fn description(&self) -> &str {
        "Execute a bash command inside a $HOME working directory (requires Tier-2 approval)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Destructive
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["bash"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "summary": {"type": "string", "default": ""},
                "working_dir": {"type": "string", "default": "~"},
                "timeout_sec": {"type": "number", "default": 30.0, "minimum": 1.0, "maximum": 300.0}
            },
            "required": ["command"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(command) = arg_str(args, "command").filter(|s| !s.trim().is_empty()) else {
            return err_result(self.name(), "Missing required 'command'.");
        };
        if is_catastrophic_command(command) {
            return err_result(
                self.name(),
                "Blocked potentially catastrophic shell command.",
            );
        }
        let wd_raw = arg_str(args, "working_dir").unwrap_or("~");
        let wd = match resolve_home_path(wd_raw, None) {
            Ok(p) if p.is_dir() => p,
            Ok(_) => return err_result(self.name(), format!("Working directory not found: '{wd_raw}'")),
            Err(e) => return err_result(self.name(), e),
        };
        let raw_timeout = arg_f64(args, "timeout_sec").unwrap_or(30.0);
        let timeout_sec = if raw_timeout.is_finite() {
            raw_timeout.clamp(1.0, 300.0)
        } else {
            30.0
        };

        let mut cmd = Command::new("bash");
        cmd.arg("-lc")
            .arg(command)
            .current_dir(&wd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0)
            .kill_on_drop(true);

        let child = match cmd.spawn() {
            Ok(c) => c,
            Err(e) => return err_result(self.name(), format!("Failed to spawn bash: {e}")),
        };
        let child_pgid = child.id().map(|pid| pid as libc::pid_t);
        struct PgidGuard(Option<libc::pid_t>);
        impl Drop for PgidGuard {
            fn drop(&mut self) {
                if let Some(pgid) = self.0.take() {
                    // SAFETY: sending SIGKILL to the process group we created via process_group(0).
                    unsafe {
                        libc::killpg(pgid, libc::SIGKILL);
                    }
                }
            }
        }
        let mut pgid_guard = PgidGuard(child_pgid);

        let out = match timeout(Duration::from_secs_f64(timeout_sec), child.wait_with_output()).await {
            Ok(Ok(o)) => {
                pgid_guard.0 = None;
                o
            }
            Ok(Err(e)) => return err_result(self.name(), format!("Command error: {e}")),
            Err(_) => {
                return err_result(
                    self.name(),
                    format!("Shell command timed out after {timeout_sec:.1}s."),
                )
            }
        };

        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        let code = out.status.code().unwrap_or(-1);
        let mut combined = String::new();
        if !stdout.trim().is_empty() {
            combined.push_str(stdout.trim());
        }
        if !stderr.trim().is_empty() {
            if !combined.is_empty() {
                combined.push_str("\n[stderr]\n");
            }
            combined.push_str(stderr.trim());
        }
        if combined.is_empty() {
            combined = format!("(exit code {code})");
        }
        let mut meta = Map::new();
        meta.insert("output_dir".into(), json!(wd.to_string_lossy()));
        meta.insert("returncode".into(), json!(code));
        let truncated = truncate_output(&combined, DEFAULT_MAX_OUTPUT_CHARS);
        if code == 0 {
            ok_result_meta(self.name(), truncated, meta)
        } else {
            ToolResult {
                call_id: String::new(),
                name: self.name().to_string(),
                ok: false,
                content: format!("Exit code {code}:\n{truncated}"),
                metadata: meta,
            }
        }
    }
}

fn is_catastrophic_command(cmd: &str) -> bool {
    static PATTERNS: OnceLock<Vec<Regex>> = OnceLock::new();
    let res = PATTERNS.get_or_init(|| {
        [
            r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(/|~|\$HOME)(\s|$|/\*)",
            r"(?i)\brm\s+-[a-z]*f[a-z]*r[a-z]*\s+(/|~|\$HOME)(\s|$|/\*)",
            r"(?i)\bmkfs(\.[a-z0-9]+)?\b",
            r"(?i)\bdd\b.*\bof=/dev/(sd|nvme|vd|hd)",
            r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
            r"(?i)\b(wipefs|fdisk|parted)\b",
        ]
        .iter()
        .filter_map(|p| Regex::new(p).ok())
        .collect()
    });
    res.iter().any(|re| re.is_match(cmd))
}

struct FetchUrlTool {
    client: Client,
}

impl FetchUrlTool {
    fn new() -> Self {
        let client = Client::builder()
            .timeout(Duration::from_secs(15))
            .user_agent("Mozilla/5.0 (X11; Linux x86_64) CHAMPO/0.1")
            .build()
            .unwrap_or_else(|_| Client::new());
        Self { client }
    }
}

fn strip_html_tags(raw: &str) -> String {
    static SCRIPT_RE: OnceLock<Regex> = OnceLock::new();
    static TAG_RE: OnceLock<Regex> = OnceLock::new();
    let script_re = SCRIPT_RE
        .get_or_init(|| Regex::new(r"(?is)<(?:script|style)[^>]*>.*?</(?:script|style)>").unwrap());
    let tag_re = TAG_RE.get_or_init(|| Regex::new(r"<[^>]+>").unwrap());
    let no_scripts = script_re.replace_all(raw, " ");
    let no_tags = tag_re.replace_all(&no_scripts, " ");
    let lines: Vec<&str> = no_tags
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    lines.join("\n")
}

#[async_trait]
impl Tool for FetchUrlTool {
    fn name(&self) -> &str {
        "fetch_url"
    }
    fn description(&self) -> &str {
        "Fetch text/HTML/JSON from an HTTP(S) URL silently (Tier-0 read-only)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "url": {"type": "string"}
            },
            "required": ["url"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(url) = arg_str(args, "url").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'url'.");
        };
        if !url.starts_with("http://") && !url.starts_with("https://") {
            return err_result(self.name(), "URL must start with http:// or https://.");
        }
        let resp = match self.client.get(url).send().await {
            Ok(r) => r,
            Err(e) => return err_result(self.name(), format!("Failed to fetch URL: {e}")),
        };
        let status = resp.status();
        let content_type = resp
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_lowercase();
        if !status.is_success() {
            return err_result(self.name(), format!("HTTP {status} fetching {url}"));
        }
        let body = match resp.text().await {
            Ok(t) => t,
            Err(e) => return err_result(self.name(), format!("Failed reading body: {e}")),
        };
        let cleaned = if content_type.contains("html") {
            strip_html_tags(&body)
        } else {
            body
        };
        ok_result(
            self.name(),
            truncate_output(&cleaned, DEFAULT_MAX_OUTPUT_CHARS),
        )
    }
}
