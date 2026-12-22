use crate::tools::registry::ToolRegistry;
use crate::tools::runner::home_dir;
use crate::tools::{arg_bool, arg_i64, arg_str, err_result, ok_result, Tool};
use async_trait::async_trait;
use champo_proto::{current_uid, PermissionTier, ToolResult};
use chrono::{Duration as ChronoDuration, Local, NaiveDate, TimeZone};
use serde_json::{json, Map, Value};
use std::env;
use std::fs;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;
use tokio::time::timeout;
use uuid::Uuid;

pub fn register(registry: &ToolRegistry) {
    registry.register(Arc::new(GetWeatherTool));
    registry.register(Arc::new(GetCalendarEventsTool));
    registry.register(Arc::new(GetAiUsageTool));
    registry.register(Arc::new(TetherAddTimerTool));
    registry.register(Arc::new(TetherAddTaskTool));
    registry.register(Arc::new(TetherStatusTool));
    registry.register(Arc::new(TetherPomodoroTool));
}

struct GetWeatherTool;

#[async_trait]
impl Tool for GetWeatherTool {
    fn name(&self) -> &str {
        "get_weather"
    }
    fn description(&self) -> &str {
        "Get the user's current local weather, feels-like temperature, humidity, hourly rain chances, and 7-day forecast from Quickshell's weather cache."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "include_hourly": {"type": "boolean", "default": true},
                "include_weekly": {"type": "boolean", "default": true}
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let path = home_dir().join(".cache/quickshell/weather/current.json");
        let Ok(raw) = fs::read_to_string(&path) else {
            return err_result(
                self.name(),
                format!("Weather cache not found at {}.", path.display()),
            );
        };
        let Ok(data) = serde_json::from_str::<Value>(&raw) else {
            return err_result(self.name(), "Failed to parse weather cache JSON.");
        };
        let location = data
            .get("location")
            .and_then(Value::as_str)
            .unwrap_or("Unknown location");
        let mut lines = vec![format!("Location: {location}")];
        if let Some(cur) = data.get("current").and_then(Value::as_object) {
            lines.push(format!(
                "Now: {}°C ({}), feels like {}°C, humidity {}%.",
                cur.get("temperature").unwrap_or(&Value::Null),
                cur.get("condition").and_then(Value::as_str).unwrap_or("Unknown"),
                cur.get("apparentTemperature").unwrap_or(&Value::Null),
                cur.get("humidity").unwrap_or(&Value::Null),
            ));
        }
        if arg_bool(args, "include_hourly").unwrap_or(true) {
            if let Some(hourly) = data.get("hourly").and_then(Value::as_array) {
                let slots: Vec<String> = hourly
                    .iter()
                    .take(8)
                    .filter_map(Value::as_object)
                    .map(|h| {
                        format!(
                            "{} {}°C ({}, {}% rain)",
                            h.get("time").and_then(Value::as_str).unwrap_or("?"),
                            h.get("temperature").unwrap_or(&Value::Null),
                            h.get("condition").and_then(Value::as_str).unwrap_or(""),
                            h.get("precipProb").unwrap_or(&json!(0)),
                        )
                    })
                    .collect();
                if !slots.is_empty() {
                    lines.push(format!("Next hours: {}", slots.join("; ")));
                }
            }
        }
        if arg_bool(args, "include_weekly").unwrap_or(true) {
            if let Some(daily) = data.get("daily").and_then(Value::as_array) {
                let days: Vec<String> = daily
                    .iter()
                    .take(7)
                    .filter_map(Value::as_object)
                    .map(|d| {
                        format!(
                            "{}: {}–{}°C ({}, {}% rain)",
                            d.get("dayLabel").and_then(Value::as_str).unwrap_or("?"),
                            d.get("tempMin").unwrap_or(&Value::Null),
                            d.get("tempMax").unwrap_or(&Value::Null),
                            d.get("condition").and_then(Value::as_str).unwrap_or(""),
                            d.get("precipProbMax").unwrap_or(&json!(0)),
                        )
                    })
                    .collect();
                if !days.is_empty() {
                    lines.push(format!("7-day forecast: {}", days.join("; ")));
                }
            }
        }
        ok_result(self.name(), lines.join("\n"))
    }
}

