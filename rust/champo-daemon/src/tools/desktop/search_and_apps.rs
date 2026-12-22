use crate::tools::registry::ToolRegistry;
use crate::tools::runner::{
    resolve_home_path, run_exec, truncate_output, DEFAULT_MAX_OUTPUT_CHARS, DEFAULT_TIMEOUT_SEC,
};
use crate::tools::{arg_bool, arg_i64, arg_str, err_result, ok_result, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use serde_json::{json, Map, Value};
use std::sync::Arc;

pub fn register(registry: &ToolRegistry) {
    registry.register(Arc::new(FindFilesTool));
    registry.register(Arc::new(SearchTextTool));
    registry.register(Arc::new(LaunchAppTool));
    registry.register(Arc::new(WebSearchTool));
    registry.register(Arc::new(ConvertMediaTool));
}

struct FindFilesTool;

#[async_trait]
impl Tool for FindFilesTool {
    fn name(&self) -> &str {
        "find_files"
    }
    fn description(&self) -> &str {
        "Find files matching a pattern inside $HOME using fd."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["fd"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "directory": {"type": "string", "default": "~"},
                "extension": {"type": ["string", "null"]},
                "max_results": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200}
            },
            "required": ["pattern"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(pattern) = arg_str(args, "pattern").filter(|s| !s.trim().is_empty()) else {
            return err_result(self.name(), "Missing required 'pattern'.");
        };
        let dir_raw = arg_str(args, "directory").unwrap_or("~");
        let dir = match resolve_home_path(dir_raw, None) {
            Ok(p) => p,
            Err(e) => return err_result(self.name(), e),
        };
        let max_res = arg_i64(args, "max_results").unwrap_or(50).clamp(1, 200).to_string();
        let dir_str = dir.to_string_lossy().into_owned();
        let mut argv = vec!["fd", "--max-results", &max_res];
        if let Some(ext) = arg_str(args, "extension").filter(|s| !s.trim().is_empty()) {
            argv.push("-e");
            argv.push(ext);
        }
        argv.push(pattern);
        argv.push(&dir_str);

        match run_exec(&argv, None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => {
                let out = r.stdout.trim();
                ok_result(
                    self.name(),
                    if out.is_empty() {
                        format!("No files matched '{pattern}'.")
                    } else {
                        truncate_output(out, DEFAULT_MAX_OUTPUT_CHARS)
                    },
                )
            }
            Ok(r) => err_result(self.name(), format!("fd failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct SearchTextTool;

#[async_trait]
impl Tool for SearchTextTool {
    fn name(&self) -> &str {
        "search_text"
    }
    fn description(&self) -> &str {
        "Search file contents inside $HOME using ripgrep (rg)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["rg"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "directory": {"type": "string", "default": "~"},
                "glob": {"type": ["string", "null"]},
                "max_results": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200}
            },
            "required": ["pattern"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(pattern) = arg_str(args, "pattern").filter(|s| !s.trim().is_empty()) else {
            return err_result(self.name(), "Missing required 'pattern'.");
        };
        let dir_raw = arg_str(args, "directory").unwrap_or("~");
        let dir = match resolve_home_path(dir_raw, None) {
            Ok(p) => p,
            Err(e) => return err_result(self.name(), e),
        };
        let max_res = arg_i64(args, "max_results").unwrap_or(50).clamp(1, 200) as usize;
        let dir_str = dir.to_string_lossy().into_owned();
        let mut argv = vec!["rg", "-n", "--no-heading", "--max-count", "5"];
        if let Some(g) = arg_str(args, "glob").filter(|s| !s.trim().is_empty()) {
            argv.push("-g");
            argv.push(g);
        }
        argv.push(pattern);
        argv.push(&dir_str);

        match run_exec(&argv, None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 || r.returncode == 1 => {
                let lines: Vec<&str> = r.stdout.lines().take(max_res).collect();
                if lines.is_empty() {
                    ok_result(self.name(), format!("No matches found for '{pattern}'."))
                } else {
                    ok_result(
                        self.name(),
                        truncate_output(&lines.join("\n"), DEFAULT_MAX_OUTPUT_CHARS),
                    )
                }
            }
            Ok(r) => err_result(self.name(), format!("rg failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct LaunchAppTool;

#[async_trait]
impl Tool for LaunchAppTool {
    fn name(&self) -> &str {
        "launch_app"
    }
    fn description(&self) -> &str {
        "Launch a desktop application by .desktop ID or name using gtk-launch (optionally on a specific Hyprland workspace)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["gtk-launch"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "app_name": {"type": "string"},
                "workspace": {"type": ["integer", "null"], "minimum": 1, "maximum": 20},
                "silent": {"type": "boolean", "default": false}
            },
            "required": ["app_name"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(app_name) = arg_str(args, "app_name").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'app_name'.");
        };
        let workspace = arg_i64(args, "workspace");
        let silent = arg_bool(args, "silent").unwrap_or(false);

        if let Some(ws) = workspace.filter(|&w| (1..=20).contains(&w)) {
            let rule = if silent {
                format!("[workspace {ws} silent] gtk-launch {app_name}")
            } else {
                format!("[workspace {ws}] gtk-launch {app_name}")
            };
            match run_exec(&["hyprctl", "dispatch", "exec", &rule], None, DEFAULT_TIMEOUT_SEC).await {
                Ok(r) if r.returncode == 0 => {
                    return ok_result(self.name(), format!("Launched '{app_name}' on workspace {ws}."));
                }
                Ok(r) => return err_result(self.name(), format!("Failed to launch '{app_name}': {}", r.stderr.trim())),
                Err(e) => return err_result(self.name(), e),
            }
        }

        match run_exec(&["gtk-launch", app_name], None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => ok_result(self.name(), format!("Launched '{app_name}'.")),
            Ok(r) => err_result(self.name(), format!("gtk-launch failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct WebSearchTool;

fn percent_encode_query(q: &str) -> String {
    let mut out = String::with_capacity(q.len() * 2);
    for b in q.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char);
            }
            b' ' => out.push('+'),
            other => out.push_str(&format!("%{:02X}", other)),
        }
    }
    out
}

#[async_trait]
impl Tool for WebSearchTool {
    fn name(&self) -> &str {
        "web_search"
    }
    fn description(&self) -> &str {
        "Open a web search query or direct URL in Firefox (requires Tier-2 approval)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Destructive
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["firefox"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "query": {"type": ["string", "null"]},
                "url": {"type": ["string", "null"]},
                "engine": {"type": "string", "enum": ["google", "duckduckgo", "youtube", "github", "archwiki"], "default": "google"},
                "workspace": {"type": ["integer", "null"], "minimum": 1, "maximum": 20},
                "summary": {"type": "string", "default": ""}
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let target_url = if let Some(u) = arg_str(args, "url").map(str::trim).filter(|s| !s.is_empty()) {
            if !u.starts_with("http://") && !u.starts_with("https://") {
                return err_result(self.name(), "URL must start with http:// or https://");
            }
            u.to_string()
        } else if let Some(q) = arg_str(args, "query").map(str::trim).filter(|s| !s.is_empty()) {
            let enc = percent_encode_query(q);
            match arg_str(args, "engine").unwrap_or("google") {
                "duckduckgo" => format!("https://duckduckgo.com/?q={enc}"),
                "youtube" => format!("https://www.youtube.com/results?search_query={enc}"),
                "github" => format!("https://github.com/search?q={enc}"),
                "archwiki" => format!("https://wiki.archlinux.org/index.php?search={enc}"),
                _ => format!("https://www.google.com/search?q={enc}"),
            }
        } else {
            return err_result(self.name(), "Provide either 'query' or 'url'.");
        };

        let mut cmd = tokio::process::Command::new("firefox");
        cmd.arg("--new-tab")
            .arg(&target_url)
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        match cmd.spawn() {
            Ok(_) => ok_result(self.name(), format!("Opened {target_url} in Firefox.")),
            Err(e) => err_result(self.name(), format!("Failed to launch firefox: {e}")),
        }
    }
}

struct ConvertMediaTool;

#[async_trait]
impl Tool for ConvertMediaTool {
    fn name(&self) -> &str {
        "convert_media"
    }
    fn description(&self) -> &str {
        "Convert audio/video media files inside $HOME using ffmpeg presets (mp3, wav, mp4, webm, gif)."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Destructive
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["ffmpeg"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "input_path": {"type": "string"},
                "output_path": {"type": "string"},
                "preset": {"type": "string", "enum": ["mp3", "wav", "mp4", "webm", "gif"]}
            },
            "required": ["input_path", "output_path", "preset"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(in_raw) = arg_str(args, "input_path") else {
            return err_result(self.name(), "Missing required 'input_path'.");
        };
        let Some(out_raw) = arg_str(args, "output_path") else {
            return err_result(self.name(), "Missing required 'output_path'.");
        };
        let Some(preset) = arg_str(args, "preset") else {
            return err_result(self.name(), "Missing required 'preset'.");
        };
        let in_path = match resolve_home_path(in_raw, None) {
            Ok(p) if p.is_file() => p,
            Ok(_) => return err_result(self.name(), format!("Input file not found: '{in_raw}'")),
            Err(e) => return err_result(self.name(), e),
        };
        let out_path = match resolve_home_path(out_raw, None) {
            Ok(p) => p,
            Err(e) => return err_result(self.name(), e),
        };
        let in_str = in_path.to_string_lossy().into_owned();
        let out_str = out_path.to_string_lossy().into_owned();
        let argv: Vec<&str> = match preset {
            "mp3" => vec!["ffmpeg", "-y", "-i", &in_str, "-vn", "-q:a", "2", &out_str],
            "wav" => vec!["ffmpeg", "-y", "-i", &in_str, "-vn", "-acodec", "pcm_s16le", &out_str],
            "mp4" => vec!["ffmpeg", "-y", "-i", &in_str, "-c:v", "libx264", "-c:a", "aac", &out_str],
            "webm" => vec!["ffmpeg", "-y", "-i", &in_str, "-c:v", "libvpx-vp9", "-c:a", "libopus", &out_str],
            "gif" => vec!["ffmpeg", "-y", "-i", &in_str, "-vf", "fps=12,scale=640:-1:flags=lanczos", &out_str],
            other => return err_result(self.name(), format!("Unsupported preset: '{other}'")),
        };
        match run_exec(&argv, None, 120.0).await {
            Ok(r) if r.returncode == 0 => {
                ok_result(self.name(), format!("Converted '{}' -> '{}' ({preset}).", in_path.display(), out_path.display()))
            }
            Ok(r) => err_result(self.name(), format!("ffmpeg failed: {}", truncate_output(&r.stderr, 800))),
            Err(e) => err_result(self.name(), e),
        }
    }
}
