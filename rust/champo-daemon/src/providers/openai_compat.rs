use crate::providers::quota::parse_rate_limit_headers;
use crate::providers::{
    AiProvider, FinishReason, GenerationOptions, ModelSpec, ProviderCapabilities,
    RateLimitSnapshot, StreamEvent, ToolDefinition,
};
use crate::secrets::SecretStore;
use async_trait::async_trait;
use champo_proto::{ChampoError, ErrorCode, Message, Role, ToolCall, Usage};
use futures_util::StreamExt;
use reqwest::Client;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::env;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{mpsc, RwLock};
use uuid::Uuid;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpenAiCompatKind {
    Groq,
    OpenRouter,
    Nvidia,
    Cloudflare,
}

pub struct OpenAiCompatProvider {
    kind: OpenAiCompatKind,
    provider_id: &'static str,
    label: &'static str,
    base_url: String,
    default_model: String,
    specs: Vec<ModelSpec>,
    capabilities: ProviderCapabilities,
    extra_headers: Vec<(String, String)>,
    cloudflare_account_id: Option<String>,
    secrets: SecretStore,
    client: Client,
    last_rate_limit: Arc<RwLock<Option<RateLimitSnapshot>>>,
}

impl OpenAiCompatProvider {
    pub fn groq(secrets: SecretStore, default_model: String) -> Self {
        let mut specs = vec![
            ModelSpec::simple("openai/gpt-oss-120b"),
            ModelSpec::simple("openai/gpt-oss-20b"),
            ModelSpec::simple("qwen/qwen3.8-27b"),
        ];
        ensure_default_in_specs(&mut specs, &default_model);
        Self::new(
            OpenAiCompatKind::Groq,
            "groq",
            "Groq",
            "https://api.groq.com/openai/v1",
            default_model,
            specs,
            ProviderCapabilities {
                streaming: true,
                tool_calling: true,
                vision: false,
                max_context_tokens: 128_000,
            },
            Vec::new(),
            None,
            secrets,
        )
    }

    pub fn openrouter(secrets: SecretStore, default_model: String) -> Self {
        let mut specs = vec![
            ModelSpec::simple("openrouter/free"),
            ModelSpec::simple("meta-llama/llama-3.3-70b-instruct:free"),
            ModelSpec::simple("deepseek/deepseek-r1-0528:free"),
            ModelSpec::simple("openrouter/auto"),
        ];
        ensure_default_in_specs(&mut specs, &default_model);
        Self::new(
            OpenAiCompatKind::OpenRouter,
            "openrouter",
            "OpenRouter",
            "https://openrouter.ai/api/v1",
            default_model,
            specs,
            ProviderCapabilities {
                streaming: true,
                tool_calling: true,
                vision: false,
                max_context_tokens: 128_000,
            },
            vec![
                ("HTTP-Referer".to_string(), "https://github.com/champo".to_string()),
                ("X-Title".to_string(), "CHAMPO".to_string()),
            ],
            None,
            secrets,
        )
    }

    pub fn nvidia(secrets: SecretStore, default_model: String) -> Self {
        let mut specs = vec![
            ModelSpec::simple("nvidia/nemotron-3.5-lightning-30b-a3b"),
            ModelSpec::simple("nvidia/nemotron-3.5-super-vl-120b-a12b"),
            ModelSpec::simple("nvidia/nemotron-3.5-bolt-e4b"),
        ];
        ensure_default_in_specs(&mut specs, &default_model);
        Self::new(
            OpenAiCompatKind::Nvidia,
            "nvidia",
            "NVIDIA",
            "https://integrate.api.nvidia.com/v1",
            default_model,
            specs,
            ProviderCapabilities {
                streaming: true,
                tool_calling: true,
                vision: false,
                max_context_tokens: 128_000,
            },
            Vec::new(),
            None,
            secrets,
        )
    }

