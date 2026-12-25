pub mod gemini;
pub mod manager;
pub mod openai_compat;
pub mod quota;
pub mod router;

use async_trait::async_trait;
use champo_proto::{ChampoError, Message, ThinkingLevel, ToolCall, Usage};
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use tokio::sync::mpsc;

/// Static capability flags for a provider adapter.
#[derive(Debug, Clone, Copy)]
pub struct ProviderCapabilities {
    pub streaming: bool,
    pub tool_calling: bool,
    pub vision: bool,
    pub max_context_tokens: usize,
}

/// Catalog metadata describing a single model.
#[derive(Debug, Clone)]
pub struct ModelSpec {
    pub id: String,
    pub supported_thinking_levels: Vec<ThinkingLevel>,
    pub omit_sampling_params: bool,
}

impl ModelSpec {
    pub fn simple(id: impl Into<String>) -> Self {
        Self {
            id: id.into(),
            supported_thinking_levels: Vec::new(),
            omit_sampling_params: false,
        }
    }
}

/// Provider-agnostic reasoning effort hint (used by Groq `openai/gpt-oss-*` models).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReasoningEffort {
    Low,
    Medium,
    High,
}

impl ReasoningEffort {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Low => "low",
            Self::Medium => "medium",
            Self::High => "high",
        }
    }
}

/// Optional per-turn generation parameters.
#[derive(Debug, Clone, Default)]
pub struct GenerationOptions {
    pub temperature: Option<f64>,
    pub thinking_level: Option<ThinkingLevel>,
    pub reasoning_effort: Option<ReasoningEffort>,
}

/// Provider-agnostic tool schema passed to LLM adapters.
#[derive(Debug, Clone)]
pub struct ToolDefinition {
    pub name: String,
    pub description: String,
    pub parameters_schema: Value,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FinishReason {
    Stop,
    ToolCalls,
    Length,
    Cancelled,
}

/// Stream events emitted by any `AiProvider`.
#[derive(Debug, Clone)]
pub enum StreamEvent {
    TextDelta(String),
    ToolCall(ToolCall),
    TurnComplete {
        finish_reason: FinishReason,
        usage: Usage,
        provider_metadata: Map<String, Value>,
    },
}

/// Normalized HTTP rate-limit metadata captured from provider responses.
#[derive(Debug, Clone, Default)]
pub struct RateLimitSnapshot {
    pub requests_limit: Option<i64>,
    pub requests_remaining: Option<i64>,
    pub tokens_limit: Option<i64>,
    pub tokens_remaining: Option<i64>,
    pub reset_at_ms: Option<i64>,
    pub retry_after_sec: Option<f64>,
    pub observed_at_ms: i64,
}

#[async_trait]
pub trait AiProvider: Send + Sync {
    fn provider_id(&self) -> &'static str;
    fn label(&self) -> &'static str;
    fn default_model(&self) -> &str;
    fn capabilities(&self) -> ProviderCapabilities;
    fn model_specs(&self) -> Vec<ModelSpec>;

    fn get_model_spec(&self, model_id: &str) -> Option<ModelSpec> {
        self.model_specs().into_iter().find(|s| s.id == model_id)
    }

    async fn is_ready(&self) -> bool {
        true
    }

    async fn last_rate_limit(&self) -> Option<RateLimitSnapshot> {
        None
    }

    /// Stream normalized `StreamEvent`s into `tx`. Returns `Ok(())` on normal completion
    /// or `Err(ChampoError)` on normalized provider failure.
    async fn stream_turn(
        &self,
        messages: &[Message],
        system_prompt: &str,
        model: &str,
        tools: &[ToolDefinition],
        options: Option<&GenerationOptions>,
        tx: mpsc::Sender<StreamEvent>,
    ) -> Result<(), ChampoError>;
}

pub type HeaderMapLower = BTreeMap<String, String>;
