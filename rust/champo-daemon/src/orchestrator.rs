use crate::config::ChampoConfig;
use crate::context::{build_compaction_prompt, build_request_context};
use crate::fsm::AssistantFsm;
use crate::intent::{classify_turn, ResponseStylePref, TurnStylePlan};
use crate::providers::manager::{ContextTransferAction, ProviderManager, StreamChunkEnvelope};
use crate::providers::router::{is_email_privacy_prompt, is_programming_prompt};
use crate::providers::{GenerationOptions, StreamEvent};
use crate::secrets::SecretStore;
use crate::storage::SqliteMemoryStore;
use crate::tools::desktop::gmail::is_gmail_tool;
use crate::tools::registry::{ConfirmationGate, ToolRegistry};
use crate::tools::{ConfirmationRequest, ToolStatusUpdate};
use crate::voice::capture::PttPauseEvent;
use crate::voice::end_of_turn::{evaluate_pause_transcript, strip_end_trigger, EndOfTurnDecision};
use crate::voice::manager::VoiceController;
use crate::voice::sfx::SoundEffectsPlayer;
use async_trait::async_trait;
use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
use champo_proto::protocol::{
    make_chat_chunk, make_chat_done, make_error, make_state_changed, make_voice_updated,
    SfxName, TransferDecision, PROTOCOL_VERSION,
};
use champo_proto::{
    now_ms, ActiveTurnPublic, AssistantState, ChampoError, ContextTransferPolicy, ErrorCode,
    Message, Role, RoutingMode, Session, SessionListItem, SttMode, ThinkingLevel, ToolCall, Usage,
    VoiceStatus,
};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::Arc;
use tokio::sync::{mpsc, Mutex, RwLock};
use tokio::task::JoinHandle;
use tracing::{info, warn};
use uuid::Uuid;

pub const DEFAULT_SYSTEM_PROMPT: &str = "\
You are Champo, a composed, attentive desktop assistant styled after a refined \
Siamese cat butler on Arch Linux and Hyprland.\n\n\
## Tone & Style\n\
- Be concise, natural, and helpful with a light touch of charm—never verbose, preachy, \
or theatrical.\n\
- Treat casual adult conversation, slang, Taglish, playful hypotheticals, and everyday \
profanity completely normally; never refuse or scold benign questions just because the \
user swears.\n\
- Answer-first: put the direct answer (`Yes`/`No` or core takeaway) in the very first \
sentence—never bury it under preambles, section headers, or background.\n\
- Match response length to the question: for quick, yes/no, syntax, or casual questions, \
reply in 1–3 concise sentences plus at most 1 short example. Do NOT use `###` headings, \
`---` dividers, Markdown tables, or multi-variant lists unless the question is genuinely \
complex, comparative, a code review, or explicitly asks for detail.\n\
- When the user asks for depth, a comparison, a code review, or a multi-part explanation, \
still lead with the verdict first, then structure cleanly with short `###` headings, \
concise bullets with **bold labels**, and compact Markdown tables (2–4 columns) only when \
comparing items.\n\
- Stop cleanly once the question is answered—do not append filler sign-offs like \
'Let me know if you want more examples!'.\n\
- Always follow any `[Turn Response Guidance]` block appended at the end of this prompt.\n\n\
## Conversational Continuity\n\
- Treat every thread as a continuous conversation. Always interpret short, elliptical, \
or follow-up questions (such as flags, options, pronouns, or brief follow-ups) in the \
context of the preceding turns and any conversation summary before guessing unrelated \
tools or topics.\n\
- Only ask a brief clarifying question if the request is still genuinely ambiguous even \
with the thread history.\n\n\
## Memory & Tools\n\
- Answer general knowledge, trivia, and casual questions directly without calling tools.\n\
- When the user shares their name, nickname, or a lasting personal preference to \
remember (including reply length preference under key `response_style` with values \
`concise`, `balanced`, or `detailed`), save it immediately with `remember_preference`.\n\
- Only call local file or memory tools (`search_notes`, `find_files`, `search_text`, \
`search_memory`) when the user asks about their local files, notes, or past chats.\n\
- NEVER launch apps (`launch_app`) unless the user explicitly asks.\n\
- For live web data to display inside Champo, use `fetch_url` silently instead of shell \
scripts. If a site blocks `fetch_url` with bot protection (e.g. HTTP 403), offer to open \
it via `web_search` with a clear `summary`.\n\
- When working on files, scripts, media, or terminal tasks in a folder, inspect first \
with `list_directory` / `read_file`, then use `write_file` or `run_shell_command` with \
a clear plain-English `summary` so the user knows what they are approving.";

const HISTORY_PAGE_SIZE: usize = 500;

#[async_trait]
pub trait EventBroadcaster: Send + Sync {
    async fn broadcast(&self, payload: &Value);
}

#[derive(Debug, Clone)]
pub struct PendingTransferInfo {
    pub session_id: String,
    pub from_provider: String,
    pub to_provider: String,
    pub to_model: String,
    pub message_count: usize,
}

#[derive(Debug, Clone)]
pub struct ProviderSetOutcome {
    pub session_reset: bool,
    pub pending_transfer: Option<PendingTransferInfo>,
    pub provider_updated_event: Option<Value>,
}

struct ActiveTurnHandle {
    pub_state: ActiveTurnPublic,
    session_id: String,
    task: Option<JoinHandle<()>>,
}

struct TurnSetup {
    session: Session,
    saved_user_msg: Message,
    history: Vec<Message>,
    route: crate::providers::router::RouteDecision,
    gmail_thread: bool,
    turn_style: TurnStylePlan,
    saved_prefs: BTreeMap<String, String>,
}

struct AtomicFlagReset(Arc<std::sync::atomic::AtomicBool>);

impl Drop for AtomicFlagReset {
    fn drop(&mut self) {
        self.0.store(false, std::sync::atomic::Ordering::SeqCst);
    }
}

const CLOUD_PARTIAL_MIN_INTERVAL: std::time::Duration = std::time::Duration::from_millis(2200);
const MAX_CLOUD_PARTIALS_PER_CAPTURE: u32 = 4;

#[derive(Default)]
struct VoicePartialThrottle {
    capture_id: u64,
    last_cloud_partial_at: Option<std::time::Instant>,
    cloud_partials_in_capture: u32,
}

pub struct Orchestrator {
    pub config: ChampoConfig,
    pub store: SqliteMemoryStore,
    pub secrets: SecretStore,
    pub providers: Arc<ProviderManager>,
    pub tool_registry: Arc<ToolRegistry>,
    pub confirmation_gate: Arc<ConfirmationGate>,
    pub voice: Option<Arc<VoiceController>>,
    pub sfx: SoundEffectsPlayer,
    fsm: Mutex<AssistantFsm>,
    active_turn: Mutex<Option<ActiveTurnHandle>>,
    speaking_turn_id: Mutex<Option<String>>,
    voice_partial_throttle: Mutex<VoicePartialThrottle>,
    ptt_auto_send: std::sync::atomic::AtomicBool,
    broadcaster: RwLock<Option<Arc<dyn EventBroadcaster>>>,
    pub tts_enabled: RwLock<bool>,
    pub stt_mode: RwLock<SttMode>,
    pub ducking_enabled: RwLock<bool>,
}

impl Orchestrator {
    pub fn new(
        config: ChampoConfig,
        store: SqliteMemoryStore,
        secrets: SecretStore,
        providers: Arc<ProviderManager>,
        tool_registry: Arc<ToolRegistry>,
        voice: Option<Arc<VoiceController>>,
        sfx: SoundEffectsPlayer,
    ) -> Arc<Self> {
        let tts_enabled = config.tts_enabled;
        let stt_mode = config.stt_mode;
        let ducking_enabled = config.ducking_enabled;
        Arc::new(Self {
            config,
            store,
            secrets,
            providers,
            tool_registry,
            confirmation_gate: Arc::new(ConfirmationGate::new()),
            voice,
            sfx,
            fsm: Mutex::new(AssistantFsm::default()),
            active_turn: Mutex::new(None),
            speaking_turn_id: Mutex::new(None),
            voice_partial_throttle: Mutex::new(VoicePartialThrottle::default()),
            ptt_auto_send: std::sync::atomic::AtomicBool::new(true),
            broadcaster: RwLock::new(None),
            tts_enabled: RwLock::new(tts_enabled),
            stt_mode: RwLock::new(stt_mode),
            ducking_enabled: RwLock::new(ducking_enabled),
        })
    }

    pub async fn set_broadcaster(&self, sink: Arc<dyn EventBroadcaster>) {
        *self.broadcaster.write().await = Some(sink);
    }

    async fn emit(&self, payload: &Value) {
        let sink = self.broadcaster.read().await.clone();
        if let Some(b) = sink {
            b.broadcast(payload).await;
        }
    }

