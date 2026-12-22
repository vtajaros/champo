use crate::providers::{
    AiProvider, FinishReason, GenerationOptions, ModelSpec, ProviderCapabilities, StreamEvent,
    ToolDefinition,
};
use crate::secrets::SecretStore;
use async_trait::async_trait;
use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
use champo_proto::{ChampoError, ErrorCode, Message, Role, ThinkingLevel, ToolCall, Usage};
use futures_util::StreamExt;
use reqwest::Client;
use serde_json::{json, Map, Value};
use std::collections::HashSet;
use std::fs;
use std::time::Duration;
use tokio::sync::mpsc;
use uuid::Uuid;

const GEMINI_API_BASE: &str = "https://generativelanguage.googleapis.com/v1beta";
const SKIP_THOUGHT_SIGNATURE_B64: &str = "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I="; // base64("skip_thought_signature_validator")

const UNSUPPORTED_SCHEMA_KEYS: &[&str] = &[
    "$defs",
    "$id",
    "$schema",
    "additionalProperties",
    "default",
    "definitions",
    "title",
];

fn resolve_ref(ref_str: &str, defs: &Map<String, Value>) -> Option<Value> {
    for prefix in ["#/$defs/", "#/definitions/"] {
        if let Some(name) = ref_str.strip_prefix(prefix) {
            if let Some(target) = defs.get(name) {
                return Some(target.clone());
            }
        }
    }
    None
}

fn is_null_schema(val: &Value) -> bool {
    val.as_object()
        .and_then(|o| o.get("type"))
        .and_then(Value::as_str)
        == Some("null")
}

fn sanitize_node(
    node: &Value,
    defs: &Map<String, Value>,
    seen_refs: &HashSet<String>,
) -> Value {
    let Some(orig) = node.as_object() else {
        return node.clone();
    };
    let mut working = orig.clone();

    if let Some(ref_str) = working
        .remove("$ref")
        .and_then(|v| v.as_str().map(ToString::to_string))
    {
        if !seen_refs.contains(&ref_str) {
            if let Some(Value::Object(resolved)) = resolve_ref(&ref_str, defs) {
                let mut merged = resolved;
                for (k, v) in working {
                    merged.insert(k, v);
                }
                let mut next_seen = seen_refs.clone();
                next_seen.insert(ref_str);
                return sanitize_node(&Value::Object(merged), defs, &next_seen);
            }
        }
    }

    for key in UNSUPPORTED_SCHEMA_KEYS {
        working.remove(*key);
    }

    // Flatten JSON Schema 2020-12 union type list: ["string", "null"] -> nullable string
    if let Some(Value::Array(types)) = working.get("type").cloned() {
        let non_null: Vec<Value> = types
            .iter()
            .filter(|t| t.as_str() != Some("null"))
            .cloned()
            .collect();
        let has_null = types.iter().any(|t| t.as_str() == Some("null"));
        if non_null.len() == 1 {
            working.insert("type".to_string(), non_null[0].clone());
            if has_null {
                working.insert("nullable".to_string(), Value::Bool(true));
            }
        }
    }

    // Flatten nullable anyOf: [{"type": T}, {"type": "null"}]
    if let Some(Value::Array(variants)) = working.get("anyOf").cloned() {
        let mut non_null = Vec::new();
        let mut saw_null = false;
        for v in variants {
            if is_null_schema(&v) {
                saw_null = true;
            } else if v.is_object() {
                non_null.push(sanitize_node(&v, defs, seen_refs));
            }
        }
        if non_null.len() == 1 {
            working.remove("anyOf");
            if let Value::Object(mut flattened) = non_null.remove(0) {
                for (k, v) in working {
                    flattened.insert(k, v);
                }
                if saw_null {
                    flattened.insert("nullable".to_string(), Value::Bool(true));
                }
                return sanitize_node(&Value::Object(flattened), defs, seen_refs);
            }
        } else {
            working.insert("anyOf".to_string(), Value::Array(non_null));
            if saw_null {
                working.insert("nullable".to_string(), Value::Bool(true));
            }
        }
    }

    if let Some(Value::Object(props)) = working.get("properties").cloned() {
        let mut clean_props = Map::new();
        for (k, v) in props {
            clean_props.insert(k, sanitize_node(&v, defs, seen_refs));
        }
        working.insert("properties".to_string(), Value::Object(clean_props));
    }

    if let Some(items) = working.get("items").cloned() {
        if items.is_object() {
            working.insert("items".to_string(), sanitize_node(&items, defs, seen_refs));
        }
    }

    Value::Object(working)
}