    pub fn cloudflare(
        secrets: SecretStore,
        account_id: Option<String>,
        default_model: String,
    ) -> Self {
        let mut specs = vec![
            ModelSpec::simple("@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
            ModelSpec::simple("@cf/meta/llama-3.1-8b-instruct-fast"),
            ModelSpec::simple("@cf/qwen/qwen2.5-coder-32b-instruct"),
        ];
        ensure_default_in_specs(&mut specs, &default_model);
        Self::new(
            OpenAiCompatKind::Cloudflare,
            "cloudflare",
            "Cloudflare",
            "https://api.cloudflare.com/client/v4",
            default_model,
            specs,
            ProviderCapabilities {
                streaming: true,
                tool_calling: false,
                vision: false,
                max_context_tokens: 24_000,
            },
            Vec::new(),
            account_id.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()),
            secrets,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn new(
        kind: OpenAiCompatKind,
        provider_id: &'static str,
        label: &'static str,
        base_url: &str,
        default_model: String,
        specs: Vec<ModelSpec>,
        capabilities: ProviderCapabilities,
        extra_headers: Vec<(String, String)>,
        cloudflare_account_id: Option<String>,
        secrets: SecretStore,
    ) -> Self {
        let client = Client::builder()
            .connect_timeout(Duration::from_secs(15))
            .read_timeout(Duration::from_secs(120))
            .build()
            .expect("failed to build reqwest client");
        Self {
            kind,
            provider_id,
            label,
            base_url: base_url.trim_end_matches('/').to_string(),
            default_model,
            specs,
            capabilities,
            extra_headers,
            cloudflare_account_id,
            secrets,
            client,
            last_rate_limit: Arc::new(RwLock::new(None)),
        }
    }

    fn resolve_cloudflare_account_id(&self) -> Option<String> {
        if let Some(id) = &self.cloudflare_account_id {
            return Some(id.clone());
        }
        for var in ["CHAMPO_CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID"] {
            if let Ok(v) = env::var(var) {
                let trimmed = v.trim();
                if !trimmed.is_empty() {
                    return Some(trimmed.to_string());
                }
            }
        }
        None
    }

    fn completions_url(&self) -> Result<String, ChampoError> {
        if self.kind == OpenAiCompatKind::Cloudflare {
            let acct = self.resolve_cloudflare_account_id().ok_or_else(|| {
                self.make_err(
                    ErrorCode::Auth,
                    "Missing Cloudflare Account ID. Set CHAMPO_CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_ACCOUNT_ID.",
                    false,
                    None,
                )
            })?;
            return Ok(format!(
                "https://api.cloudflare.com/client/v4/accounts/{acct}/ai/v1/chat/completions"
            ));
        }
        Ok(format!("{}/chat/completions", self.base_url))
    }

    async fn resolve_api_key(&self) -> Result<String, ChampoError> {
        if let Some(key) = self.secrets.get_key(self.provider_id).await {
            return Ok(key);
        }
        if self.kind == OpenAiCompatKind::Cloudflare {
            if let Ok(tok) = env::var("CLOUDFLARE_API_TOKEN") {
                if !tok.trim().is_empty() {
                    return Ok(tok.trim().to_string());
                }
            }
        }
        Err(self.make_err(
            ErrorCode::Auth,
            &format!(
                "Missing {} API key. Configure keyring or CHAMPO_{}_API_KEY.",
                self.label,
                self.provider_id.to_uppercase()
            ),
            false,
            Some(401),
        ))
    }

    fn make_err(
        &self,
        code: ErrorCode,
        message: &str,
        retryable: bool,
        status_code: Option<u16>,
    ) -> ChampoError {
        ChampoError {
            code,
            message: message.to_string(),
            recoverable: true,
            provider: Some(self.provider_id.to_string()),
            retryable,
            status_code,
        }
    }

    fn serialize_messages(&self, messages: &[Message], system_prompt: &str) -> Vec<Value> {
        let mut out = Vec::new();
        if !system_prompt.is_empty() {
            out.push(json!({"role": "system", "content": system_prompt}));
        }
        for msg in messages {
            match msg.role {
                Role::System => {
                    out.push(json!({"role": "system", "content": msg.content}));
                }
                Role::User => {
                    out.push(json!({"role": "user", "content": msg.rendered_user_text()}));
                }
                Role::Assistant => {
                    let mut entry = Map::new();
                    entry.insert("role".to_string(), json!("assistant"));
                    if !msg.content.is_empty() || msg.tool_calls.is_empty() {
                        entry.insert("content".to_string(), json!(msg.content));
                    } else if self.kind == OpenAiCompatKind::Groq {
                        entry.insert("content".to_string(), Value::Null);
                    } else {
                        entry.insert("content".to_string(), json!(""));
                    }
                    if !msg.tool_calls.is_empty() {
                        let calls: Vec<Value> = msg
                            .tool_calls
                            .iter()
                            .map(|tc| {
                                json!({
                                    "id": tc.id,
                                    "type": "function",
                                    "function": {
                                        "name": tc.name,
                                        "arguments": serde_json::to_string(&tc.arguments).unwrap_or_else(|_| "{}".to_string()),
                                    }
                                })
                            })
                            .collect();
                        entry.insert("tool_calls".to_string(), Value::Array(calls));
                    }
                    out.push(Value::Object(entry));
                }
                Role::Tool => {
                    if let Some(tr) = &msg.tool_result {
                        out.push(json!({
                            "role": "tool",
                            "tool_call_id": tr.call_id,
                            "name": tr.name,
                            "content": tr.content,
                        }));
                    } else {
                        out.push(json!({
                            "role": "tool",
                            "tool_call_id": "",
                            "name": "",
                            "content": msg.content,
                        }));
                    }
                }
            }
        }
        out
    }

    fn normalize_http_error(&self, status: u16, body: &str) -> ChampoError {
        let lower = body.to_lowercase();
        let detail = extract_error_message(body)
            .unwrap_or_else(|| format!("{} HTTP {status}", self.label));
        match status {
            401 | 403 => self.make_err(ErrorCode::Auth, &detail, false, Some(status)),
            429 => self.make_err(ErrorCode::RateLimit, &detail, true, Some(status)),
            400 | 422 => {
                if lower.contains("context")
                    && (lower.contains("length")
                        || lower.contains("token")
                        || lower.contains("limit")
                        || lower.contains("exceed")
                        || lower.contains("too long"))
                {
                    self.make_err(ErrorCode::ContextLength, &detail, false, Some(status))
                } else if lower.contains("tool_use_failed")
                    || lower.contains("tool call validation failed")
                    || lower.contains("attempted to call tool")
                    || lower.contains("failed to call a function")
                {
                    self.make_err(ErrorCode::ToolSchema, &detail, true, Some(status))
                } else if lower.contains("tool schema") || lower.contains("function schema") {
                    self.make_err(ErrorCode::ToolSchema, &detail, false, Some(status))
                } else if lower.contains("degraded") && lower.contains("cannot be invoked") {
                    self.make_err(ErrorCode::Network, &detail, true, Some(status))
                } else {
                    self.make_err(ErrorCode::BadRequest, &detail, false, Some(status))
                }
            }
            500..=599 => self.make_err(ErrorCode::Network, &detail, true, Some(status)),
            _ => self.make_err(ErrorCode::Unknown, &detail, false, Some(status)),
        }
    }
}

fn ensure_default_in_specs(specs: &mut Vec<ModelSpec>, default_model: &str) {
    if !default_model.is_empty() && !specs.iter().any(|s| s.id == default_model) {
        specs.insert(0, ModelSpec::simple(default_model));
    }
}

fn extract_error_message(body: &str) -> Option<String> {
    let val: Value = serde_json::from_str(body).ok()?;
    if let Some(msg) = val.pointer("/error/message").and_then(Value::as_str) {
        return Some(msg.to_string());
    }
    if let Some(msg) = val.get("message").and_then(Value::as_str) {
        return Some(msg.to_string());
    }
    None
}

#[derive(Default)]
struct PendingToolCall {
    id: String,
    name: String,
    arguments: String,
}

impl OpenAiCompatProvider {
    fn build_request_body(
        &self,
        messages: &[Message],
        system_prompt: &str,
        model: &str,
        tools: &[ToolDefinition],
        options: Option<&GenerationOptions>,
    ) -> Map<String, Value> {
        let mut body = Map::new();
        body.insert("model".to_string(), json!(model));
        body.insert(
            "messages".to_string(),
            Value::Array(self.serialize_messages(messages, system_prompt)),
        );
        body.insert("stream".to_string(), json!(true));
        if self.kind == OpenAiCompatKind::Groq {
            body.insert(
                "stream_options".to_string(),
                json!({"include_usage": true}),
            );
            if model.starts_with("openai/gpt-oss-") {
                if let Some(effort) = options.and_then(|o| o.reasoning_effort) {
                    body.insert("reasoning_effort".to_string(), json!(effort.as_str()));
                }
            }
        }
        if let Some(opts) = options {
            if let Some(temp) = opts.temperature {
                body.insert("temperature".to_string(), json!(temp));
            }
        }
        if self.capabilities.tool_calling && !tools.is_empty() {
            let serialized_tools: Vec<Value> = tools
                .iter()
                .map(|t| {
                    json!({
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters_schema,
                        }
                    })
                })
                .collect();
            body.insert("tools".to_string(), Value::Array(serialized_tools));
            body.insert("tool_choice".to_string(), json!("auto"));
        }
        if self.kind == OpenAiCompatKind::Nvidia
            && matches!(
                model,
                "nvidia/nemotron-3.5-bolt-e4b" | "nvidia/nemotron-3.5-lightning-30b-a3b"
            )
        {
            body.insert("parallel_tool_calls".to_string(), json!(true));
            body.insert(
                "chat_template_kwargs".to_string(),
                json!({"enable_thinking": true}),
            );
        }
        body
    }
}

#[async_trait]
impl AiProvider for OpenAiCompatProvider {
    fn provider_id(&self) -> &'static str {
        self.provider_id
    }