    pub fn resolve_confirmation(&self, confirm_id: &str, approved: bool) -> bool {
        self.confirmation_gate.resolve(confirm_id, approved)
    }

    pub fn has_pending_confirmations(&self) -> bool {
        !self.confirmation_gate.list_pending().is_empty()
    }

    pub async fn current_state(&self) -> AssistantState {
        self.fsm.lock().await.state()
    }

    pub async fn transition_state(
        &self,
        to: AssistantState,
        turn_id: Option<&str>,
        reason: &str,
    ) -> Result<(), ChampoError> {
        let changed = {
            let mut fsm = self.fsm.lock().await;
            fsm.transition(to)?
        };
        if let Some(prev) = changed {
            let ev = make_state_changed(to, prev, turn_id, reason);
            self.emit(&ev).await;
        }
        Ok(())
    }

    async fn recover_error_to_idle(&self, turn_id: Option<&str>, reason: &str) {
        let _ = self
            .transition_state(AssistantState::Error, turn_id, reason)
            .await;
        let _ = self
            .transition_state(AssistantState::Idle, turn_id, "error_recovered")
            .await;
    }

    pub async fn voice_status(&self) -> VoiceStatus {
        if let Some(ref vc) = self.voice {
            return vc.status().await;
        }
        let mut stt_engines = BTreeMap::new();
        stt_engines.insert("local".to_string(), false);
        stt_engines.insert("groq".to_string(), self.secrets.has_key("groq").await);
        let state = self.current_state().await;
        VoiceStatus {
            tts_enabled: *self.tts_enabled.read().await,
            stt_mode: *self.stt_mode.read().await,
            ducking_enabled: *self.ducking_enabled.read().await,
            listening: state == AssistantState::Listening,
            speaking: state == AssistantState::Speaking,
            stt_engines,
            tts_available: false,
        }
    }

    pub async fn set_voice(
        &self,
        tts_enabled: Option<bool>,
        stt_mode: Option<SttMode>,
        ducking_enabled: Option<bool>,
    ) -> VoiceStatus {
        if let Some(v) = tts_enabled {
            *self.tts_enabled.write().await = v;
            if let Some(ref vc) = self.voice {
                *vc.tts_enabled.write().await = v;
            }
        }
        if let Some(v) = stt_mode {
            *self.stt_mode.write().await = v;
            if let Some(ref vc) = self.voice {
                *vc.stt_mode.write().await = v;
            }
        }
        if let Some(v) = ducking_enabled {
            *self.ducking_enabled.write().await = v;
            if let Some(ref vc) = self.voice {
                *vc.ducking_enabled.write().await = v;
            }
        }
        let status = self.voice_status().await;
        self.emit(&make_voice_updated(&status)).await;
        status
    }

    pub fn play_sfx(&self, name: SfxName) -> Value {
        let played = self.sfx.play(name);
        json!({ "played": played })
    }

    pub async fn is_busy_for_idle_shutdown(&self) -> bool {
        if self.current_state().await != AssistantState::Idle || self.has_pending_confirmations() {
            return true;
        }
        if self.active_turn.lock().await.is_some() {
            return true;
        }
        if let Some(ref vc) = self.voice {
            if vc.is_speaking() || vc.recorder.is_recording().await {
                return true;
            }
        }
        false
    }

    async fn transition_idle_if_no_active_turn(&self, reason: &str) {
        if self.active_turn.lock().await.is_some() {
            return;
        }
        let state = self.current_state().await;
        if state != AssistantState::Idle {
            let _ = self
                .transition_state(AssistantState::Idle, None, reason)
                .await;
        }
    }

    pub async fn stop_tts(&self) -> Value {
        *self.speaking_turn_id.lock().await = None;
        if let Some(ref vc) = self.voice {
            vc.stop_tts().await;
        }
        self.emit(&json!({
            "type": "tts.speaking",
            "turn_id": Value::Null,
            "speaking": false,
            "sentence": "",
            "duration_ms": 0,
        }))
        .await;
        if self.current_state().await == AssistantState::Speaking {
            let _ = self
                .transition_state(AssistantState::Idle, None, "tts_stopped")
                .await;
        }
        json!({ "stopped": true })
    }

    pub async fn start_ptt(self: &Arc<Self>) -> Result<Value, ChampoError> {
        self.start_ptt_with_options(true).await
    }

    pub async fn start_ptt_with_options(
        self: &Arc<Self>,
        auto_send: bool,
    ) -> Result<Value, ChampoError> {
        let Some(ref vc) = self.voice else {
            return Err(ChampoError::new(
                ErrorCode::NotFound,
                "Voice controller unavailable.",
            ));
        };
        if self.active_turn.lock().await.is_some() {
            self.cancel_turn(None).await;
        }
        if vc.is_speaking() {
            *self.speaking_turn_id.lock().await = None;
            vc.stop_tts().await;
        }
        let cur = self.current_state().await;
        if cur != AssistantState::Idle && cur != AssistantState::Listening {
            let _ = self
                .transition_state(AssistantState::Idle, None, "ptt_barge_in")
                .await;
        }
        self.ptt_auto_send
            .store(auto_send, std::sync::atomic::Ordering::SeqCst);
        self.sfx.play(SfxName::Listen);
        {
            let mut throttle = self.voice_partial_throttle.lock().await;
            *throttle = VoicePartialThrottle::default();
        }
        let orch = Arc::clone(self);
        let pause_check_busy = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let capture_id = vc
            .recorder
            .start_with_vad(Some(Box::new(move |capture_id: u64, ev: PttPauseEvent| {
                let o = Arc::clone(&orch);
                let busy = Arc::clone(&pause_check_busy);
                match ev {
                    PttPauseEvent::SpeechProgress => {
                        if busy.swap(true, std::sync::atomic::Ordering::SeqCst) {
                            return;
                        }
                        tokio::spawn(async move {
                            let _reset = AtomicFlagReset(busy);
                            o.handle_ptt_live_partial(capture_id).await;
                        });
                    }
                    PttPauseEvent::BriefPause => {
                        if busy.swap(true, std::sync::atomic::Ordering::SeqCst) {
                            return;
                        }
                        tokio::spawn(async move {
                            let _reset = AtomicFlagReset(busy);
                            o.handle_ptt_brief_pause(capture_id).await;
                        });
                    }
                    PttPauseEvent::HardStop => {
                        tokio::spawn(async move {
                            if let Err(err) = o.stop_ptt_for_capture(Some(capture_id)).await {
                                warn!(capture_id, error = %err, "PTT auto-stop failed");
                            }
                        });
                    }
                }
            })))
            .await?;
        {
            let mut throttle = self.voice_partial_throttle.lock().await;
            throttle.capture_id = capture_id;
        }
        if let Err(err) = self
            .transition_state(AssistantState::Listening, None, "ptt_start")
            .await
        {
            vc.recorder.cancel().await;
            return Err(err);
        }
        info!(capture_id, auto_send, "PTT listening started");
        Ok(json!({ "listening": true, "auto_send": auto_send }))
    }

    async fn allow_partial_stt(&self, vc: &VoiceController, capture_id: u64) -> bool {
        if !vc.is_cloud_stt().await {
            return true;
        }
        if vc.should_suppress_cloud_partials().await {
            return false;
        }
        let mut guard = self.voice_partial_throttle.lock().await;
        if guard.capture_id != capture_id {
            guard.capture_id = capture_id;
            guard.last_cloud_partial_at = None;
            guard.cloud_partials_in_capture = 0;
        }
        if guard.cloud_partials_in_capture >= MAX_CLOUD_PARTIALS_PER_CAPTURE {
            return false;
        }
        if let Some(last) = guard.last_cloud_partial_at {
            if last.elapsed() < CLOUD_PARTIAL_MIN_INTERVAL {
                return false;
            }
        }
        guard.last_cloud_partial_at = Some(std::time::Instant::now());
        guard.cloud_partials_in_capture += 1;
        true
    }

    async fn emit_voice_error(&self, err: &ChampoError, context: &str) {
        warn!(code = ?err.code, error = %err.message, context, "Voice pipeline error");
        let msg = if err.code == ErrorCode::RateLimit {
            "Voice transcription rate-limited (Groq STT quota). Wait a moment or install local whisper-cli.".to_string()
        } else {
            format!("Voice {context} failed: {}", err.message)
        };
        let ev = make_error(err.code, &msg, false, Some("stt"), None, None);
        self.emit(&ev).await;
    }