/// Sanitize a JSON Schema into a Gemini-compatible OpenAPI 3.0.3 schema.
pub fn sanitize_schema_for_gemini(schema: &Value) -> Value {
    let mut defs = Map::new();
    if let Some(obj) = schema.as_object() {
        if let Some(Value::Object(d)) = obj.get("$defs") {
            for (k, v) in d {
                defs.insert(k.clone(), v.clone());
            }
        }
        if let Some(Value::Object(d)) = obj.get("definitions") {
            for (k, v) in d {
                defs.insert(k.clone(), v.clone());
            }
        }
    }
    sanitize_node(schema, &defs, &HashSet::new())
}

pub struct GeminiProvider {
    default_model: String,
    specs: Vec<ModelSpec>,
    secrets: SecretStore,
    client: Client,
}

impl GeminiProvider {
    pub fn new(secrets: SecretStore, default_model: String) -> Self {
        let specs = vec![
            ModelSpec {
                id: "gemini-3.5-flash-lite".to_string(),
                supported_thinking_levels: vec![
                    ThinkingLevel::Minimal,
                    ThinkingLevel::Low,
                    ThinkingLevel::Medium,
                    ThinkingLevel::High,
                ],
                omit_sampling_params: true,
            },
            ModelSpec {
                id: "gemini-4-hydrogen".to_string(),
                supported_thinking_levels: vec![
                    ThinkingLevel::Low,
                    ThinkingLevel::Medium,
                    ThinkingLevel::High,
                ],
                omit_sampling_params: true,
            },
            ModelSpec {
                id: "gemini-3.8-flash".to_string(),
                supported_thinking_levels: vec![
                    ThinkingLevel::Low,
                    ThinkingLevel::Medium,
                    ThinkingLevel::High,
                ],
                omit_sampling_params: true,
            },
        ];
        let client = Client::builder()
            .connect_timeout(Duration::from_secs(15))
            .build()
            .expect("failed to build reqwest client");
        Self {
            default_model,
            specs,
            secrets,
            client,
        }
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
            provider: Some("gemini".to_string()),
            retryable,
            status_code,
        }
    }

    fn build_contents(&self, messages: &[Message], system_prompt: &str) -> (Vec<Value>, Option<String>) {
        let mut system_parts: Vec<String> = Vec::new();
        if !system_prompt.is_empty() {
            system_parts.push(system_prompt.to_string());
        }
        let mut contents: Vec<Value> = Vec::new();
        let mut pending_tool_parts: Vec<Value> = Vec::new();

        let flush_tools = |pending: &mut Vec<Value>, out: &mut Vec<Value>| {
            if !pending.is_empty() {
                out.push(json!({
                    "role": "user",
                    "parts": std::mem::take(pending),
                }));
            }
        };

        for msg in messages {
            match msg.role {
                Role::System => {
                    if !msg.content.is_empty() {
                        system_parts.push(msg.content.clone());
                    }
                }
                Role::Tool => {
                    if let Some(tr) = &msg.tool_result {
                        pending_tool_parts.push(json!({
                            "functionResponse": {
                                "id": tr.call_id,
                                "name": tr.name,
                                "response": {
                                    "ok": tr.ok,
                                    "result": tr.content,
                                }
                            }
                        }));
                    }
                }
                Role::User => {
                    flush_tools(&mut pending_tool_parts, &mut contents);
                    let mut parts: Vec<Value> = Vec::new();
                    let rendered = msg.rendered_user_text();
                    let imgs = msg.image_attachments();
                    if !rendered.is_empty() {
                        parts.push(json!({"text": rendered}));
                    } else if !imgs.is_empty() {
                        parts.push(json!({"text": "Analyze this image."}));
                    }
                    for att in imgs {
                        let Some(path) = att.get("path").and_then(Value::as_str) else {
                            continue;
                        };
                        let mime = att
                            .get("mime_type")
                            .and_then(Value::as_str)
                            .unwrap_or("image/png");
                        if let Ok(bytes) = fs::read(path) {
                            parts.push(json!({
                                "inlineData": {
                                    "mimeType": mime,
                                    "data": BASE64_STANDARD.encode(&bytes),
                                }
                            }));
                        }
                    }
                    if !parts.is_empty() {
                        contents.push(json!({"role": "user", "parts": parts}));
                    }
                }
                Role::Assistant => {
                    flush_tools(&mut pending_tool_parts, &mut contents);
                    let mut parts: Vec<Value> = Vec::new();
                    if !msg.content.is_empty() {
                        parts.push(json!({"text": msg.content}));
                    }
                    let msg_sig = msg
                        .provider_metadata
                        .get("gemini")
                        .and_then(|g| g.get("thought_signature"))
                        .and_then(Value::as_str);

                    for (idx, tc) in msg.tool_calls.iter().enumerate() {
                        let tc_sig = tc
                            .provider_metadata
                            .get("gemini")
                            .and_then(|g| g.get("thought_signature"))
                            .and_then(Value::as_str)
                            .or(if idx == 0 { msg_sig } else { None });
                        let sig = tc_sig.unwrap_or(SKIP_THOUGHT_SIGNATURE_B64);
                        parts.push(json!({
                            "functionCall": {
                                "id": tc.id,
                                "name": tc.name,
                                "args": tc.arguments,
                            },
                            "thoughtSignature": sig,
                        }));
                    }
                    if !parts.is_empty() {
                        contents.push(json!({"role": "model", "parts": parts}));
                    }
                }
            }
        }
        flush_tools(&mut pending_tool_parts, &mut contents);

        let sys_instruction = if system_parts.is_empty() {
            None
        } else {
            Some(system_parts.join("\n\n"))
        };
        (contents, sys_instruction)
    }

    fn normalize_http_error(&self, status: u16, body: &str) -> ChampoError {
        let lower = body.to_lowercase();
        let detail = serde_json::from_str::<Value>(body)
            .ok()
            .and_then(|v| v.pointer("/error/message").and_then(Value::as_str).map(ToString::to_string))
            .unwrap_or_else(|| format!("Gemini HTTP {status}"));

        match status {
            401 | 403 => self.make_err(ErrorCode::Auth, &detail, false, Some(status)),
            429 => self.make_err(ErrorCode::RateLimit, &detail, true, Some(status)),
            400 => {
                if lower.contains("token") && (lower.contains("limit") || lower.contains("exceed")) {
                    self.make_err(ErrorCode::ContextLength, &detail, false, Some(status))
                } else if lower.contains("schema") || lower.contains("function_declarations") {
                    self.make_err(ErrorCode::ToolSchema, &detail, false, Some(status))
                } else {
                    self.make_err(ErrorCode::BadRequest, &detail, false, Some(status))
                }
            }
            500..=599 => self.make_err(ErrorCode::Network, &detail, true, Some(status)),
            _ => self.make_err(ErrorCode::Unknown, &detail, false, Some(status)),
        }
    }
}