struct GetCalendarEventsTool;

#[async_trait]
impl Tool for GetCalendarEventsTool {
    fn name(&self) -> &str {
        "get_calendar_events"
    }
    fn description(&self) -> &str {
        "Read upcoming calendar events and holidays from Quickshell's calendar-events.json."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "days_ahead": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365},
                "target_date": {"type": ["string", "null"], "description": "Optional YYYY-MM-DD date."}
            }
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let path = home_dir().join(".config/quickshell/data/calendar-events.json");
        let Ok(raw) = fs::read_to_string(&path) else {
            return err_result(
                self.name(),
                format!("Calendar events file not found at {}.", path.display()),
            );
        };
        let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&raw) else {
            return err_result(self.name(), "Invalid calendar-events.json format.");
        };
        let today = Local::now().date_naive();
        if let Some(target) = arg_str(args, "target_date").map(str::trim).filter(|s| !s.is_empty()) {
            if let Some(Value::Array(items)) = map.get(target) {
                let joined: Vec<String> = items.iter().map(|x| x.as_str().unwrap_or(&x.to_string()).to_string()).collect();
                if !joined.is_empty() {
                    return ok_result(self.name(), format!("{target}: {}", joined.join("; ")));
                }
            }
            return ok_result(self.name(), format!("No calendar events or holidays on {target}."));
        }

        let days_ahead = arg_i64(args, "days_ahead").unwrap_or(30).clamp(1, 365);
        let end = today + ChronoDuration::days(days_ahead);
        let mut keys: Vec<&String> = map.keys().collect();
        keys.sort();
        let mut lines = Vec::new();
        for key in keys {
            let Ok(d) = NaiveDate::parse_from_str(key, "%Y-%m-%d") else {
                continue;
            };
            if d >= today && d <= end {
                if let Some(Value::Array(items)) = map.get(key) {
                    let joined: Vec<String> = items
                        .iter()
                        .map(|x| x.as_str().map(ToString::to_string).unwrap_or_else(|| x.to_string()))
                        .collect();
                    if !joined.is_empty() {
                        let label = if d == today {
                            "Today"
                        } else if d == today + ChronoDuration::days(1) {
                            "Tomorrow"
                        } else {
                            key.as_str()
                        };
                        lines.push(format!("- {label} ({key}): {}", joined.join("; ")));
                    }
                }
            }
        }
        if lines.is_empty() {
            return ok_result(
                self.name(),
                format!("No calendar events in the next {days_ahead} days (today is {today})."),
            );
        }
        ok_result(
            self.name(),
            format!("Calendar (today is {today}, next {days_ahead} days):\n{}", lines.join("\n")),
        )
    }
}

struct GetAiUsageTool;