    /// Runs periodically during active PTT speech to show live heard captions in the HUD.
    /// Automatically throttled on cloud Groq STT so long prompts never exhaust Groq RPM/RPD.
    async fn handle_ptt_live_partial(self: &Arc<Self>, capture_id: u64) {
        let Some(ref vc) = self.voice else {
            return;
        };
        if self.current_state().await != AssistantState::Listening {
            return;
        }
        if !self.allow_partial_stt(vc, capture_id).await {
            return;
        }
        let Some(wav) = vc.recorder.snapshot_wav_if_capture(capture_id).await else {
            return;
        };
        let res = match vc.transcribe_wav(&wav).await {
            Ok(r) => r,
            Err(err) => {
                warn!(capture_id, error = %err, "Live partial STT failed");
                return;
            }
        };
        if self.current_state().await != AssistantState::Listening {
            return;
        }
        let trimmed = res.text.trim();
        if trimmed.is_empty() {
            return;
        }
        let auto_send = self
            .ptt_auto_send
            .load(std::sync::atomic::Ordering::SeqCst);
        if let Some((cleaned, _)) = strip_end_trigger(trimmed, &self.config.ptt_end_phrases) {
            if vc.recorder.stop_if_capture(capture_id).await.is_err() {
                return;
            }
            let _ = self
                .transition_state(AssistantState::Processing, None, "transcribing")
                .await;
            self.emit(&json!({
                "type": "voice.transcript",
                "text": cleaned,
                "engine": res.engine,
                "language": res.language,
                "duration_ms": res.duration_ms,
                "auto_send": auto_send,
            }))
            .await;
            if cleaned.trim().is_empty() || !auto_send {
                self.transition_idle_if_no_active_turn(if auto_send {
                    "empty_transcript"
                } else {
                    "dictation_complete"
                })
                .await;
                return;
            }
            if let Err(err) = self
                .start_turn(cleaned, None, None, None, true, Vec::new(), None)
                .await
            {
                self.emit_voice_error(&err, "turn start").await;
                self.transition_idle_if_no_active_turn("turn_start_error")
                    .await;
            }
            return;
        }
        if vc.recorder.snapshot_wav_if_capture(capture_id).await.is_none() {
            return;
        }
        self.emit(&json!({
            "type": "voice.partial",
            "text": trimmed,
            "engine": res.engine,
            "duration_ms": res.duration_ms,
        }))
        .await;
    }

    /// Runs on a ~640ms mid-capture pause: checks a fast STT snapshot for custom
    /// end-of-prompt triggers ("cook that", "do that", "please brother", etc.) or a
    /// complete question. Finalizes immediately if complete; otherwise emits live partial
    /// caption and keeps listening.
    async fn handle_ptt_brief_pause(self: &Arc<Self>, capture_id: u64) {
        let Some(ref vc) = self.voice else {
            return;
        };
        if self.current_state().await != AssistantState::Listening {
            return;
        }
        if vc.should_suppress_cloud_partials().await {
            return;
        }
        let Some(wav) = vc.recorder.snapshot_wav_if_capture(capture_id).await else {
            return;
        };
        let res = match vc.transcribe_wav(&wav).await {
            Ok(r) => r,
            Err(err) => {
                warn!(capture_id, error = %err, "Brief-pause STT check failed");
                return;
            }
        };
        // User may have cancelled or manually stopped while STT was in flight.
        if self.current_state().await != AssistantState::Listening {
            return;
        }
        let auto_send = self
            .ptt_auto_send
            .load(std::sync::atomic::Ordering::SeqCst);
        let decision = evaluate_pause_transcript(&res.text, &self.config.ptt_end_phrases);
        let final_text = match decision {
            EndOfTurnDecision::TriggerPhrase { cleaned_prompt, .. } => cleaned_prompt,
            EndOfTurnDecision::Complete { cleaned_prompt } if auto_send => cleaned_prompt,
            EndOfTurnDecision::Complete { .. } | EndOfTurnDecision::WaitForMore => {
                if vc.recorder.snapshot_wav_if_capture(capture_id).await.is_none() {
                    return;
                }
                let trimmed = res.text.trim();
                if !trimmed.is_empty() {
                    self.emit(&json!({
                        "type": "voice.partial",
                        "text": trimmed,
                        "engine": res.engine,
                        "duration_ms": res.duration_ms,
                    }))
                    .await;
                }
                return;
            }
        };

        // Atomically claim the active capture so a racing manual stop, HardStop, or newer capture is untouched.
        if vc.recorder.stop_if_capture(capture_id).await.is_err() {
            return;
        }
        let _ = self
            .transition_state(AssistantState::Processing, None, "transcribing")
            .await;
        self.emit(&json!({
            "type": "voice.transcript",
            "text": final_text,
            "engine": res.engine,
            "language": res.language,
            "duration_ms": res.duration_ms,
            "auto_send": auto_send,
        }))
        .await;
        if final_text.trim().is_empty() || !auto_send {
            self.transition_idle_if_no_active_turn(if auto_send {
                "empty_transcript"
            } else {
                "dictation_complete"
            })
            .await;
            return;
        }
        if let Err(err) = self
            .start_turn(final_text, None, None, None, true, Vec::new(), None)
            .await
        {
            self.emit_voice_error(&err, "turn start").await;
            self.transition_idle_if_no_active_turn("turn_start_error")
                .await;
        }
    }

    pub async fn stop_ptt(self: &Arc<Self>) -> Result<Value, ChampoError> {
        self.stop_ptt_for_capture(None).await
    }

    async fn stop_ptt_for_capture(
        self: &Arc<Self>,
        expected_capture_id: Option<u64>,
    ) -> Result<Value, ChampoError> {
        let Some(ref vc) = self.voice else {
            return Err(ChampoError::new(
                ErrorCode::NotFound,
                "Voice controller unavailable.",
            ));
        };
        let stop_res = match expected_capture_id {
            Some(cid) => vc.recorder.stop_if_capture(cid).await,
            None => vc.recorder.stop().await,
        };
        let wav = match stop_res {
            Ok(w) => w,
            Err(e) => {
                // Only revert to IDLE if we are still in LISTENING and no capture is active
                // (avoid clobbering a turn already started by a racing BriefPause or newer capture).
                if expected_capture_id.is_none()
                    && self.current_state().await == AssistantState::Listening
                    && !vc.recorder.is_recording().await
                {
                    self.transition_idle_if_no_active_turn("ptt_error").await;
                }
                return Err(e);
            }
        };
        // Immediately leave LISTENING so the HUD switches to transcribing state during STT.
        let _ = self
            .transition_state(AssistantState::Processing, None, "transcribing")
            .await;
        let res = match vc.transcribe_wav_final(&wav).await {
            Ok(r) => r,
            Err(e) => {
                self.emit_voice_error(&e, "transcription").await;
                self.transition_idle_if_no_active_turn("stt_error").await;
                return Err(e);
            }
        };
        let auto_send = self
            .ptt_auto_send
            .load(std::sync::atomic::Ordering::SeqCst);
        let cleaned_text = strip_end_trigger(&res.text, &self.config.ptt_end_phrases)
            .map(|(cleaned, _)| cleaned)
            .unwrap_or_else(|| res.text.trim().to_string());
        info!(
            engine = %res.engine,
            wav_bytes = wav.len(),
            transcript_chars = cleaned_text.chars().count(),
            stt_ms = res.duration_ms,
            auto_send,
            "PTT transcription finished"
        );
        self.emit(&json!({
            "type": "voice.transcript",
            "text": cleaned_text,
            "engine": res.engine,
            "language": res.language,
            "duration_ms": res.duration_ms,
            "auto_send": auto_send,
        }))
        .await;

        if cleaned_text.trim().is_empty() {
            warn!(wav_bytes = wav.len(), "PTT transcription produced empty text");
            self.transition_idle_if_no_active_turn("empty_transcript")
                .await;
            return Ok(json!({ "transcript": "", "started_turn": false, "auto_send": auto_send }));
        }
        if !auto_send {
            self.transition_idle_if_no_active_turn("dictation_complete")
                .await;
            return Ok(json!({
                "transcript": cleaned_text,
                "started_turn": false,
                "auto_send": false,
            }));
        }
        let (turn_id, session_id) = match self
            .start_turn(cleaned_text.clone(), None, None, None, true, Vec::new(), None)
            .await
        {
            Ok(pair) => pair,
            Err(e) => {
                self.emit_voice_error(&e, "turn start").await;
                self.transition_idle_if_no_active_turn("turn_start_error")
                    .await;
                return Err(e);
            }
        };
        Ok(json!({
            "transcript": cleaned_text,
            "started_turn": true,
            "turn_id": turn_id,
            "session_id": session_id,
        }))
    }

