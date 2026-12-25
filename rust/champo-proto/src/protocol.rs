use crate::errors::ErrorCode;
use crate::models::{
    AssistantState, ChatAttachment, ContextTransferPolicy, MessagePublic, RoutingMode, SttMode,
    ThinkingLevel, Usage, VoiceStatus,
};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{json, Value};

pub const PROTOCOL_VERSION: u32 = 1;
pub const MAX_NDJSON_LINE_BYTES: usize = 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ClientRole {
    Ui,
    Cli,
    Ear,
    Ctl,
}

impl ClientRole {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Ui => "ui",
            Self::Cli => "cli",
            Self::Ear => "ear",
            Self::Ctl => "ctl",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TransferDecision {
    CarryOver,
    Isolated,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SfxName {
    Listen,
    Confirm,
    Error,
    Meow,
    Purr,
}

/// Helper to distinguish omitted JSON fields from explicit `null` (e.g. `thinking_level: null`).
fn deserialize_some_option<'de, T, D>(deserializer: D) -> Result<Option<Option<T>>, D::Error>
where
    T: Deserialize<'de>,
    D: Deserializer<'de>,
{
    Deserialize::deserialize(deserializer).map(Some)
}

fn default_true() -> bool {
    true
}

fn default_wake_word() -> String {
    "hey_champo".to_string()
}

fn default_confidence() -> f64 {
    1.0
}

fn default_session_list_limit() -> usize {
    20
}

/// All 23 client -> server NDJSON operations defined by `protocol.py`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op")]
pub enum ClientRequest {
    #[serde(rename = "client.hello")]
    ClientHello {
        #[serde(default)]
        req_id: Option<String>,
        #[serde(default)]
        role: Option<ClientRole>,
        #[serde(default)]
        subscribe: Option<Vec<String>>,
    },
    #[serde(rename = "ping")]
    Ping {
        #[serde(default)]
        req_id: Option<String>,
    },
    #[serde(rename = "snapshot.get")]
    SnapshotGet {
        #[serde(default)]
        req_id: Option<String>,
    },
    #[serde(rename = "chat.send")]
    ChatSend {
        #[serde(default)]
        req_id: Option<String>,
        text: String,
        #[serde(default)]
        session_id: Option<String>,
        #[serde(default)]
        provider: Option<String>,
        #[serde(default)]
        model: Option<String>,
        #[serde(default)]
        speak_reply: bool,
        #[serde(default)]
        attachments: Vec<ChatAttachment>,
        #[serde(default)]
        working_dir: Option<String>,
    },
    #[serde(rename = "chat.cancel")]
    ChatCancel {
        #[serde(default)]
        req_id: Option<String>,
        #[serde(default)]
        turn_id: Option<String>,
    },
    #[serde(rename = "chat.reset")]
    ChatReset {
        #[serde(default)]
        req_id: Option<String>,
    },
    #[serde(rename = "provider.set")]
    ProviderSet {
        #[serde(default)]
        req_id: Option<String>,
        #[serde(default)]
        provider: Option<String>,
        #[serde(default)]
        model: Option<String>,
        #[serde(default)]
        routing_mode: Option<RoutingMode>,
        #[serde(default)]
        fallback_enabled: Option<bool>,
        #[serde(default)]
        context_transfer_policy: Option<ContextTransferPolicy>,
        #[serde(default, deserialize_with = "deserialize_some_option")]
        thinking_level: Option<Option<ThinkingLevel>>,
        #[serde(default)]
        transfer_decision: Option<TransferDecision>,
    },
    #[serde(rename = "tool.confirm")]
    ToolConfirm {
        #[serde(default)]
        req_id: Option<String>,
        confirm_id: String,
        approved: bool,
    },
    #[serde(rename = "voice.ptt_start")]
    VoicePttStart {
        #[serde(default)]
        req_id: Option<String>,
        #[serde(default = "default_true")]
        auto_send: bool,
    },
    #[serde(rename = "voice.ptt_stop")]
    VoicePttStop {
        #[serde(default)]
        req_id: Option<String>,
    },
    #[serde(rename = "voice.wake")]
    VoiceWake {
        #[serde(default)]
        req_id: Option<String>,
        #[serde(default = "default_wake_word")]
        wake_word: String,
        #[serde(default = "default_confidence")]
        confidence: f64,
    },
    #[serde(rename = "voice.speech_end")]
    VoiceSpeechEnd {
        #[serde(default)]
        req_id: Option<String>,
        audio_wav_b64: String,
        #[serde(default)]
        duration_ms: u64,
    },
    #[serde(rename = "voice.speech_partial")]
    VoiceSpeechPartial {
        #[serde(default)]
        req_id: Option<String>,
        audio_wav_b64: String,
    },
    #[serde(rename = "voice.set")]
    VoiceSet {
        #[serde(default)]
        req_id: Option<String>,
        #[serde(default)]
        tts_enabled: Option<bool>,
        #[serde(default)]
        stt_mode: Option<SttMode>,
        #[serde(default)]
        ducking_enabled: Option<bool>,
    },
    #[serde(rename = "tts.stop")]
    TtsStop {
        #[serde(default)]
        req_id: Option<String>,
    },
    #[serde(rename = "voice.enroll_sample")]
    VoiceEnrollSample {
        #[serde(default)]
        req_id: Option<String>,
        sample_index: u8,
    },
    #[serde(rename = "voice.enroll_clear")]
    VoiceEnrollClear {
        #[serde(default)]
        req_id: Option<String>,
    },
    #[serde(rename = "sfx.play")]
    SfxPlay {
        #[serde(default)]
        req_id: Option<String>,
        name: SfxName,
    },
    #[serde(rename = "session.list")]
    SessionList {
        #[serde(default)]
        req_id: Option<String>,
        #[serde(default = "default_session_list_limit")]
        limit: usize,
    },
    #[serde(rename = "session.load")]
    SessionLoad {
        #[serde(default)]
        req_id: Option<String>,
        session_id: String,
    },
    #[serde(rename = "session.delete")]
    SessionDelete {
        #[serde(default)]
        req_id: Option<String>,
        session_id: String,
    },
    #[serde(rename = "session.rename")]
    SessionRename {
        #[serde(default)]
        req_id: Option<String>,
        session_id: String,
        title: String,
    },
    #[serde(rename = "session.pin")]
    SessionPin {
        #[serde(default)]
        req_id: Option<String>,
        session_id: String,
        pinned: bool,
    },
}

impl ClientRequest {
    pub fn req_id(&self) -> Option<&str> {
        match self {
            Self::ClientHello { req_id, .. }
            | Self::Ping { req_id }
            | Self::SnapshotGet { req_id }
            | Self::ChatSend { req_id, .. }
            | Self::ChatCancel { req_id, .. }
            | Self::ChatReset { req_id }
            | Self::ProviderSet { req_id, .. }
            | Self::ToolConfirm { req_id, .. }
            | Self::VoicePttStart { req_id, .. }
            | Self::VoicePttStop { req_id }
            | Self::VoiceWake { req_id, .. }
            | Self::VoiceSpeechEnd { req_id, .. }
            | Self::VoiceSpeechPartial { req_id, .. }
            | Self::VoiceSet { req_id, .. }
            | Self::TtsStop { req_id }
            | Self::VoiceEnrollSample { req_id, .. }
            | Self::VoiceEnrollClear { req_id }
            | Self::SfxPlay { req_id, .. }
            | Self::SessionList { req_id, .. }
            | Self::SessionLoad { req_id, .. }
            | Self::SessionDelete { req_id, .. }
            | Self::SessionRename { req_id, .. }
            | Self::SessionPin { req_id, .. } => req_id.as_deref(),
        }
    }
}

/// Protocol parse/validation error preserving any extracted client `req_id`.
#[derive(Debug, Clone)]
pub struct ProtocolError {
    pub code: ErrorCode,
    pub message: String,
    pub req_id: Option<String>,
}

/// Parse and validate a single NDJSON request line from a client.
pub fn parse_client_request(raw_line: &str) -> Result<ClientRequest, ProtocolError> {
    let parsed: Value = serde_json::from_str(raw_line).map_err(|exc| ProtocolError {
        code: ErrorCode::InvalidRequest,
        message: format!("Malformed JSON request: {exc}"),
        req_id: None,
    })?;

    let obj = parsed.as_object().ok_or_else(|| ProtocolError {
        code: ErrorCode::InvalidRequest,
        message: "Request payload must be a JSON object.".to_string(),
        req_id: None,
    })?;

    let req_id = obj
        .get("req_id")
        .and_then(Value::as_str)
        .map(ToString::to_string);

    if !obj.get("op").is_some_and(Value::is_string) {
        return Err(ProtocolError {
            code: ErrorCode::InvalidRequest,
            message: "Request must include a string 'op' field.".to_string(),
            req_id,
        });
    }

    let req: ClientRequest = serde_json::from_value(parsed).map_err(|exc| ProtocolError {
        code: ErrorCode::InvalidRequest,
        message: format!("Invalid request: {exc}"),
        req_id: req_id.clone(),
    })?;

    // Validate bounded integer ranges that serde doesn't enforce automatically.
    match &req {
        ClientRequest::SessionList { limit, .. } if *limit < 1 || *limit > 200 => {
            return Err(ProtocolError {
                code: ErrorCode::InvalidRequest,
                message: "Invalid request: limit must be between 1 and 200".to_string(),
                req_id,
            });
        }
        ClientRequest::VoiceEnrollSample { sample_index, .. }
            if *sample_index < 1 || *sample_index > 5 =>
        {
            return Err(ProtocolError {
                code: ErrorCode::InvalidRequest,
                message: "Invalid request: sample_index must be between 1 and 5".to_string(),
                req_id,
            });
        }
        _ => {}
    }

    Ok(req)
}

/// Encode any `Serialize` value into a single-line compact UTF-8 NDJSON frame terminated by `\n`.
pub fn encode_ndjson<T: Serialize>(payload: &T) -> Result<Vec<u8>, serde_json::Error> {
    let mut bytes = serde_json::to_vec(payload)?;
    bytes.push(b'\n');
    Ok(bytes)
}

/// Encode a `serde_json::Value` into a single-line NDJSON string terminated by `\n`.
pub fn encode_ndjson_value(payload: &Value) -> Result<String, String> {
    let mut line =
        serde_json::to_string(payload).map_err(|e| format!("failed to serialize json: {e}"))?;
    line.push('\n');
    Ok(line)
}

/// Build a `SOCKET_CONTRACT.md` §3.2 `response` frame.
pub fn make_response(
    req_id: Option<&str>,
    ok: bool,
    data: Option<Value>,
    error: Option<&str>,
    error_code: Option<ErrorCode>,
) -> Value {
    json!({
        "type": "response",
        "req_id": req_id,
        "ok": ok,
        "data": data,
        "error": error,
        "error_code": error_code.map(|c| c.as_str()),
    })
}

/// Build a `SOCKET_CONTRACT.md` §3.3 `state.changed` frame.
pub fn make_state_changed(
    state: AssistantState,
    prev_state: AssistantState,
    turn_id: Option<&str>,
    reason: &str,
) -> Value {
    json!({
        "type": "state.changed",
        "state": state.as_wire(),
        "prev_state": prev_state.as_wire(),
        "turn_id": turn_id,
        "reason": reason,
    })
}

/// Build a `SOCKET_CONTRACT.md` §3.4 `chat.chunk` frame.
pub fn make_chat_chunk(
    turn_id: &str,
    seq: u64,
    delta: &str,
    provider: &str,
    model: &str,
) -> Value {
    json!({
        "type": "chat.chunk",
        "turn_id": turn_id,
        "seq": seq,
        "delta": delta,
        "provider": provider,
        "model": model,
    })
}

/// Build a `SOCKET_CONTRACT.md` §3.5 `chat.done` frame.
#[allow(clippy::too_many_arguments)]
pub fn make_chat_done(
    turn_id: &str,
    session_id: &str,
    cancelled: bool,
    message: Option<&MessagePublic>,
    provider: &str,
    model: &str,
    fallback_used: bool,
    context_isolated: bool,
    usage: Usage,
) -> Value {
    json!({
        "type": "chat.done",
        "turn_id": turn_id,
        "session_id": session_id,
        "cancelled": cancelled,
        "message": message,
        "provider": provider,
        "model": model,
        "fallback_used": fallback_used,
        "context_isolated": context_isolated,
        "usage": {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
        },
    })
}

/// Build a `SOCKET_CONTRACT.md` §3.9 `error` frame.
pub fn make_error(
    code: ErrorCode,
    message: &str,
    recoverable: bool,
    provider: Option<&str>,
    turn_id: Option<&str>,
    req_id: Option<&str>,
) -> Value {
    json!({
        "type": "error",
        "code": code.as_str(),
        "message": message,
        "recoverable": recoverable,
        "provider": provider,
        "turn_id": turn_id,
        "req_id": req_id,
    })
}

/// Build a `SOCKET_CONTRACT.md` §4.2 `voice.updated` frame.
pub fn make_voice_updated(voice: &VoiceStatus) -> Value {
    json!({
        "type": "voice.updated",
        "tts_enabled": voice.tts_enabled,
        "stt_mode": voice.stt_mode.as_str(),
        "ducking_enabled": voice.ducking_enabled,
        "listening": voice.listening,
        "speaking": voice.speaking,
        "stt_engines": voice.stt_engines,
        "tts_available": voice.tts_available,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_all_core_ops_and_distinguishes_null_thinking_level() {
        let ping = parse_client_request(r#"{"op":"ping","req_id":"r1"}"#).unwrap();
        assert_eq!(ping.req_id(), Some("r1"));

        let ps_omitted = parse_client_request(r#"{"op":"provider.set","provider":"groq"}"#).unwrap();
        match ps_omitted {
            ClientRequest::ProviderSet { thinking_level, .. } => assert_eq!(thinking_level, None),
            _ => panic!("expected ProviderSet"),
        }

        let ps_null =
            parse_client_request(r#"{"op":"provider.set","thinking_level":null}"#).unwrap();
        match ps_null {
            ClientRequest::ProviderSet { thinking_level, .. } => {
                assert_eq!(thinking_level, Some(None))
            }
            _ => panic!("expected ProviderSet"),
        }

        let ps_low =
            parse_client_request(r#"{"op":"provider.set","thinking_level":"low"}"#).unwrap();
        match ps_low {
            ClientRequest::ProviderSet { thinking_level, .. } => {
                assert_eq!(thinking_level, Some(Some(ThinkingLevel::Low)))
            }
            _ => panic!("expected ProviderSet"),
        }
    }

    #[test]
    fn preserves_req_id_on_validation_error() {
        let err = parse_client_request(r#"{"op":"session.list","req_id":"bad-1","limit":0}"#)
            .unwrap_err();
        assert_eq!(err.req_id.as_deref(), Some("bad-1"));
        assert_eq!(err.code, ErrorCode::InvalidRequest);
    }

    #[test]
    fn parses_chat_attachments() {
        let raw = r#"{"op":"chat.send","req_id":"c1","text":"check this","attachments":[{"type":"pasted_text","content":"hello"},{"type":"image","path":"/tmp/a.png"}]}"#;
        let req = parse_client_request(raw).unwrap();
        match req {
            ClientRequest::ChatSend { attachments, .. } => assert_eq!(attachments.len(), 2),
            _ => panic!("expected ChatSend"),
        }
    }

    #[test]
    fn parses_voice_ptt_start_auto_send_default_and_override() {
        let omitted = parse_client_request(r#"{"op":"voice.ptt_start","req_id":"p1"}"#).unwrap();
        assert_eq!(omitted.req_id(), Some("p1"));
        match omitted {
            ClientRequest::VoicePttStart { auto_send, .. } => assert!(auto_send),
            _ => panic!("expected VoicePttStart"),
        }

        let dictation = parse_client_request(
            r#"{"op":"voice.ptt_start","req_id":"p2","auto_send":false}"#,
        )
        .unwrap();
        assert_eq!(dictation.req_id(), Some("p2"));
        match dictation {
            ClientRequest::VoicePttStart { auto_send, .. } => assert!(!auto_send),
            _ => panic!("expected VoicePttStart"),
        }
    }
}