#[async_trait]
impl Tool for GetAiUsageTool {
    fn name(&self) -> &str {
        "get_ai_usage"
    }
    fn description(&self) -> &str {
        "Read remaining AI agent quota percentages from Quickshell's agent-usage cache."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    async fn execute(&self, _args: &Map<String, Value>) -> ToolResult {
        let path = home_dir().join(".cache/quickshell/agent-usage/providers.json");
        let Ok(raw) = fs::read_to_string(&path) else {
            return err_result(
                self.name(),
                format!("AI usage cache not found at {}.", path.display()),
            );
        };
        let Ok(data) = serde_json::from_str::<Value>(&raw) else {
            return err_result(self.name(), "Invalid agent-usage providers.json.");
        };
        let Some(providers) = data.get("providers").and_then(Value::as_array) else {
            return ok_result(self.name(), "No AI usage entries found.");
        };
        let mut lines = Vec::new();
        if let Some(ms) = data.get("updatedAtMs").and_then(Value::as_i64) {
            if let Some(dt) = Local.timestamp_millis_opt(ms).single() {
                lines.push(format!("Updated: {}", dt.format("%Y-%m-%d %H:%M")));
            }
        }
        for p in providers {
            let name = p.get("name").or_else(|| p.get("id")).and_then(Value::as_str).unwrap_or("unknown");
            let rem = p.get("remainingPercent").or_else(|| p.get("percentRemaining"));
            lines.push(format!("- {name}: {}%", rem.unwrap_or(&json!("?"))));
        }
        ok_result(self.name(), lines.join("\n"))
    }
}

// --- Tether Unix Socket Tools ---

fn tether_socket_path() -> PathBuf {
    if let Ok(dir) = env::var("XDG_RUNTIME_DIR") {
        if !dir.trim().is_empty() {
            return PathBuf::from(dir).join("tether.sock");
        }
    }
    PathBuf::from(format!("/run/user/{}/tether.sock", current_uid()))
}

async fn send_tether_op(op: &str, mut fields: Map<String, Value>) -> Result<Value, String> {
    let path = tether_socket_path();
    let stream = timeout(Duration::from_secs(3), UnixStream::connect(&path))
        .await
        .map_err(|_| "Timed out connecting to Tether daemon".to_string())?
        .map_err(|e| format!("Failed to connect to {}: {e}", path.display()))?;
    let (r, mut w) = stream.into_split();
    let req_id = format!("champo-{}", &Uuid::new_v4().simple().to_string()[..8]);
    fields.insert("op".into(), json!(op));
    fields.insert("req_id".into(), json!(req_id));
    let mut line = serde_json::to_string(&Value::Object(fields)).map_err(|e| e.to_string())?;
    line.push('\n');
    w.write_all(line.as_bytes()).await.map_err(|e| e.to_string())?;
    w.flush().await.map_err(|e| e.to_string())?;

    let mut reader = BufReader::new(r);
    let mut buf = String::new();
    timeout(Duration::from_secs(3), async {
        loop {
            buf.clear();
            let n = reader.read_line(&mut buf).await.map_err(|e| e.to_string())?;
            if n == 0 {
                return Err("Tether closed connection before responding.".to_string());
            }
            if buf.len() > 1024 * 1024 {
                return Err("Tether response line exceeded 1 MiB limit.".to_string());
            }
            if let Ok(val) = serde_json::from_str::<Value>(buf.trim()) {
                if val.get("type").and_then(Value::as_str) == Some("response")
                    && val.get("req_id").and_then(Value::as_str) == Some(req_id.as_str())
                {
                    return Ok(val);
                }
            }
        }
    })
    .await
    .map_err(|_| "Timed out waiting for Tether response".to_string())?
}

async fn read_tether_snapshot() -> Result<Value, String> {
    let path = tether_socket_path();
    let stream = timeout(Duration::from_secs(3), UnixStream::connect(&path))
        .await
        .map_err(|_| "Timed out connecting to Tether daemon".to_string())?
        .map_err(|e| format!("Failed to connect to {}: {e}", path.display()))?;
    let mut reader = BufReader::new(stream);
    let mut buf = String::new();
    loop {
        buf.clear();
        let n = timeout(Duration::from_secs(3), reader.read_line(&mut buf))
            .await
            .map_err(|_| "Timed out waiting for Tether snapshot".to_string())?
            .map_err(|e| e.to_string())?;
        if n == 0 {
            return Err("Tether closed connection before sending snapshot.".to_string());
        }
        if let Ok(val) = serde_json::from_str::<Value>(buf.trim()) {
            if val.get("type").and_then(Value::as_str) == Some("snapshot") {
                return Ok(val);
            }
        }
    }
}

struct TetherAddTimerTool;

#[async_trait]
impl Tool for TetherAddTimerTool {
    fn name(&self) -> &str {
        "tether_add_timer"
    }
    fn description(&self) -> &str {
        "Set a countdown timer or timed reminder directly in the Tether desktop timer app."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "duration_seconds": {"type": "integer", "minimum": 1, "maximum": 86400},
                "label": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["timer", "reminder"], "default": "timer"}
            },
            "required": ["duration_seconds"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(secs) = arg_i64(args, "duration_seconds").filter(|&s| (1..=86400).contains(&s)) else {
            return err_result(self.name(), "duration_seconds must be between 1 and 86400.");
        };
        let label = arg_str(args, "label").map(str::trim).unwrap_or("");
        let kind = arg_str(args, "kind").unwrap_or("timer");
        let mut fields = Map::new();
        fields.insert("duration_ms".into(), json!(secs * 1000));
        fields.insert("label".into(), json!(label));
        fields.insert("kind".into(), json!(kind));
        match send_tether_op("timer.add", fields).await {
            Ok(resp) if resp.get("ok").and_then(Value::as_bool) == Some(true) => {
                ok_result(self.name(), format!("Started Tether {kind} for {secs}s ({label})."))
            }
            Ok(resp) => err_result(self.name(), format!("Tether error: {resp}")),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct TetherAddTaskTool;

#[async_trait]
impl Tool for TetherAddTaskTool {
    fn name(&self) -> &str {
        "tether_add_task"
    }
    fn description(&self) -> &str {
        "Add a task to the Tether desktop task list."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "priority": {"type": "integer", "default": 1, "minimum": 0, "maximum": 3},
                "estimated_pomos": {"type": "integer", "default": 1, "minimum": 1, "maximum": 20}
            },
            "required": ["title"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(title) = arg_str(args, "title").map(str::trim).filter(|s| !s.is_empty()) else {
            return err_result(self.name(), "Missing required 'title'.");
        };
        let mut fields = Map::new();
        fields.insert("title".into(), json!(title));
        fields.insert("priority".into(), json!(arg_i64(args, "priority").unwrap_or(1)));
        fields.insert("estimated_pomos".into(), json!(arg_i64(args, "estimated_pomos").unwrap_or(1)));
        match send_tether_op("task.add", fields).await {
            Ok(resp) if resp.get("ok").and_then(Value::as_bool) == Some(true) => {
                ok_result(self.name(), format!("Added Tether task: '{title}'."))
            }
            Ok(resp) => err_result(self.name(), format!("Tether error: {resp}")),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct TetherStatusTool;

#[async_trait]
impl Tool for TetherStatusTool {
    fn name(&self) -> &str {
        "tether_status"
    }
    fn description(&self) -> &str {
        "Read active timers, Pomodoro state, and tasks from the Tether daemon."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::ReadOnly
    }
    fn parameters_schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    async fn execute(&self, _args: &Map<String, Value>) -> ToolResult {
        match read_tether_snapshot().await {
            Ok(snap) => ok_result(
                self.name(),
                serde_json::to_string_pretty(&snap).unwrap_or_else(|_| snap.to_string()),
            ),
            Err(e) => err_result(self.name(), e),
        }
    }
}

struct TetherPomodoroTool;

#[async_trait]
impl Tool for TetherPomodoroTool {
    fn name(&self) -> &str {
        "tether_pomodoro"
    }
    fn description(&self) -> &str {
        "Control Tether's Pomodoro timer: start, pause, resume, stop, or skip."
    }
    fn tier(&self) -> PermissionTier {
        PermissionTier::Reversible
    }
    fn parameters_schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "pause", "resume", "stop", "skip"]}
            },
            "required": ["action"]
        })
    }
    async fn execute(&self, args: &Map<String, Value>) -> ToolResult {
        let Some(action) = arg_str(args, "action") else {
            return err_result(self.name(), "Missing required 'action'.");
        };
        let op = match action {
            "start" => "pomodoro.start",
            "pause" => "pomodoro.pause",
            "resume" => "pomodoro.resume",
            "stop" => "pomodoro.stop",
            "skip" => "pomodoro.skip",
            other => return err_result(self.name(), format!("Unknown pomodoro action: '{other}'")),
        };
        match send_tether_op(op, Map::new()).await {
            Ok(resp) if resp.get("ok").and_then(Value::as_bool) == Some(true) => {
                ok_result(self.name(), format!("Tether Pomodoro '{action}' applied."))
            }
            Ok(resp) => err_result(self.name(), format!("Tether error: {resp}")),
            Err(e) => err_result(self.name(), e),
        }
    }
}