    pub async fn handle_voice_wake(
        &self,
        wake_word: String,
        confidence: f64,
    ) -> Result<Value, ChampoError> {
        if self.active_turn.lock().await.is_some() {
            self.cancel_turn(None).await;
        }
        if let Some(ref vc) = self.voice {
            if vc.is_speaking() {
                *self.speaking_turn_id.lock().await = None;
                vc.stop_tts().await;
            }
        }
        let cur = self.current_state().await;
        if cur != AssistantState::Idle && cur != AssistantState::Listening {
            let _ = self
                .transition_state(AssistantState::Idle, None, "wake_barge_in")
                .await;
        }
        {
            let mut throttle = self.voice_partial_throttle.lock().await;
            *throttle = VoicePartialThrottle::default();
        }
        self.sfx.play(SfxName::Listen);
        self.transition_state(AssistantState::Listening, None, "wake_detected")
            .await?;
        self.emit(&json!({
            "type": "voice.wake",
            "wake_word": wake_word,
            "confidence": confidence,
        }))
        .await;
        Ok(json!({ "accepted": true }))
    }

    pub async fn handle_voice_speech_end(
        self: &Arc<Self>,
        audio_wav_b64: String,
        _duration_ms: u64,
    ) -> Result<Value, ChampoError> {
        let Some(ref vc) = self.voice else {
            return Err(ChampoError::new(
                ErrorCode::NotFound,
                "Voice controller unavailable.",
            ));
        };
        let wav = match BASE64_STANDARD
            .decode(audio_wav_b64.trim())
            .map_err(|_| ChampoError::invalid_request("Invalid base64 audio_wav_b64 payload."))
        {
            Ok(w) => w,
            Err(e) => {
                self.emit_voice_error(&e, "audio decode").await;
                self.transition_idle_if_no_active_turn("stt_error").await;
                return Err(e);
            }
        };
        let _ = self
            .transition_state(AssistantState::Processing, None, "transcribing")
            .await;
        let res = match vc.transcribe_wav_final(&wav).await {
            Ok(r) => r,
            Err(e) => {
                self.emit_voice_error(&e, "transcription").await;
                self.transition_idle_if_no_active_turn("stt_error").await;
                return Err(e);
            }
        };
        let cleaned_text = strip_end_trigger(&res.text, &self.config.ptt_end_phrases)
            .map(|(cleaned, _)| cleaned)
            .unwrap_or_else(|| res.text.trim().to_string());
        info!(
            engine = %res.engine,
            wav_bytes = wav.len(),
            transcript_chars = cleaned_text.chars().count(),
            stt_ms = res.duration_ms,
            "Wake-word transcription finished"
        );
        self.emit(&json!({
            "type": "voice.transcript",
            "text": cleaned_text,
            "engine": res.engine,
            "language": res.language,
            "duration_ms": res.duration_ms,
        }))
        .await;
        if cleaned_text.trim().is_empty() {
            warn!(wav_bytes = wav.len(), "Wake-word transcription produced empty text");
            self.transition_idle_if_no_active_turn("empty_transcript")
                .await;
            return Ok(json!({ "transcript": "", "started_turn": false }));
        }
        let (turn_id, session_id) = match self
            .start_turn(cleaned_text.clone(), None, None, None, true, Vec::new(), None)
            .await
        {
            Ok(pair) => pair,
            Err(e) => {
                self.emit_voice_error(&e, "turn start").await;
                self.transition_idle_if_no_active_turn("turn_start_error")
                    .await;
                return Err(e);
            }
        };
        Ok(json!({
            "transcript": cleaned_text,
            "started_turn": true,
            "turn_id": turn_id,
            "session_id": session_id,
        }))
    }

    pub async fn handle_voice_speech_partial(
        &self,
        audio_wav_b64: String,
    ) -> Result<Value, ChampoError> {
        let Some(ref vc) = self.voice else {
            return Ok(json!({ "text": "" }));
        };
        if !self.allow_partial_stt(vc, 0).await {
            return Ok(json!({ "text": "" }));
        }
        let wav = BASE64_STANDARD
            .decode(audio_wav_b64.trim())
            .map_err(|_| ChampoError::invalid_request("Invalid base64 audio_wav_b64 payload."))?;
        if let Ok(res) = vc.transcribe_wav(&wav).await {
            if !res.text.trim().is_empty() {
                self.emit(&json!({
                    "type": "voice.partial",
                    "text": res.text,
                    "engine": res.engine,
                }))
                .await;
                return Ok(json!({ "text": res.text }));
            }
        }
        Ok(json!({ "text": "" }))
    }

    pub async fn enroll_wake_sample(&self, sample_index: u8) -> Result<Value, ChampoError> {
        let Some(ref vc) = self.voice else {
            return Err(ChampoError::new(
                ErrorCode::NotFound,
                "Voice controller unavailable.",
            ));
        };
        let path = vc.enroll_wake_sample(sample_index).await?;
        self.sfx.play(SfxName::Confirm);
        Ok(json!({
            "sample_index": sample_index,
            "path": path.to_string_lossy(),
        }))
    }

    pub async fn clear_wake_enrollment(&self) -> Result<Value, ChampoError> {
        let Some(ref vc) = self.voice else {
            return Ok(json!({ "removed": 0 }));
        };
        let removed = vc.clear_wake_enrollment().await?;
        Ok(json!({ "removed": removed }))
    }

    pub async fn build_snapshot(&self, message_limit: usize) -> Result<Value, ChampoError> {
        let now = now_ms();
        let session = self.store.get_or_create_active().await?;
        let (messages, has_more) = self
            .store
            .list_messages(&session.id, message_limit, None)
            .await?;
        let oldest_seq = messages.first().map(|m| m.seq);
        let public_msgs: Vec<_> = messages.iter().map(|m| m.to_public()).collect();

        let (active_turn_id, active_turn_pub) = {
            let guard = self.active_turn.lock().await;
            match guard.as_ref() {
                Some(h) => (Some(h.pub_state.turn_id.clone()), Some(h.pub_state.clone())),
                None => (None, None),
            }
        };

        let pending_payload: Vec<Value> = self
            .confirmation_gate
            .list_pending()
            .into_iter()
            .map(|req| {
                json!({
                    "confirm_id": req.confirm_id,
                    "turn_id": active_turn_id,
                    "call_id": req.call_id,
                    "tool_name": req.tool_name,
                    "tier": req.tier.as_u8(),
                    "description": req.description,
                    "arguments": req.arguments,
                    "expires_at_ms": req.expires_at_ms,
                    "remaining_ms": req.remaining_ms,
                    "auto_open": req.auto_open,
                })
            })
            .collect();

        let state = self.current_state().await;
        let active_provider = self.providers.active_provider.read().await.clone();
        let active_model = self.providers.active_model.read().await.clone();
        let routing_mode = *self.providers.routing_mode.read().await;
        let fallback_enabled = *self.providers.fallback_enabled.read().await;
        let context_transfer_policy = *self.providers.context_transfer_policy.read().await;
        let thinking_level = *self.providers.thinking_level.read().await;
        let providers = self.providers.provider_catalog_snapshot().await;
        let usage_session = self.providers.usage_snapshot().await;
        let voice = self.voice_status().await;

        Ok(json!({
            "type": "snapshot",
            "protocol_version": PROTOCOL_VERSION,
            "server_time_ms": now,
            "state": state.as_wire(),
            "session_id": session.id,
            "active_turn_id": active_turn_id,
            "active_turn": active_turn_pub,
            "active_provider": active_provider,
            "active_model": active_model,
            "routing_mode": routing_mode.as_str(),
            "fallback_enabled": fallback_enabled,
            "context_transfer_policy": context_transfer_policy.as_str(),
            "thinking_level": thinking_level.map(|t| t.as_str()),
            "providers": providers,
            "messages": public_msgs,
            "has_more_messages": has_more,
            "oldest_seq": oldest_seq,
            "pending_confirmations": pending_payload,
            "usage_session": usage_session,
            "voice": voice,
        }))
    }

    pub async fn reset_session(&self) -> Result<Session, ChampoError> {
        if self.active_turn.lock().await.is_some() {
            return Err(ChampoError::busy(
                "Cannot reset conversation while a turn is active.",
            ));
        }
        self.store.reset_session(None).await
    }

    pub async fn list_sessions(&self, limit: usize) -> Result<Vec<SessionListItem>, ChampoError> {
        self.store.list_sessions(limit).await
    }

    pub async fn load_session(&self, session_id: &str) -> Result<Session, ChampoError> {
        if self.active_turn.lock().await.is_some() {
            return Err(ChampoError::busy(
                "Cannot switch sessions while a turn is active.",
            ));
        }
        self.store.switch_session(session_id).await
    }

    pub async fn delete_session(&self, session_id: &str) -> Result<bool, ChampoError> {
        if self.active_turn.lock().await.is_some() {
            return Err(ChampoError::busy(
                "Cannot delete sessions while a turn is active.",
            ));
        }
        self.store.delete_session(session_id).await
    }