#[async_trait]
impl AiProvider for GeminiProvider {
    fn provider_id(&self) -> &'static str {
        "gemini"
    }

    fn label(&self) -> &'static str {
        "Google Gemini"
    }

    fn default_model(&self) -> &str {
        &self.default_model
    }

    fn capabilities(&self) -> ProviderCapabilities {
        ProviderCapabilities {
            streaming: true,
            tool_calling: true,
            vision: true,
            max_context_tokens: 1_000_000,
        }
    }

    fn model_specs(&self) -> Vec<ModelSpec> {
        self.specs.clone()
    }

    async fn is_ready(&self) -> bool {
        self.secrets.has_key("gemini").await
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
        let api_key = self.secrets.get_key("gemini").await.ok_or_else(|| {
            self.make_err(
                ErrorCode::Auth,
                "Missing Gemini API key. Configure keyring or CHAMPO_GEMINI_API_KEY.",
                false,
                Some(401),
            )
        })?;

        let (contents, sys_instruction) = self.build_contents(messages, system_prompt);
        let mut body = Map::new();
        body.insert("contents".to_string(), Value::Array(contents));

        if let Some(sys) = sys_instruction {
            body.insert(
                "systemInstruction".to_string(),
                json!({"parts": [{"text": sys}]}),
            );
        }

        if !tools.is_empty() {
            let decls: Vec<Value> = tools
                .iter()
                .map(|t| {
                    json!({
                        "name": t.name,
                        "description": t.description,
                        "parameters": sanitize_schema_for_gemini(&t.parameters_schema),
                    })
                })
                .collect();
            body.insert("tools".to_string(), json!([{"functionDeclarations": decls}]));
        }

        let spec = self.get_model_spec(model);
        let omit_sampling = spec.as_ref().map(|s| s.omit_sampling_params).unwrap_or(true);
        let mut gen_cfg = Map::new();
        if let Some(opts) = options {
            if !omit_sampling {
                if let Some(temp) = opts.temperature {
                    gen_cfg.insert("temperature".to_string(), json!(temp));
                }
            }
            if let Some(lvl) = opts.thinking_level {
                let lvl_wire = match lvl {
                    ThinkingLevel::Minimal => "MINIMAL",
                    ThinkingLevel::Low => "LOW",
                    ThinkingLevel::Medium => "MEDIUM",
                    ThinkingLevel::High => "HIGH",
                };
                gen_cfg.insert(
                    "thinkingConfig".to_string(),
                    json!({"thinkingLevel": lvl_wire}),
                );
            }
        }
        if !gen_cfg.is_empty() {
            body.insert("generationConfig".to_string(), Value::Object(gen_cfg));
        }

        let url = format!("{GEMINI_API_BASE}/models/{model}:streamGenerateContent?alt=sse");
        let resp = self
            .client
            .post(&url)
            .header("x-goog-api-key", api_key)
            .header("Accept", "text/event-stream")
            .json(&Value::Object(body))
            .send()
            .await
            .map_err(|err| {
                if err.is_timeout() {
                    self.make_err(
                        ErrorCode::Timeout,
                        &format!("Gemini request timed out: {err}"),
                        true,
                        None,
                    )
                } else {
                    self.make_err(
                        ErrorCode::Network,
                        &format!("Gemini network error: {err}"),
                        true,
                        None,
                    )
                }
            })?;

        let status = resp.status().as_u16();
        if status >= 400 {
            let err_body = resp.text().await.unwrap_or_default();
            return Err(self.normalize_http_error(status, &err_body));
        }

        let mut usage = Usage::default();
        let mut had_tool_calls = false;
        let mut last_finish_reason = FinishReason::Stop;
        let mut last_sig: Option<String> = None;

        let mut sse_buf = String::new();
        let mut stream = resp.bytes_stream();

        while let Some(chunk_res) = stream.next().await {
            let bytes = chunk_res.map_err(|err| {
                self.make_err(
                    ErrorCode::Network,
                    &format!("Gemini stream interrupted: {err}"),
                    true,
                    None,
                )
            })?;
            sse_buf.push_str(&String::from_utf8_lossy(&bytes));

            while let Some(nl_pos) = sse_buf.find('\n') {
                let line = sse_buf[..nl_pos].trim().to_string();
                sse_buf.drain(..=nl_pos);

                if line.is_empty() || line.starts_with(':') {
                    continue;
                }
                let Some(data) = line.strip_prefix("data:") else {
                    continue;
                };
                let data = data.trim();
                if data.is_empty() || data == "[DONE]" {
                    continue;
                }
                let Ok(val) = serde_json::from_str::<Value>(data) else {
                    continue;
                };

                if let Some(um) = val.get("usageMetadata").and_then(Value::as_object) {
                    if let Some(pt) = um.get("promptTokenCount").and_then(Value::as_u64) {
                        usage.prompt_tokens = pt;
                    }
                    if let Some(ct) = um.get("candidatesTokenCount").and_then(Value::as_u64) {
                        usage.completion_tokens = ct;
                    }
                }

                let Some(cand) = val
                    .get("candidates")
                    .and_then(Value::as_array)
                    .and_then(|a| a.first())
                else {
                    continue;
                };

                if let Some(parts) = cand.pointer("/content/parts").and_then(Value::as_array) {
                    for part in parts {
                        let is_thought = part
                            .get("thought")
                            .and_then(Value::as_bool)
                            .unwrap_or(false);
                        let part_sig = part
                            .get("thoughtSignature")
                            .and_then(Value::as_str)
                            .map(ToString::to_string);
                        if let Some(ref s) = part_sig {
                            last_sig = Some(s.clone());
                        }

                        if let Some(fc) = part.get("functionCall").and_then(Value::as_object) {
                            had_tool_calls = true;
                            let name = fc
                                .get("name")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            let call_id = fc
                                .get("id")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                                .map(ToString::to_string)
                                .unwrap_or_else(|| {
                                    format!("gemini_call_{}", &Uuid::new_v4().simple().to_string()[..12])
                                });
                            let args = fc
                                .get("args")
                                .and_then(Value::as_object)
                                .cloned()
                                .unwrap_or_default();
                            let mut meta = Map::new();
                            if let Some(sig) = part_sig.as_deref().or(last_sig.as_deref()) {
                                meta.insert(
                                    "gemini".to_string(),
                                    json!({"thought_signature": sig}),
                                );
                            }
                            let _ = tx
                                .send(StreamEvent::ToolCall(ToolCall {
                                    id: call_id,
                                    name,
                                    arguments: args,
                                    provider_metadata: meta,
                                }))
                                .await;
                        } else if !is_thought {
                            if let Some(text) = part.get("text").and_then(Value::as_str) {
                                if !text.is_empty()
                                    && tx.send(StreamEvent::TextDelta(text.to_string())).await.is_err()
                                {
                                    return Ok(());
                                }
                            }
                        }
                    }
                }

                if let Some(fr) = cand.get("finishReason").and_then(Value::as_str) {
                    if fr == "MAX_TOKENS" {
                        last_finish_reason = FinishReason::Length;
                    }
                }
            }
        }

        let mut provider_metadata = Map::new();
        if let Some(sig) = last_sig {
            provider_metadata.insert("gemini".to_string(), json!({"thought_signature": sig}));
        }
        let finish_reason = if had_tool_calls {
            FinishReason::ToolCalls
        } else {
            last_finish_reason
        };

        let _ = tx
            .send(StreamEvent::TurnComplete {
                finish_reason,
                usage,
                provider_metadata,
            })
            .await;

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitizes_pydantic_schema_for_gemini() {
        let raw = json!({
            "title": "MyArgs",
            "type": "object",
            "additionalProperties": false,
            "$defs": {
                "Item": {
                    "title": "Item",
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "default": "x"}
                    }
                }
            },
            "properties": {
                "opt_name": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "default": null
                },
                "item": {"$ref": "#/$defs/Item"}
            }
        });
        let clean = sanitize_schema_for_gemini(&raw);
        assert!(clean.get("title").is_none());
        assert!(clean.get("$defs").is_none());
        assert!(clean.get("additionalProperties").is_none());
        assert_eq!(clean["properties"]["opt_name"]["type"], "string");
        assert_eq!(clean["properties"]["opt_name"]["nullable"], true);
        assert!(clean["properties"]["opt_name"].get("anyOf").is_none());
        assert_eq!(clean["properties"]["item"]["type"], "object");
        assert_eq!(
            clean["properties"]["item"]["properties"]["label"]["type"],
            "string"
        );
    }
}
