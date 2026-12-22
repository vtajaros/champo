use crate::tools::registry::ToolRegistry;
use crate::tools::runner::{run_exec, truncate_output, DEFAULT_MAX_OUTPUT_CHARS, DEFAULT_TIMEOUT_SEC};
use crate::tools::{arg_i64, arg_str, err_result, ok_result, Tool};
use async_trait::async_trait;
use champo_proto::{PermissionTier, ToolResult};
use serde_json::{json, Map, Value};
use std::sync::Arc;

pub fn register(registry: &ToolRegistry) {
    registry.register(Arc::new(ControlVolumeTool));
    registry.register(Arc::new(ControlMediaTool));
    registry.register(Arc::new(ControlBrightnessTool));
    registry.register(Arc::new(SendNotificationTool));
    registry.register(Arc::new(ClipboardReadTool));
    registry.register(Arc::new(ClipboardWriteTool));
}

struct ControlVolumeTool;

#[async_trait]
impl Tool for ControlVolumeTool {
    fn name(&self) -> &str {
        "control_volume"
    }
    fn description(&self) -> &str {
        "Get or adjust system audio output volume via WirePlumber (wpctl): get, set, up, down, mute, unmute, toggle_mute."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["wpctl"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "up", "down", "mute", "unmute", "toggle_mute"]},
                "percent": {"type": ["integer", "null"], "minimum": 0, "maximum": 150}
            },
            "required": ["action"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(action) = arg_str(args, "action") else {
            return err_result(self.name(), "Missing required 'action'.");
        };
        let pct = arg_i64(args, "percent").unwrap_or(5).clamp(0, 150);
        let pct_str;
        let argv: Vec<&str> = match action {
            "get" => vec!["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
            "set" => {
                pct_str = format!("{pct}%");
                vec!["wpctl", "set-volume", "-l", "1.5", "@DEFAULT_AUDIO_SINK@", &pct_str]
            }
            "up" => {
                pct_str = format!("{pct}%+");
                vec!["wpctl", "set-volume", "-l", "1.5", "@DEFAULT_AUDIO_SINK@", &pct_str]
            }
            "down" => {
                pct_str = format!("{pct}%-");
                vec!["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", &pct_str]
            }
            "mute" => vec!["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"],
            "unmute" => vec!["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"],
            "toggle_mute" => vec!["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"],
            other => return err_result(self.name(), format!("Unsupported volume action: '{other}'")),
        };
        match run_exec(&argv, None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => {
                let out = r.stdout.trim();
                ok_result(
                    self.name(),
                    if out.is_empty() {
                        format!("Volume action '{action}' applied.")
                    } else {
                        out.to_string()
                    },
                )
            }
            Ok(r) => err_result(self.name(), format!("wpctl failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct ControlMediaTool;

#[async_trait]
impl Tool for ControlMediaTool {
    fn name(&self) -> &str {
        "control_media"
    }
    fn description(&self) -> &str {
        "Control MPRIS media playback via playerctl: play, pause, play_pause, next, previous, stop, status."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["playerctl"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["play", "pause", "play_pause", "next", "previous", "stop", "status"]}
            },
            "required": ["action"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(action) = arg_str(args, "action") else {
            return err_result(self.name(), "Missing required 'action'.");
        };
        let sub = match action {
            "play" => "play",
            "pause" => "pause",
            "play_pause" => "play-pause",
            "next" => "next",
            "previous" => "previous",
            "stop" => "stop",
            "status" => "metadata",
            other => return err_result(self.name(), format!("Unsupported media action: '{other}'")),
        };
        let argv = if sub == "metadata" {
            vec!["playerctl", "metadata", "--format", "{{status}}: {{artist}} - {{title}}"]
        } else {
            vec!["playerctl", sub]
        };
        match run_exec(&argv, None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => {
                let out = r.stdout.trim();
                ok_result(
                    self.name(),
                    if out.is_empty() {
                        format!("Media '{action}' executed.")
                    } else {
                        out.to_string()
                    },
                )
            }
            Ok(r) => err_result(self.name(), format!("playerctl failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct ControlBrightnessTool;

#[async_trait]
impl Tool for ControlBrightnessTool {
    fn name(&self) -> &str {
        "control_brightness"
    }
    fn description(&self) -> &str {
        "Get or adjust display backlight brightness via brightnessctl: get, set, up, down."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["brightnessctl"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "up", "down"]},
                "percent": {"type": ["integer", "null"], "minimum": 1, "maximum": 100}
            },
            "required": ["action"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(action) = arg_str(args, "action") else {
            return err_result(self.name(), "Missing required 'action'.");
        };
        let pct = arg_i64(args, "percent").unwrap_or(10).clamp(1, 100);
        let arg_val;
        let argv: Vec<&str> = match action {
            "get" => vec!["brightnessctl", "info"],
            "set" => {
                arg_val = format!("{pct}%");
                vec!["brightnessctl", "set", &arg_val]
            }
            "up" => {
                arg_val = format!("{pct}%+");
                vec!["brightnessctl", "set", &arg_val]
            }
            "down" => {
                arg_val = format!("{pct}%-");
                vec!["brightnessctl", "set", &arg_val]
            }
            other => return err_result(self.name(), format!("Unsupported brightness action: '{other}'")),
        };
        match run_exec(&argv, None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => ok_result(self.name(), r.stdout.trim().to_string()),
            Ok(r) => err_result(self.name(), format!("brightnessctl failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct SendNotificationTool;

#[async_trait]
impl Tool for SendNotificationTool {
    fn name(&self) -> &str {
        "send_notification"
    }
    fn description(&self) -> &str {
        "Send a desktop notification via notify-send."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["notify-send"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string", "default": ""},
                "urgency": {"type": "string", "enum": ["low", "normal", "critical"], "default": "normal"}
            },
            "required": ["title"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(title) = arg_str(args, "title").filter(|s| !s.trim().is_empty()) else {
            return err_result(self.name(), "Missing required 'title'.");
        };
        let body = arg_str(args, "body").unwrap_or("");
        let urgency = arg_str(args, "urgency").unwrap_or("normal");
        if !matches!(urgency, "low" | "normal" | "critical") {
            return err_result(
                self.name(),
                format!("Invalid urgency '{urgency}': must be low, normal, or critical."),
            );
        }
        match run_exec(
            &["notify-send", "-a", "Champo", "-u", urgency, "--", title, body],
            None,
            DEFAULT_TIMEOUT_SEC,
        )
        .await
        {
            Ok(r) if r.returncode == 0 => ok_result(self.name(), format!("Sent notification: '{title}'.")),
            Ok(r) => err_result(self.name(), format!("notify-send failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct ClipboardReadTool;

#[async_trait]
impl Tool for ClipboardReadTool {
    fn name(&self) -> &str {
        "clipboard_read"
    }
    fn description(&self) -> &str {
        "Read the current Wayland clipboard text via wl-paste."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["wl-paste"]
    }
    fn parameters_schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    async fn execute(&self, _args: &Map<String, Value>) -> ToolResult {
        match run_exec(&["wl-paste", "--no-newline"], None, DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => ok_result(
                self.name(),
                truncate_output(&r.stdout, DEFAULT_MAX_OUTPUT_CHARS),
            ),
            Ok(r) => err_result(self.name(), format!("wl-paste failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct ClipboardWriteTool;

#[async_trait]
impl Tool for ClipboardWriteTool {
    fn name(&self) -> &str {
        "clipboard_write"
    }
    fn description(&self) -> &str {
        "Copy text to the Wayland clipboard via wl-copy."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn required_binaries(&self) -> &'static [&'static str] {
        &["wl-copy"]
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "text": {"type": "string"}
            },
            "required": ["text"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(text) = arg_str(args, "text") else {
            return err_result(self.name(), "Missing required 'text'.");
        };
        match run_exec(&["wl-copy"], Some(text.as_bytes()), DEFAULT_TIMEOUT_SEC).await {
            Ok(r) if r.returncode == 0 => {
                ok_result(self.name(), format!("Copied {} chars to clipboard.", text.chars().count()))
            }
            Ok(r) => err_result(self.name(), format!("wl-copy failed: {}", r.stderr.trim())),
            Err(e) => err_result(self.name(), e),
        }
    }
}
