use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::BTreeMap;

/// Authoritative backend finite state machine states (`docs/SOCKET_CONTRACT.md` §3.3).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum AssistantState {
    Idle,
    Listening,
    Processing,
    Speaking,
    Executing,
    Error,
}

impl AssistantState {
    pub fn as_wire(&self) -> &'static str {
        match self {
            Self::Idle => "IDLE",
            Self::Listening => "LISTENING",
            Self::Processing => "PROCESSING",
            Self::Speaking => "SPEAKING",
            Self::Executing => "EXECUTING",
            Self::Error => "ERROR",
        }
    }

    pub fn from_wire(s: &str) -> Option<Self> {
        match s {
            "IDLE" => Some(Self::Idle),
            "LISTENING" => Some(Self::Listening),
            "PROCESSING" => Some(Self::Processing),
            "SPEAKING" => Some(Self::Speaking),
            "EXECUTING" => Some(Self::Executing),
            "ERROR" => Some(Self::Error),
            _ => None,
        }
    }
}

/// Normalized conversation message roles.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Role {
    System,
    User,
    Assistant,
    Tool,
}

impl Role {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::System => "system",
            Self::User => "user",
            Self::Assistant => "assistant",
            Self::Tool => "tool",
        }
    }

    pub fn from_db(s: &str) -> Option<Self> {
        match s {
            "system" => Some(Self::System),
            "user" => Some(Self::User),
            "assistant" => Some(Self::Assistant),
            "tool" => Some(Self::Tool),
            _ => None,
        }
    }
}

/// Three-tier defense-in-depth tool permission levels.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum PermissionTier {
    ReadOnly = 0,
    Reversible = 1,
    Destructive = 2,
}

impl PermissionTier {
    pub fn as_u8(&self) -> u8 {
        *self as u8
    }
}

/// Provider routing strategy.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RoutingMode {
    Manual,
    Auto,
}

impl RoutingMode {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Manual => "manual",
            Self::Auto => "auto",
        }
    }
}

/// Cross-provider conversation history policy.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ContextTransferPolicy {
    Ask,
    Isolated,
    CarryOver,
}

impl ContextTransferPolicy {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Ask => "ask",
            Self::Isolated => "isolated",
            Self::CarryOver => "carry_over",
        }
    }
}

/// Reasoning depth option for models supporting `thinking_level`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ThinkingLevel {
    Minimal,
    Low,
    Medium,
    High,
}

impl ThinkingLevel {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Minimal => "minimal",
            Self::Low => "low",
            Self::Medium => "medium",
            Self::High => "high",
        }
    }
}

/// STT engine routing preference.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SttMode {
    Auto,
    Local,
    Groq,
}

impl SttMode {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Local => "local",
            Self::Groq => "groq",
        }
    }
}

/// Normalized tool invocation emitted by an AI provider.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub arguments: Map<String, Value>,
    #[serde(default)]
    pub provider_metadata: Map<String, Value>,
}

/// Normalized outcome of executing a tool call.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolResult {
    pub call_id: String,
    pub name: String,
    pub ok: bool,
    pub content: String,
    #[serde(default)]
    pub metadata: Map<String, Value>,
}

/// Long pasted text block grouped as a chip in the composer.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PastedTextAttachment {
    #[serde(default)]
    pub id: String,
    #[serde(default = "default_pasted_title")]
    pub title: String,
    pub content: String,
    #[serde(default)]
    pub char_count: usize,
    #[serde(default)]
    pub line_count: usize,
}

fn default_pasted_title() -> String {
    "Pasted text".to_string()
}

/// Local image file attached to a user turn for vision analysis.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ImageAttachment {
    #[serde(default)]
    pub id: String,
    pub path: String,
    #[serde(default = "default_image_mime")]
    pub mime_type: String,
    #[serde(default = "default_image_name")]
    pub name: String,
    #[serde(default)]
    pub width: u32,
    #[serde(default)]
    pub height: u32,
}

fn default_image_mime() -> String {
    "image/png".to_string()
}

fn default_image_name() -> String {
    "image.png".to_string()
}

/// Discriminated union of chat attachments matching `ChatAttachment` in Python.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ChatAttachment {
    PastedText(PastedTextAttachment),
    Image(ImageAttachment),
}

/// Provider-agnostic conversation message with monotonic per-session ordering.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Message {
    pub id: String,
    pub session_id: String,
    #[serde(default)]
    pub seq: i64,
    pub role: Role,
    #[serde(default)]
    pub content: String,
    #[serde(default)]
    pub tool_calls: Vec<ToolCall>,
    #[serde(default)]
    pub tool_result: Option<ToolResult>,
    #[serde(default)]
    pub provider: Option<String>,
    #[serde(default)]
    pub model: Option<String>,
    pub created_at_ms: i64,
    #[serde(default)]
    pub attachments: Vec<Value>,
    #[serde(default)]
    pub provider_metadata: Map<String, Value>,
}