    fn label(&self) -> &'static str {
        self.label
    }

    fn default_model(&self) -> &str {
        &self.default_model
    }

    fn capabilities(&self) -> ProviderCapabilities {
        self.capabilities
    }

    fn model_specs(&self) -> Vec<ModelSpec> {
        self.specs.clone()
    }

    async fn is_ready(&self) -> bool {
        if self.kind == OpenAiCompatKind::Cloudflare {
            if self.resolve_cloudflare_account_id().is_none() {
                return false;
            }
            if self.secrets.has_key(self.provider_id).await {
                return true;
            }
            return env::var("CLOUDFLARE_API_TOKEN")
                .map(|v| !v.trim().is_empty())
                .unwrap_or(false);
        }
        self.secrets.has_key(self.provider_id).await
    }

    async fn last_rate_limit(&self) -> Option<RateLimitSnapshot> {
        self.last_rate_limit.read().await.clone()
    }

    async fn stream_turn(
        &self,
        messages: &[Message],
        system_prompt: &str,
        model: &str,
        tools: &[ToolDefinition],
        options: Option<&GenerationOptions>,
        tx: mpsc::Sender<StreamEvent>,
    ) -> Result<(), ChampoError> {
        let api_key = self.resolve_api_key().await?;
        let url = self.completions_url()?;
        let body = self.build_request_body(messages, system_prompt, model, tools, options);

        let mut req = self
            .client
            .post(&url)
            .bearer_auth(api_key)
            .header("Accept", "text/event-stream")
            .json(&Value::Object(body));
        for (k, v) in &self.extra_headers {
            req = req.header(k, v);
        }

        let resp = req.send().await.map_err(|err| {
            if err.is_timeout() {
                self.make_err(
                    ErrorCode::Timeout,
                    &format!("{} request timed out: {err}", self.label),
                    true,
                    None,
                )
            } else {
                self.make_err(
                    ErrorCode::Network,
                    &format!("{} network error: {err}", self.label),
                    true,
                    None,
                )
            }
        })?;

        let mut lower_headers = BTreeMap::new();
        for (k, v) in resp.headers() {
            if let Ok(vs) = v.to_str() {
                lower_headers.insert(k.as_str().to_ascii_lowercase(), vs.to_string());
            }
        }
        if let Some(rl) = parse_rate_limit_headers(&lower_headers, None) {
            *self.last_rate_limit.write().await = Some(rl);
        }

        let status = resp.status().as_u16();
        if status >= 400 {
            let err_body = resp.text().await.unwrap_or_default();
            return Err(self.normalize_http_error(status, &err_body));
        }

        let mut pending_calls: BTreeMap<usize, PendingToolCall> = BTreeMap::new();
        let mut usage = Usage::default();
        let mut raw_finish: Option<String> = None;

        let mut sse_bytes: Vec<u8> = Vec::new();
        let mut stream = resp.bytes_stream();
        let first_content_deadline = tokio::time::Instant::now() + Duration::from_secs(12);
        let mut got_first_content = false;

        enum LineAction {
            Continue,
            Done,
        }

        let process_line = |raw_line: &[u8],
                            usage: &mut Usage,
                            pending_calls: &mut BTreeMap<usize, PendingToolCall>,
                            raw_finish: &mut Option<String>,
                            got_first_content: &mut bool|
         -> Result<(LineAction, Option<String>), ChampoError> {
            let line = String::from_utf8_lossy(raw_line);
            let line = line.trim();
            if line.is_empty() || line.starts_with(':') {
                return Ok((LineAction::Continue, None));
            }
            let Some(data) = line.strip_prefix("data:") else {
                return Ok((LineAction::Continue, None));
            };
            let data = data.trim();
            if data == "[DONE]" {
                return Ok((LineAction::Done, None));
            }
            let val = match serde_json::from_str::<Value>(data) {
                Ok(v) => v,
                Err(err) => {
                    tracing::debug!(provider = self.provider_id, error = %err, "Skipping malformed SSE JSON line");
                    return Ok((LineAction::Continue, None));
                }
            };

            if let Some(err_obj) = val.get("error").filter(|v| !v.is_null()) {
                let status = err_obj
                    .get("code")
                    .and_then(Value::as_u64)
                    .and_then(|c| u16::try_from(c).ok())
                    .unwrap_or(502);
                return Err(self.normalize_http_error(status, data));
            }

            // Usage block (either top-level or Groq x_groq.usage)
            if let Some(u) = val
                .get("usage")
                .or_else(|| val.pointer("/x_groq/usage"))
                .and_then(Value::as_object)
            {
                if let Some(pt) = u.get("prompt_tokens").and_then(Value::as_u64) {
                    usage.prompt_tokens = pt;
                }
                if let Some(ct) = u.get("completion_tokens").and_then(Value::as_u64) {
                    usage.completion_tokens = ct;
                }
            }

            let Some(choice) = val
                .get("choices")
                .and_then(Value::as_array)
                .and_then(|arr| arr.first())
            else {
                return Ok((LineAction::Continue, None));
            };

            let mut text_to_emit: Option<String> = None;
            if let Some(delta) = choice.get("delta").and_then(Value::as_object) {
                match delta.get("content") {
                    Some(Value::String(s)) if !s.is_empty() => {
                        *got_first_content = true;
                        text_to_emit = Some(s.clone());
                    }
                    Some(Value::Number(n)) => {
                        *got_first_content = true;
                        text_to_emit = Some(n.to_string());
                    }
                    _ => {}
                }
                if matches!(
                    delta
                        .get("reasoning")
                        .or_else(|| delta.get("reasoning_content")),
                    Some(Value::String(s)) if !s.is_empty()
                ) {
                    // Reasoning models actively emit thinking tokens before answer text;
                    // treat them as stream liveness so the 12s TTFT guard doesn't abort them.
                    *got_first_content = true;
                }
                if let Some(tcs) = delta.get("tool_calls").and_then(Value::as_array) {
                    if !tcs.is_empty() {
                        *got_first_content = true;
                    }
                    for (pos, tc_val) in tcs.iter().enumerate() {
                        let idx = tc_val
                            .get("index")
                            .and_then(Value::as_u64)
                            .map(|i| i as usize)
                            .unwrap_or(pos);
                        let entry = pending_calls.entry(idx).or_default();
                        if let Some(id) = tc_val.get("id").and_then(Value::as_str) {
                            if !id.is_empty() {
                                entry.id = id.to_string();
                            }
                        }
                        if let Some(func) = tc_val.get("function").and_then(Value::as_object) {
                            if let Some(name) = func.get("name").and_then(Value::as_str) {
                                entry.name.push_str(name);
                            }
                            if let Some(args) = func.get("arguments").and_then(Value::as_str) {
                                entry.arguments.push_str(args);
                            }
                        }
                    }
                }
            }

            if let Some(fr) = choice.get("finish_reason").and_then(Value::as_str) {
                if !fr.is_empty() {
                    *raw_finish = Some(fr.to_string());
                }
            }
            Ok((LineAction::Continue, text_to_emit))
        };

        'stream: loop {
            let next_chunk = if !got_first_content {
                match tokio::time::timeout_at(first_content_deadline, stream.next()).await {
                    Ok(item) => item,
                    Err(_) => {
                        return Err(self.make_err(
                            ErrorCode::Timeout,
                            &format!("{} timed out waiting for first content token.", self.label),
                            true,
                            None,
                        ));
                    }
                }
            } else {
                stream.next().await
            };
            let Some(chunk_res) = next_chunk else {
                break;
            };
            let bytes = chunk_res.map_err(|err| {
                self.make_err(
                    ErrorCode::Network,
                    &format!("{} stream interrupted: {err}", self.label),
                    true,
                    None,
                )
            })?;
            sse_bytes.extend_from_slice(&bytes);

            while let Some(nl_pos) = sse_bytes.iter().position(|&b| b == b'\n') {
                let raw_line: Vec<u8> = sse_bytes.drain(..=nl_pos).collect();
                let (action, maybe_text) = process_line(
                    &raw_line,
                    &mut usage,
                    &mut pending_calls,
                    &mut raw_finish,
                    &mut got_first_content,
                )?;
                if let Some(text) = maybe_text {
                    if tx.send(StreamEvent::TextDelta(text)).await.is_err() {
                        return Ok(());
                    }
                }
                match action {
                    LineAction::Continue => {}
                    LineAction::Done => break 'stream,
                }
            }
        }
        if !sse_bytes.is_empty() {
            let (_action, maybe_text) = process_line(
                &sse_bytes,
                &mut usage,
                &mut pending_calls,
                &mut raw_finish,
                &mut got_first_content,
            )?;
            if let Some(text) = maybe_text {
                if tx.send(StreamEvent::TextDelta(text)).await.is_err() {
                    return Ok(());
                }
            }
        }

        let had_calls = !pending_calls.is_empty();
        for (_, buf) in pending_calls {
            let trimmed = buf.arguments.trim();
            let parsed_args: Map<String, Value> = if trimmed.is_empty() {
                Map::new()
            } else {
                match serde_json::from_str::<Value>(trimmed) {
                    Ok(Value::Object(map)) => map,
                    _ => {
                        return Err(self.make_err(
                            ErrorCode::ToolSchema,
                            &format!(
                                "{} emitted invalid JSON arguments for tool '{}'.",
                                self.label, buf.name
                            ),
                            false,
                            None,
                        ));
                    }
                }
            };
            let call_id = if buf.id.is_empty() {
                format!(
                    "{}_call_{}",
                    self.provider_id,
                    &Uuid::new_v4().simple().to_string()[..12]
                )
            } else {
                buf.id
            };
            let _ = tx
                .send(StreamEvent::ToolCall(ToolCall {
                    id: call_id,
                    name: buf.name,
                    arguments: parsed_args,
                    provider_metadata: Map::new(),
                }))
                .await;
        }

        let finish_reason = if had_calls || raw_finish.as_deref() == Some("tool_calls") {
            FinishReason::ToolCalls
        } else if raw_finish.as_deref() == Some("length") {
            FinishReason::Length
        } else {
            FinishReason::Stop
        };

        let _ = tx
            .send(StreamEvent::TurnComplete {
                finish_reason,
                usage,
                provider_metadata: Map::new(),
            })
            .await;

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::ReasoningEffort;
    use champo_proto::Role;

    fn sample_user_msg() -> Message {
        Message {
            id: "msg_1".into(),
            session_id: "sess_1".into(),
            seq: 1,
            role: Role::User,
            content: "does is mean ==?".into(),
            tool_calls: Vec::new(),
            tool_result: None,
            provider: None,
            model: None,
            created_at_ms: 0,
            attachments: Vec::new(),
            provider_metadata: Map::new(),
        }
    }

    #[test]
    fn groq_gpt_oss_sets_reasoning_effort_without_max_tokens() {
        let provider = OpenAiCompatProvider::groq(
            SecretStore::new(),
            "openai/gpt-oss-120b".to_string(),
        );
        let opts = GenerationOptions {
            temperature: None,
            thinking_level: None,
            reasoning_effort: Some(ReasoningEffort::Low),
        };
        let body = provider.build_request_body(
            &[sample_user_msg()],
            "sys",
            "openai/gpt-oss-120b",
            &[],
            Some(&opts),
        );
        assert_eq!(body.get("reasoning_effort"), Some(&json!("low")));
        assert!(!body.contains_key("max_tokens"));
        assert!(!body.contains_key("max_completion_tokens"));

        // Non-gpt-oss Groq models must not receive reasoning_effort
        let qwen_body = provider.build_request_body(
            &[sample_user_msg()],
            "sys",
            "qwen/qwen3.8-27b",
            &[],
            Some(&opts),
        );
        assert!(!qwen_body.contains_key("reasoning_effort"));
    }

    #[test]
    fn non_groq_providers_omit_reasoning_effort() {
        let provider = OpenAiCompatProvider::openrouter(
            SecretStore::new(),
            "openrouter/free".to_string(),
        );
        let opts = GenerationOptions {
            temperature: None,
            thinking_level: None,
            reasoning_effort: Some(ReasoningEffort::Low),
        };
        let body = provider.build_request_body(
            &[sample_user_msg()],
            "sys",
            "openrouter/free",
            &[],
            Some(&opts),
        );
        assert!(!body.contains_key("reasoning_effort"));
    }
}