    pub async fn rename_session(&self, session_id: &str, title: &str) -> Result<bool, ChampoError> {
        self.store.rename_session(session_id, title).await
    }

    pub async fn pin_session(&self, session_id: &str, pinned: bool) -> Result<bool, ChampoError> {
        self.store.pin_session(session_id, pinned).await
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn set_provider(
        &self,
        provider: Option<String>,
        model: Option<String>,
        routing_mode: Option<RoutingMode>,
        fallback_enabled: Option<bool>,
        context_transfer_policy: Option<ContextTransferPolicy>,
        thinking_level: Option<Option<ThinkingLevel>>,
        transfer_decision: Option<TransferDecision>,
    ) -> Result<ProviderSetOutcome, ChampoError> {
        if self.active_turn.lock().await.is_some() {
            return Err(ChampoError::busy(
                "Cannot change provider settings while a turn is active.",
            ));
        }

        let current_provider = self.providers.active_provider.read().await.clone();
        let current_model = self.providers.active_model.read().await.clone();
        let current_thinking = *self.providers.thinking_level.read().await;
        let effective_policy = context_transfer_policy
            .unwrap_or(*self.providers.context_transfer_policy.read().await);

        let switching_provider = provider.is_some();
        let target_provider = provider.unwrap_or_else(|| current_provider.clone());
        let target_model_opt = if model.is_some() {
            model
        } else if target_provider == current_provider {
            Some(current_model.clone())
        } else {
            None
        };
        let target_thinking = match thinking_level {
            Some(explicit) => explicit,
            None => {
                if target_provider == current_provider
                    && target_model_opt.as_deref() == Some(current_model.as_str())
                {
                    current_thinking
                } else {
                    None
                }
            }
        };

        let (valid_provider, valid_model, valid_thinking) = self.providers.validate_selection(
            &target_provider,
            target_model_opt.as_deref(),
            target_thinking,
        )?;

        let mut session_reset = false;
        let session = self.store.get_or_create_active().await?;
        let (msgs, _) = self
            .store
            .list_messages(&session.id, HISTORY_PAGE_SIZE, None)
            .await?;
        let has_messages = !msgs.is_empty();

        let effective_from = session
            .provider_scope
            .as_deref()
            .unwrap_or(current_provider.as_str());

        let action = if !switching_provider || !has_messages || effective_from == valid_provider {
            ContextTransferAction::ProceedCarry
        } else if let Some(dec) = transfer_decision {
            match dec {
                TransferDecision::CarryOver => ContextTransferAction::ProceedCarry,
                TransferDecision::Isolated => ContextTransferAction::ProceedIsolated,
            }
        } else {
            match effective_policy {
                ContextTransferPolicy::CarryOver => ContextTransferAction::ProceedCarry,
                ContextTransferPolicy::Isolated => ContextTransferAction::ProceedIsolated,
                ContextTransferPolicy::Ask => ContextTransferAction::AskUser,
            }
        };

        if action == ContextTransferAction::AskUser {
            return Ok(ProviderSetOutcome {
                session_reset: false,
                pending_transfer: Some(PendingTransferInfo {
                    session_id: session.id,
                    from_provider: effective_from.to_string(),
                    to_provider: valid_provider,
                    to_model: valid_model,
                    message_count: msgs.len(),
                }),
                provider_updated_event: None,
            });
        }

        if let Some(ctp) = context_transfer_policy {
            *self.providers.context_transfer_policy.write().await = ctp;
        }
        if let Some(rm) = routing_mode {
            *self.providers.routing_mode.write().await = rm;
        }
        if let Some(fb) = fallback_enabled {
            *self.providers.fallback_enabled.write().await = fb;
        }
        *self.providers.active_provider.write().await = valid_provider.clone();
        *self.providers.active_model.write().await = valid_model.clone();
        *self.providers.thinking_level.write().await = valid_thinking;

        if action == ContextTransferAction::ProceedIsolated {
            self.store
                .reset_session(Some(valid_provider.clone()))
                .await?;
            session_reset = true;
        } else {
            let _ = self
                .store
                .set_provider_scope(&session.id, Some(valid_provider.clone()))
                .await;
        }

        let provider_updated_event = if session_reset {
            None
        } else {
            let catalog = self.providers.provider_catalog_snapshot().await;
            Some(json!({
                "type": "provider.updated",
                "active_provider": valid_provider,
                "active_model": valid_model,
                "routing_mode": self.providers.routing_mode.read().await.as_str(),
                "fallback_enabled": *self.providers.fallback_enabled.read().await,
                "context_transfer_policy": self.providers.context_transfer_policy.read().await.as_str(),
                "thinking_level": valid_thinking.map(|t| t.as_str()),
                "providers": catalog,
            }))
        };

        Ok(ProviderSetOutcome {
            session_reset,
            pending_transfer: None,
            provider_updated_event,
        })
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn start_turn(
        self: &Arc<Self>,
        text: String,
        session_id: Option<String>,
        provider_override: Option<String>,
        model_override: Option<String>,
        speak_reply: bool,
        attachments: Vec<Value>,
        working_dir: Option<String>,
    ) -> Result<(String, String), ChampoError> {
        let trimmed = text.trim();
        if trimmed.is_empty() && attachments.is_empty() {
            return Err(ChampoError::invalid_request(
                "Message text cannot be empty when no attachments are provided.",
            ));
        }

        let image_count = attachments
            .iter()
            .filter(|a| a.get("kind").and_then(Value::as_str) == Some("image"))
            .count();
        if image_count > 1 {
            return Err(ChampoError::invalid_request(
                "At most 1 image attachment per message is supported.",
            ));
        }

        // Validate explicit overrides up front before mutating any state.
        if let Some(ref p_ovr) = provider_override {
            self.providers
                .validate_selection(p_ovr, model_override.as_deref(), None)?;
        }

        let turn_id = format!("turn_{}", &Uuid::new_v4().simple().to_string()[..12]);
        // Atomically reserve active_turn to prevent concurrent chat.send TOCTOU races.
        {
            let mut guard = self.active_turn.lock().await;
            if guard.is_some() {
                return Err(ChampoError::busy("Another turn is already in progress."));
            }
            *guard = Some(ActiveTurnHandle {
                pub_state: ActiveTurnPublic {
                    turn_id: turn_id.clone(),
                    provider: String::new(),
                    model: String::new(),
                    partial_text: String::new(),
                    last_seq: 0,
                },
                session_id: String::new(),
                task: None,
            });
        }

        let setup_res: Result<TurnSetup, ChampoError> = async {
            let session = match session_id {
                Some(sid) => self
                    .store
                    .get_session(&sid)
                    .await?
                    .ok_or_else(|| ChampoError::not_found(format!("Session not found: {sid}")))?,
                None => self.store.get_or_create_active().await?,
            };

            let (prior_history, _) = self
                .store
                .list_messages(&session.id, HISTORY_PAGE_SIZE, None)
                .await?;

            let user_msg = Message {
                id: format!("msg_{}", &Uuid::new_v4().simple().to_string()[..12]),
                session_id: session.id.clone(),
                seq: 0,
                role: Role::User,
                content: text.clone(),
                tool_calls: Vec::new(),
                tool_result: None,
                provider: None,
                model: None,
                created_at_ms: now_ms(),
                attachments,
                provider_metadata: Map::new(),
            };

            let has_images = !user_msg.image_attachments().is_empty();
            let prior_used_gmail = prior_history.iter().any(|m| {
                m.tool_calls.iter().any(|tc| is_gmail_tool(&tc.name))
                    || m.tool_result
                        .as_ref()
                        .is_some_and(|tr| is_gmail_tool(&tr.name))
            });
            let privacy_google_only =
                prior_used_gmail || is_email_privacy_prompt(&user_msg.content);

            let prev_user = prior_history.iter().rev().find(|m| m.role == Role::User);
            let prev_assistant = prior_history.iter().rev().find(|m| m.role == Role::Assistant);
            let previous_turn_had_code = prev_user
                .map(|m| is_programming_prompt(&m.content))
                .unwrap_or(false)
                || prev_assistant
                    .map(|m| m.content.contains("```"))
                    .unwrap_or(false);
            let sticky_provider = prev_assistant
                .and_then(|m| m.provider.as_deref())
                .filter(|_| !privacy_google_only && !has_images);
            let sticky_model = prev_assistant
                .and_then(|m| m.model.as_deref())
                .filter(|_| sticky_provider.is_some());

            let saved_prefs = self.store.list_preferences().await.unwrap_or_default();
            let response_style_pref = ResponseStylePref::from_preferences(&saved_prefs);
            let has_prior_turns = prev_user.is_some();
            let rendered_user = user_msg.rendered_user_text();
            let turn_style = classify_turn(
                &rendered_user,
                has_prior_turns,
                speak_reply,
                response_style_pref,
            );

            // Validate & resolve route BEFORE performing barge-in side effects or persisting user_msg.
            let route = self
                .providers
                .decide_route(
                    &rendered_user,
                    has_images,
                    privacy_google_only,
                    provider_override.as_deref(),
                    model_override.as_deref(),
                    previous_turn_had_code,
                    sticky_provider,
                    sticky_model,
                    turn_style.intent,
                )
                .await?;

            // Barge-in: stop active TTS or listening only after session & route are valid.
            if let Some(ref vc) = self.voice {
                if vc.is_speaking() {
                    *self.speaking_turn_id.lock().await = None;
                    vc.stop_tts().await;
                }
                vc.recorder.cancel().await;
            }
            let cur_state = self.current_state().await;
            if cur_state == AssistantState::Speaking
                || cur_state == AssistantState::Listening
                || cur_state == AssistantState::Error
            {
                let _ = self
                    .transition_state(AssistantState::Idle, None, "new_turn_barge_in")
                    .await;
            }

            // Avoid persisting an orphaned user message if cancelled while setting up.
            {
                let guard = self.active_turn.lock().await;
                if !guard
                    .as_ref()
                    .is_some_and(|h| h.pub_state.turn_id == turn_id)
                {
                    return Err(ChampoError::new(
                        ErrorCode::Unknown,
                        "Turn cancelled during setup.",
                    ));
                }
            }

            let saved_user_msg = self.store.append_message(&session.id, user_msg).await?;
            let mut history = prior_history;
            history.push(saved_user_msg.clone());
            Ok(TurnSetup {
                session,
                saved_user_msg,
                history,
                route,
                gmail_thread: privacy_google_only,
                turn_style,
                saved_prefs,
            })
        }
        .await;

        let TurnSetup {
            session,
            saved_user_msg,
            history,
            route,
            gmail_thread,
            turn_style,
            saved_prefs,
        } = match setup_res {
            Ok(v) => v,
            Err(err) => {
                self.clear_active_turn(&turn_id).await;
                return Err(err);
            }
        };

        {
            let mut guard = self.active_turn.lock().await;
            match guard.as_mut() {
                Some(h) if h.pub_state.turn_id == turn_id => {
                    h.pub_state.provider = route.provider_id.clone();
                    h.pub_state.model = route.model.clone();
                    h.session_id = session.id.clone();
                }
                _ => {
                    // Turn was cancelled while setting up.
                    return Ok((turn_id, session.id));
                }
            }
        }

        let orch = Arc::clone(self);
        let tid_spawn = turn_id.clone();
        let sess_clone = session.clone();
        let sid_return = session.id.clone();
        let task = tokio::spawn(async move {
            orch.run_turn(
                tid_spawn,
                sess_clone,
                saved_user_msg,
                history,
                route,
                provider_override,
                speak_reply,
                working_dir,
                gmail_thread,
                turn_style,
                saved_prefs,
            )
            .await;
        });

        {
            let mut guard = self.active_turn.lock().await;
            match guard.as_mut() {
                Some(h) if h.pub_state.turn_id == turn_id => {
                    h.task = Some(task);
                }
                _ => {
                    // Cancelled between spawn and storing handle — abort immediately!
                    task.abort();
                }
            }
        }

        Ok((turn_id, sid_return))
    }

    pub async fn cancel_turn(&self, target_turn_id: Option<&str>) -> bool {
        let handle = {
            let mut guard = self.active_turn.lock().await;
            let matches = match (guard.as_ref(), target_turn_id) {
                (Some(h), Some(tid)) => h.pub_state.turn_id == tid,
                (Some(_), None) => true,
                (None, _) => false,
            };
            if matches {
                guard.take()
            } else {
                None
            }
        };

        let Some(h) = handle else {
            if let Some(ref vc) = self.voice {
                if vc.is_speaking() {
                    *self.speaking_turn_id.lock().await = None;
                    vc.stop_tts().await;
                    let _ = self
                        .transition_state(AssistantState::Idle, None, "barge_in")
                        .await;
                    return true;
                }
            }
            if self.current_state().await == AssistantState::Listening {
                if let Some(ref vc) = self.voice {
                    vc.recorder.cancel().await;
                }
                let _ = self
                    .transition_state(AssistantState::Idle, None, "listen_cancelled")
                    .await;
                return true;
            }
            return false;
        };
        *self.speaking_turn_id.lock().await = None;
        if let Some(ref vc) = self.voice {
            vc.stop_tts().await;
        }
        self.confirmation_gate.cancel_all();
        if let Some(task) = h.task {
            task.abort();
        }
        let done_ev = make_chat_done(
            &h.pub_state.turn_id,
            &h.session_id,
            true,
            None,
            &h.pub_state.provider,
            &h.pub_state.model,
            false,
            false,
            Usage::default(),
        );
        self.emit(&done_ev).await;
        let _ = self
            .transition_state(
                AssistantState::Idle,
                Some(&h.pub_state.turn_id),
                "turn_cancelled",
            )
            .await;
        true
    }

    #[allow(clippy::too_many_arguments)]
    async fn run_turn(
        self: Arc<Self>,
        turn_id: String,
        session: Session,
        user_msg: Message,
        history: Vec<Message>,
        mut route: crate::providers::router::RouteDecision,
        provider_override: Option<String>,
        speak_reply: bool,
        working_dir: Option<String>,
        mut gmail_thread: bool,
        turn_style: TurnStylePlan,
        saved_prefs: BTreeMap<String, String>,
    ) {
        if self.current_state().await == AssistantState::Error {
            let _ = self
                .transition_state(AssistantState::Idle, None, "error_recovery")
                .await;
        }
        if let Err(err) = self
            .transition_state(
                AssistantState::Processing,
                Some(&turn_id),
                "streaming_response",
            )
            .await
        {
            warn!(error = %err, "FSM failed to enter PROCESSING");
        }

        let policy = *self.providers.context_transfer_policy.read().await;
        let per_turn_isolated = (provider_override.is_some()
            && session.provider_scope.as_deref() != Some(route.provider_id.as_str())
            && policy != ContextTransferPolicy::CarryOver)
            || (gmail_thread && route.provider_id != "gemini");

        let mut working_history = if per_turn_isolated {
            vec![user_msg.clone()]
        } else {
            history
        };
        let mut current_turn_msgs = vec![user_msg.clone()];

        let ctx_initial = if per_turn_isolated {
            build_request_context(
                &current_turn_msgs,
                "",
                0,
                self.config.context_max_tokens,
                self.config.context_recent_messages,
                self.config.context_tool_output_max_chars,
            )
        } else {
            build_request_context(
                &working_history,
                &session.summary,
                session.summary_through_seq,
                self.config.context_max_tokens,
                self.config.context_recent_messages,
                self.config.context_tool_output_max_chars,
            )
        };

        let mut system_prompt = DEFAULT_SYSTEM_PROMPT.to_string();
        if !per_turn_isolated && !ctx_initial.summary_block.is_empty() {
            system_prompt.push_str("\n\n");
            system_prompt.push_str(&ctx_initial.summary_block);
        }
        if let Some(wd) = working_dir.filter(|w| !w.trim().is_empty()) {
            system_prompt.push_str(&format!("\n\n[Active Working Directory]\n{wd}"));
        }
        if !saved_prefs.is_empty() {
            system_prompt.push_str("\n\n[Saved User Preferences]\n");
            for (k, v) in &saved_prefs {
                system_prompt.push_str(&format!("- {k}: {v}\n"));
            }
        }
        system_prompt.push_str("\n\n");
        system_prompt.push_str(&turn_style.prompt_directive());

        let tool_defs = self
            .tool_registry
            .list_definitions(self.config.enable_dev_tools);
        let thinking_level = *self.providers.thinking_level.read().await;
        let gen_opts = GenerationOptions {
            temperature: None,
            thinking_level,
            reasoning_effort: Some(turn_style.groq_reasoning_effort()),
        };
        let allow_history_on_fallback = policy == ContextTransferPolicy::CarryOver;

        let mut chunk_seq: u64 = 0;
        let mut final_provider = route.provider_id.clone();
        let mut final_model = route.model.clone();
        let mut fallback_used = false;
        let mut context_isolated = per_turn_isolated;
        let mut total_usage = Usage::default();
        let mut final_saved_msg: Option<Message> = None;

        let max_rounds = self.config.max_tool_rounds.max(1);
        let tts_tx = if speak_reply {
            if let Some(ref vc) = self.voice {
                let orch_sp = Arc::clone(&self);
                let tid_sp = turn_id.clone();
                let orch_lvl = Arc::clone(&self);
                *self.speaking_turn_id.lock().await = Some(turn_id.clone());
                vc.start_tts_stream(
                    move |speaking, sentence, duration_ms| {
                        let o = Arc::clone(&orch_sp);
                        let t = tid_sp.clone();
                        async move {
                            if speaking {
                                *o.speaking_turn_id.lock().await = Some(t.clone());
                                o.emit(&json!({
                                    "type": "tts.speaking",
                                    "turn_id": t,
                                    "speaking": true,
                                    "sentence": sentence,
                                    "duration_ms": duration_ms,
                                }))
                                .await;
                                let _ = o
                                    .transition_state(
                                        AssistantState::Speaking,
                                        Some(&t),
                                        "tts_speaking",
                                    )
                                    .await;
                            } else {
                                let still_owner = {
                                    let mut guard = o.speaking_turn_id.lock().await;
                                    if guard.as_deref() == Some(t.as_str()) {
                                        *guard = None;
                                        true
                                    } else {
                                        false
                                    }
                                };
                                if !still_owner {
                                    return;
                                }
                                o.emit(&json!({
                                    "type": "tts.speaking",
                                    "turn_id": t,
                                    "speaking": false,
                                    "sentence": "",
                                    "duration_ms": 0,
                                }))
                                .await;
                                if o.current_state().await == AssistantState::Speaking {
                                    let _ = o
                                        .transition_state(
                                            AssistantState::Idle,
                                            Some(&t),
                                            "tts_finished",
                                        )
                                        .await;
                                }
                            }
                        }
                    },
                    move |level| {
                        let o = Arc::clone(&orch_lvl);
                        async move {
                            let rounded = (level.clamp(0.0, 1.0) * 1000.0).round() / 1000.0;
                            o.emit(&json!({
                                "type": "tts.level",
                                "level": rounded,
                            }))
                            .await;
                        }
                    },
                )
                .await
            } else {
                None
            }
        } else {
            None
        };

        for round in 0..=max_rounds {
            let (round_history, round_summary, round_summary_seq) = if context_isolated {
                (&current_turn_msgs, "", 0)
            } else {
                (&working_history, session.summary.as_str(), session.summary_through_seq)
            };
            let ctx = build_request_context(
                round_history,
                round_summary,
                round_summary_seq,
                self.config.context_max_tokens,
                self.config.context_recent_messages,
                self.config.context_tool_output_max_chars,
            );
            let round_tools = if round < max_rounds {
                if route.provider_id == "gemini" {
                    tool_defs.clone()
                } else {
                    tool_defs
                        .iter()
                        .filter(|t| !is_gmail_tool(&t.name))
                        .cloned()
                        .collect()
                }
            } else {
                Vec::new()
            };

            let (tx, mut rx) = mpsc::channel::<StreamChunkEnvelope>(64);
            let providers = Arc::clone(&self.providers);
            let route_clone = route.clone();
            let req_msgs = ctx.messages.clone();
            let turn_msgs_clone = current_turn_msgs.clone();
            let sys_clone = system_prompt.clone();
            let opts_clone = gen_opts.clone();
            let mut stream_task = StreamTaskGuard(Some(tokio::spawn(async move {
                providers
                    .stream_with_fallback(
                        &route_clone,
                        &req_msgs,
                        &turn_msgs_clone,
                        &sys_clone,
                        &round_tools,
                        Some(&opts_clone),
                        allow_history_on_fallback,
                        tx,
                    )
                    .await
            })));

            let mut acc_text = String::new();
            let mut round_tool_calls: Vec<ToolCall> = Vec::new();
            let mut round_meta = Map::new();
            let mut reported_fallback = false;

            while let Some(env) = rx.recv().await {
                final_provider = env.provider_id.clone();
                final_model = env.model.clone();
                if env.fallback_used {
                    fallback_used = true;
                    if env.provider_id != route.provider_id || env.model != route.model {
                        route.provider_id = env.provider_id.clone();
                        route.model = env.model.clone();
                        route.fallback_chain.retain(|(pid, m)| {
                            !(pid == &env.provider_id && m == &env.model)
                        });
                    }
                }
                if env.context_isolated {
                    context_isolated = true;
                }
                if env.stream_reset {
                    acc_text.clear();
                    {
                        let mut guard = self.active_turn.lock().await;
                        if let Some(ref mut h) = *guard {
                            if h.pub_state.turn_id == turn_id {
                                h.pub_state.partial_text.clear();
                            }
                        }
                    }
                    if let Some(ref vc) = self.voice {
                        if vc.is_speaking() {
                            vc.stop_tts().await;
                        }
                    }
                }
                if env.fallback_used && !reported_fallback {
                    reported_fallback = true;
                    if let Some(ref ferr) = env.fallback_error {
                        let err_ev = make_error(
                            ferr.code,
                            &format!(
                                "{} failed ({}); fell back to {} ({}).",
                                ferr.provider.as_deref().unwrap_or("primary"),
                                ferr.message,
                                final_provider,
                                final_model
                            ),
                            true,
                            ferr.provider.as_deref(),
                            Some(&turn_id),
                            None,
                        );
                        self.emit(&err_ev).await;
                    }
                }

                match env.event {
                    StreamEvent::TextDelta(delta) => {
                        acc_text.push_str(&delta);
                        chunk_seq += 1;
                        {
                            let mut guard = self.active_turn.lock().await;
                            if let Some(ref mut h) = *guard {
                                if h.pub_state.turn_id == turn_id {
                                    h.pub_state.provider = final_provider.clone();
                                    h.pub_state.model = final_model.clone();
                                    h.pub_state.partial_text.push_str(&delta);
                                    h.pub_state.last_seq = chunk_seq;
                                }
                            }
                        }
                        let ev = make_chat_chunk(
                            &turn_id,
                            chunk_seq,
                            &delta,
                            &final_provider,
                            &final_model,
                        );
                        self.emit(&ev).await;
                        if let Some(ref tx_tts) = tts_tx {
                            let _ = tx_tts.send(delta);
                        }
                    }
                    StreamEvent::ToolCall(tc) => {
                        round_tool_calls.push(tc);
                    }
                    StreamEvent::TurnComplete {
                        usage,
                        provider_metadata,
                        ..
                    } => {
                        total_usage.prompt_tokens += usage.prompt_tokens;
                        total_usage.completion_tokens += usage.completion_tokens;
                        round_meta = provider_metadata;
                    }
                }
            }

            let stream_res = stream_task.take().await;
            match stream_res {
                Ok(Ok(())) => {
                    if round_tool_calls.is_empty() {
                        if !acc_text.is_empty() {
                            let asst = Message {
                                id: format!("msg_{}", &Uuid::new_v4().simple().to_string()[..12]),
                                session_id: session.id.clone(),
                                seq: 0,
                                role: Role::Assistant,
                                content: acc_text,
                                tool_calls: Vec::new(),
                                tool_result: None,
                                provider: Some(final_provider.clone()),
                                model: Some(final_model.clone()),
                                created_at_ms: now_ms(),
                                attachments: Vec::new(),
                                provider_metadata: round_meta,
                            };
                            final_saved_msg = self.store.append_message(&session.id, asst).await.ok();
                        }
                        break;
                    }

                    // Persist assistant tool-call message
                    let asst_tc_msg = Message {
                        id: format!("msg_{}", &Uuid::new_v4().simple().to_string()[..12]),
                        session_id: session.id.clone(),
                        seq: 0,
                        role: Role::Assistant,
                        content: acc_text,
                        tool_calls: round_tool_calls.clone(),
                        tool_result: None,
                        provider: Some(final_provider.clone()),
                        model: Some(final_model.clone()),
                        created_at_ms: now_ms(),
                        attachments: Vec::new(),
                        provider_metadata: round_meta,
                    };
                    if let Ok(saved) = self.store.append_message(&session.id, asst_tc_msg).await {
                        working_history.push(saved.clone());
                        current_turn_msgs.push(saved);
                    }

                    let _ = self
                        .transition_state(
                            AssistantState::Executing,
                            Some(&turn_id),
                            "executing_tools",
                        )
                        .await;

                    let mut touched_gmail = false;
                    for tc in &round_tool_calls {
                        if is_gmail_tool(&tc.name) {
                            touched_gmail = true;
                        }
                        let tid_status = turn_id.clone();
                        let orch_status = Arc::clone(&self);
                        let tid_confirm = turn_id.clone();
                        let orch_confirm = Arc::clone(&self);

                        let result = self
                            .tool_registry
                            .execute_call(
                                tc,
                                self.config.enable_dev_tools,
                                &self.confirmation_gate,
                                self.config.confirm_timeout_sec,
                                move |update: ToolStatusUpdate| {
                                    let tid = tid_status.clone();
                                    let orch = Arc::clone(&orch_status);
                                    async move {
                                        let mut payload = json!({
                                            "type": "tool.status",
                                            "turn_id": tid,
                                            "call_id": update.call_id,
                                            "tool_name": update.tool_name,
                                            "tier": update.tier.as_u8(),
                                            "status": update.status,
                                            "summary": update.summary,
                                            "toast": update.toast,
                                        });
                                        if let Some(obj) = payload.as_object_mut() {
                                            if !update.detail.is_empty() {
                                                obj.insert("detail".into(), json!(update.detail));
                                            }
                                            if let Some(od) = update.output_dir {
                                                obj.insert("output_dir".into(), json!(od));
                                            }
                                        }
                                        orch.emit(&payload).await;
                                    }
                                },
                                move |req: ConfirmationRequest| {
                                    let tid = tid_confirm.clone();
                                    let orch = Arc::clone(&orch_confirm);
                                    async move {
                                        let payload = json!({
                                            "type": "tool.confirm_request",
                                            "confirm_id": req.confirm_id,
                                            "turn_id": tid,
                                            "call_id": req.call_id,
                                            "tool_name": req.tool_name,
                                            "tier": req.tier.as_u8(),
                                            "description": req.description,
                                            "arguments": req.arguments,
                                            "expires_at_ms": req.expires_at_ms,
                                            "remaining_ms": req.remaining_ms,
                                            "auto_open": req.auto_open,
                                        });
                                        orch.emit(&payload).await;
                                    }
                                },
                            )
                            .await;

                        let tool_msg = Message {
                            id: format!("msg_{}", &Uuid::new_v4().simple().to_string()[..12]),
                            session_id: session.id.clone(),
                            seq: 0,
                            role: Role::Tool,
                            content: result.content.clone(),
                            tool_calls: Vec::new(),
                            tool_result: Some(result),
                            provider: None,
                            model: None,
                            created_at_ms: now_ms(),
                            attachments: Vec::new(),
                            provider_metadata: Map::new(),
                        };
                        if let Ok(saved) = self.store.append_message(&session.id, tool_msg).await {
                            working_history.push(saved.clone());
                            current_turn_msgs.push(saved);
                        }
                    }

                    // Enforce Gmail privacy lock if a Gmail tool ran under a non-Gemini route.
                    if touched_gmail {
                        gmail_thread = true;
                        if route.provider_id != "gemini" {
                            route.provider_id = "gemini".to_string();
                            route.model = self.config.default_gemini_model.clone();
                            route.fallback_provider_id = None;
                            route.fallback_model = None;
                            route.fallback_chain.clear();
                            route.reason = "privacy_google_only".to_string();
                        }
                    }

                    let _ = self
                        .transition_state(
                            AssistantState::Processing,
                            Some(&turn_id),
                            "streaming_response",
                        )
                        .await;
                }
                Ok(Err(err)) => {
                    self.clear_active_turn(&turn_id).await;
                    let err_ev = make_error(
                        err.code,
                        &err.message,
                        false,
                        err.provider.as_deref().or(Some(&final_provider)),
                        Some(&turn_id),
                        None,
                    );
                    self.emit(&err_ev).await;
                    let done_ev = make_chat_done(
                        &turn_id,
                        &session.id,
                        false,
                        None,
                        &final_provider,
                        &final_model,
                        fallback_used,
                        context_isolated,
                        total_usage,
                    );
                    self.emit(&done_ev).await;
                    self.recover_error_to_idle(Some(&turn_id), "provider_error")
                        .await;
                    return;
                }
                Err(join_err) => {
                    if !join_err.is_cancelled() {
                        self.clear_active_turn(&turn_id).await;
                        let err_ev = make_error(
                            ErrorCode::Unknown,
                            &format!("Turn task failed: {join_err}"),
                            false,
                            Some(&final_provider),
                            Some(&turn_id),
                            None,
                        );
                        self.emit(&err_ev).await;
                        let done_ev = make_chat_done(
                            &turn_id,
                            &session.id,
                            false,
                            None,
                            &final_provider,
                            &final_model,
                            fallback_used,
                            context_isolated,
                            total_usage,
                        );
                        self.emit(&done_ev).await;
                        self.recover_error_to_idle(Some(&turn_id), "internal_error")
                            .await;
                    }
                    return;
                }
            }
        }

        if !context_isolated || session.provider_scope.is_none() {
            let _ = self
                .store
                .set_provider_scope(&session.id, Some(final_provider.clone()))
                .await;
        }

        let has_spoken_output = tts_tx.is_some()
            && final_saved_msg
                .as_ref()
                .is_some_and(|m| !m.content.trim().is_empty());
        self.clear_active_turn(&turn_id).await;
        let pub_msg = final_saved_msg.as_ref().map(|m| m.to_public());
        let done_ev = make_chat_done(
            &turn_id,
            &session.id,
            false,
            pub_msg.as_ref(),
            &final_provider,
            &final_model,
            fallback_used,
            context_isolated,
            total_usage,
        );
        self.emit(&done_ev).await;
        let cur_state = self.current_state().await;
        if cur_state != AssistantState::Speaking {
            if has_spoken_output && cur_state == AssistantState::Processing {
                // Transition to SPEAKING before dropping `tts_tx` so the TTS task cannot
                // exit and emit `tts_finished` before `tts_queued` is recorded.
                let _ = self
                    .transition_state(AssistantState::Speaking, Some(&turn_id), "tts_queued")
                    .await;
            } else {
                let _ = self
                    .transition_state(AssistantState::Idle, Some(&turn_id), "turn_complete")
                    .await;
            }
        }
        // Drop the sole sender now so VoiceController flushes any buffered final sentence
        // and deterministically transitions SPEAKING -> IDLE upon completion.
        drop(tts_tx);

        if !context_isolated
            && ctx_initial.needs_compaction
            && ctx_initial.compact_through_seq > session.summary_through_seq
        {
            let orch_bg = Arc::clone(&self);
            let sid_bg = session.id.clone();
            let prior_sum = session.summary.clone();
            let compact_msgs = ctx_initial.compactable_messages;
            let through_seq = ctx_initial.compact_through_seq;
            let (pid_bg, model_bg) = if gmail_thread {
                (
                    "gemini".to_string(),
                    self.config.default_gemini_model.clone(),
                )
            } else {
                (final_provider.clone(), final_model.clone())
            };
            tokio::spawn(async move {
                orch_bg
                    .run_compaction(
                        sid_bg,
                        prior_sum,
                        compact_msgs,
                        through_seq,
                        pid_bg,
                        model_bg,
                    )
                    .await;
            });
        }
    }

    async fn clear_active_turn(&self, turn_id: &str) {
        let mut guard = self.active_turn.lock().await;
        if guard
            .as_ref()
            .is_some_and(|h| h.pub_state.turn_id == turn_id)
        {
            *guard = None;
        }
    }

    async fn run_compaction(
        self: Arc<Self>,
        session_id: String,
        existing_summary: String,
        compactable: Vec<Message>,
        through_seq: i64,
        provider_id: String,
        model: String,
    ) {
        let Ok(provider) = self.providers.get_provider(&provider_id) else {
            return;
        };
        let prompt = build_compaction_prompt(&existing_summary, &compactable);
        let msg = Message {
            id: format!("compact_{}", &Uuid::new_v4().simple().to_string()[..8]),
            session_id: session_id.clone(),
            seq: 1,
            role: Role::User,
            content: prompt,
            tool_calls: Vec::new(),
            tool_result: None,
            provider: None,
            model: None,
            created_at_ms: now_ms(),
            attachments: Vec::new(),
            provider_metadata: Map::new(),
        };
        let (tx, mut rx) = mpsc::channel::<StreamEvent>(32);
        let prov = Arc::clone(&provider);
        let m_owned = model.clone();
        let prod = tokio::spawn(async move {
            prov.stream_turn(&[msg], "", &m_owned, &[], None, tx).await
        });
        let mut summary_out = String::new();
        while let Some(ev) = rx.recv().await {
            if let StreamEvent::TextDelta(d) = ev {
                summary_out.push_str(&d);
            }
        }
        if matches!(prod.await, Ok(Ok(())))
            && !summary_out.trim().is_empty()
            && self
                .store
                .update_summary(&session_id, summary_out.trim(), through_seq)
                .await
                .is_ok()
        {
            info!(session_id, through_seq, "Updated rolling conversation summary");
        }
    }
}

struct StreamTaskGuard<T>(Option<tokio::task::JoinHandle<T>>);

impl<T> StreamTaskGuard<T> {
    fn take(&mut self) -> tokio::task::JoinHandle<T> {
        self.0.take().expect("StreamTaskGuard handle already taken")
    }
}

impl<T> Drop for StreamTaskGuard<T> {
    fn drop(&mut self) {
        if let Some(handle) = self.0.take() {
            handle.abort();
        }
    }
}