impl Message {
    /// Return user text expanded with any `pasted_text` attachments for model input.
    pub fn rendered_user_text(&self) -> String {
        let mut parts = Vec::new();
        let base = self.content.trim();
        if !base.is_empty() {
            parts.push(base.to_string());
        }
        for att in &self.attachments {
            let Some(obj) = att.as_object() else {
                continue;
            };
            if obj.get("type").and_then(Value::as_str) != Some("pasted_text") {
                continue;
            }
            let body = obj
                .get("content")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            if body.is_empty() {
                continue;
            }
            let title = obj
                .get("title")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or("Pasted text");
            let line_count = obj.get("line_count").and_then(Value::as_u64).unwrap_or(0);
            let header = if line_count > 0 {
                format!("--- {title} ({line_count} lines) ---")
            } else {
                format!("--- {title} ---")
            };
            parts.push(format!("{header}\n{body}\n--- End {title} ---"));
        }
        parts.join("\n\n")
    }

    /// Return image attachment objects attached to this message.
    pub fn image_attachments(&self) -> Vec<&Map<String, Value>> {
        self.attachments
            .iter()
            .filter_map(Value::as_object)
            .filter(|obj| obj.get("type").and_then(Value::as_str) == Some("image"))
            .collect()
    }

    /// Project this message to the public NDJSON v1 contract shape (strips provider_metadata).
    pub fn to_public(&self) -> MessagePublic {
        let attachments = if self.role == Role::User && !self.attachments.is_empty() {
            Some(self.attachments.clone())
        } else {
            None
        };
        MessagePublic {
            id: self.id.clone(),
            seq: self.seq,
            role: self.role,
            content: self.content.clone(),
            provider: self.provider.clone(),
            model: self.model.clone(),
            created_at_ms: self.created_at_ms,
            attachments,
        }
    }

    /// Return a copy retaining only `provider_id` metadata on message and tool calls.
    pub fn without_foreign_metadata(&self, provider_id: &str) -> Self {
        let filter = |meta: &Map<String, Value>| -> Map<String, Value> {
            let mut out = Map::new();
            if let Some(own) = meta.get(provider_id) {
                out.insert(provider_id.to_string(), own.clone());
            }
            out
        };
        let tool_calls = self
            .tool_calls
            .iter()
            .map(|tc| ToolCall {
                id: tc.id.clone(),
                name: tc.name.clone(),
                arguments: tc.arguments.clone(),
                provider_metadata: filter(&tc.provider_metadata),
            })
            .collect();
        Self {
            id: self.id.clone(),
            session_id: self.session_id.clone(),
            seq: self.seq,
            role: self.role,
            content: self.content.clone(),
            tool_calls,
            tool_result: self.tool_result.clone(),
            provider: self.provider.clone(),
            model: self.model.clone(),
            created_at_ms: self.created_at_ms,
            attachments: self.attachments.clone(),
            provider_metadata: filter(&self.provider_metadata),
        }
    }
}

/// Public wire representation of a conversation message (`SOCKET_CONTRACT.md` §3.1/§3.5).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MessagePublic {
    pub id: String,
    pub seq: i64,
    pub role: Role,
    pub content: String,
    pub provider: Option<String>,
    pub model: Option<String>,
    pub created_at_ms: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub attachments: Option<Vec<Value>>,
}

/// Conversation session metadata.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Session {
    pub id: String,
    pub provider_scope: Option<String>,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub summary_through_seq: i64,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}

/// Summary row returned by `session.list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SessionListItem {
    pub id: String,
    pub title: String,
    pub provider_scope: Option<String>,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
    pub is_active: bool,
    pub is_pinned: bool,
    pub message_count: i64,
}

/// Token usage accounting for a single turn or session.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Usage {
    pub prompt_tokens: u64,
    pub completion_tokens: u64,
}

/// In-flight streaming turn metadata for mid-turn snapshot reconnect replay.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ActiveTurnPublic {
    pub turn_id: String,
    pub provider: String,
    pub model: String,
    pub partial_text: String,
    pub last_seq: u64,
}

/// Voice status block embedded in `snapshot` and `voice.updated`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VoiceStatus {
    pub tts_enabled: bool,
    pub stt_mode: SttMode,
    pub ducking_enabled: bool,
    pub listening: bool,
    pub speaking: bool,
    pub stt_engines: BTreeMap<String, bool>,
    pub tts_available: bool,
}
