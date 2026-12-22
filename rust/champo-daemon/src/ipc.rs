use crate::config::ChampoConfig;
use crate::fsm::AssistantFsm;
use crate::secrets::SecretStore;
use crate::storage::SqliteMemoryStore;
use champo_proto::protocol::{
    encode_ndjson, make_response, make_voice_updated, parse_client_request, ClientRequest,
    MAX_NDJSON_LINE_BYTES, PROTOCOL_VERSION,
};
use champo_proto::{
    now_ms, AssistantState, ChampoError, ContextTransferPolicy, ErrorCode, RoutingMode, SttMode,
    ThinkingLevel, VoiceStatus,
};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::env;
use std::fs;
use std::io::ErrorKind;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::io::FromRawFd;
use std::os::unix::net::{UnixListener as StdUnixListener, UnixStream as StdUnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::{mpsc, Mutex, RwLock};
use tracing::{debug, info, warn};
use uuid::Uuid;

const CLIENT_QUEUE_CAPACITY: usize = 256;

struct ClientEntry {
    tx: mpsc::Sender<Arc<Vec<u8>>>,
    role: Option<String>,
    subscriptions: Option<HashSet<String>>,
}

/// Runtime state shared across all connected IPC clients.
pub struct DaemonRuntime {
    pub config: ChampoConfig,
    pub store: SqliteMemoryStore,
    pub secrets: SecretStore,
    pub fsm: Mutex<AssistantFsm>,
    pub active_provider: RwLock<String>,
    pub active_model: RwLock<String>,
    pub routing_mode: RwLock<RoutingMode>,
    pub fallback_enabled: RwLock<bool>,
    pub context_transfer_policy: RwLock<ContextTransferPolicy>,
    pub thinking_level: RwLock<Option<ThinkingLevel>>,
    pub tts_enabled: RwLock<bool>,
    pub stt_mode: RwLock<SttMode>,
    pub ducking_enabled: RwLock<bool>,
    clients: RwLock<HashMap<String, ClientEntry>>,
    last_activity_ms: AtomicU64,
}

impl DaemonRuntime {
    pub fn new(config: ChampoConfig, store: SqliteMemoryStore, secrets: SecretStore) -> Arc<Self> {
        let active_provider = config.default_provider.clone();
        let active_model = config.active_default_model().to_string();
        let routing_mode = config.routing_mode;
        let fallback_enabled = config.fallback_enabled;
        let context_transfer_policy = config.context_transfer_policy;
        let thinking_level = config.thinking_level;
        let tts_enabled = config.tts_enabled;
        let stt_mode = config.stt_mode;
        let ducking_enabled = config.ducking_enabled;

        Arc::new(Self {
            config,
            store,
            secrets,
            fsm: Mutex::new(AssistantFsm::default()),
            active_provider: RwLock::new(active_provider),
            active_model: RwLock::new(active_model),
            routing_mode: RwLock::new(routing_mode),
            fallback_enabled: RwLock::new(fallback_enabled),
            context_transfer_policy: RwLock::new(context_transfer_policy),
            thinking_level: RwLock::new(thinking_level),
            tts_enabled: RwLock::new(tts_enabled),
            stt_mode: RwLock::new(stt_mode),
            ducking_enabled: RwLock::new(ducking_enabled),
            clients: RwLock::new(HashMap::new()),
            last_activity_ms: AtomicU64::new(now_ms().max(0) as u64),
        })
    }

    pub fn touch_activity(&self) {
        self.last_activity_ms
            .store(now_ms().max(0) as u64, Ordering::Relaxed);
    }

    pub fn idle_seconds(&self) -> f64 {
        let last = self.last_activity_ms.load(Ordering::Relaxed);
        let now = now_ms().max(0) as u64;
        now.saturating_sub(last) as f64 / 1000.0
    }

    pub async fn current_state(&self) -> AssistantState {
        self.fsm.lock().await.state()
    }

    pub async fn voice_status(&self) -> VoiceStatus {
        let mut stt_engines = BTreeMap::new();
        stt_engines.insert("local".to_string(), false);
        stt_engines.insert("groq".to_string(), self.secrets.has_key("groq").await);
        VoiceStatus {
            tts_enabled: *self.tts_enabled.read().await,
            stt_mode: *self.stt_mode.read().await,
            ducking_enabled: *self.ducking_enabled.read().await,
            listening: self.current_state().await == AssistantState::Listening,
            speaking: self.current_state().await == AssistantState::Speaking,
            stt_engines,
            tts_available: false, // Phase 4 wires native Kokoro + Piper
        }
    }

    pub async fn provider_catalog_snapshot(&self) -> Vec<Value> {
        let keys = self
            .secrets
            .status_map(&["groq", "gemini", "openrouter", "nvidia", "cloudflare"])
            .await;

        vec![
            json!({
                "id": "groq",
                "label": "Groq",
                "has_key": keys.get("groq").copied().unwrap_or(false),
                "default_model": self.config.default_groq_model,
                "models": [
                    {"id": "openai/gpt-oss-120b", "supported_thinking_levels": []},
                    {"id": "openai/gpt-oss-20b", "supported_thinking_levels": []},
                    {"id": "qwen/qwen3-32b", "supported_thinking_levels": []},
                    {"id": "meta-llama/llama-4-scout-17b-16e-instruct", "supported_thinking_levels": []}
                ]
            }),
            json!({
                "id": "gemini",
                "label": "Google Gemini",
                "has_key": keys.get("gemini").copied().unwrap_or(false),
                "default_model": self.config.default_gemini_model,
                "models": [
                    {"id": "gemini-3.5-flash-lite", "supported_thinking_levels": ["minimal", "low", "medium", "high"]},
                    {"id": "gemini-3.8-flash", "supported_thinking_levels": ["low", "medium", "high"]},
                    {"id": "gemini-4-hydrogen", "supported_thinking_levels": ["low", "medium", "high"]}
                ]
            }),
            json!({
                "id": "openrouter",
                "label": "OpenRouter",
                "has_key": keys.get("openrouter").copied().unwrap_or(false),
                "default_model": self.config.default_openrouter_model,
                "models": [
                    {"id": self.config.default_openrouter_model, "supported_thinking_levels": []}
                ]
            }),
            json!({
                "id": "nvidia",
                "label": "NVIDIA NIM",
                "has_key": keys.get("nvidia").copied().unwrap_or(false),
                "default_model": self.config.default_nvidia_model,
                "models": [
                    {"id": self.config.default_nvidia_model, "supported_thinking_levels": []}
                ]
            }),
            json!({
                "id": "cloudflare",
                "label": "Cloudflare Workers AI",
                "has_key": keys.get("cloudflare").copied().unwrap_or(false) && self.config.cloudflare_account_id.is_some(),
                "default_model": self.config.default_cloudflare_model,
                "models": [
                    {"id": self.config.default_cloudflare_model, "supported_thinking_levels": []}
                ]
            }),
        ]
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

        let state = self.current_state().await;
        let active_provider = self.active_provider.read().await.clone();
        let active_model = self.active_model.read().await.clone();
        let routing_mode = *self.routing_mode.read().await;
        let fallback_enabled = *self.fallback_enabled.read().await;
        let context_transfer_policy = *self.context_transfer_policy.read().await;
        let thinking_level = *self.thinking_level.read().await;
        let providers = self.provider_catalog_snapshot().await;
        let voice = self.voice_status().await;

        Ok(json!({
            "type": "snapshot",
            "protocol_version": PROTOCOL_VERSION,
            "server_time_ms": now,
            "state": state.as_wire(),
            "session_id": session.id,
            "active_turn_id": Value::Null,
            "active_turn": Value::Null,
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
            "pending_confirmations": [],
            "usage_session": {
                "requests": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "by_provider": {
                    "groq": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
                    "gemini": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
                    "openrouter": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
                    "nvidia": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
                    "cloudflare": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0}
                }
            },
            "voice": voice,
        }))
    }

    async fn send_to_client(&self, client_id: &str, payload: &Value) {
        let Ok(bytes) = encode_ndjson(payload) else {
            return;
        };
        let frame = Arc::new(bytes);
        let dropped = {
            let clients = self.clients.read().await;
            if let Some(entry) = clients.get(client_id) {
                entry.tx.try_send(frame).is_err()
            } else {
                false
            }
        };
        if dropped {
            self.clients.write().await.remove(client_id);
        }
    }

    pub async fn broadcast(&self, payload: &Value) {
        self.touch_activity();
        let event_type = payload.get("type").and_then(Value::as_str);
        let Ok(bytes) = encode_ndjson(payload) else {
            return;
        };
        let frame = Arc::new(bytes);
        let mut to_drop = Vec::new();
        {
            let clients = self.clients.read().await;
            for (cid, entry) in clients.iter() {
                if let Some(subs) = &entry.subscriptions {
                    if let Some(et) = event_type {
                        if !subs.contains(et) {
                            continue;
                        }
                    }
                }
                if entry.tx.try_send(Arc::clone(&frame)).is_err() {
                    to_drop.push(cid.clone());
                }
            }
        }
        if !to_drop.is_empty() {
            let mut clients = self.clients.write().await;
            for cid in to_drop {
                clients.remove(&cid);
            }
        }
    }

    async fn dispatch(&self, client_id: &str, req: ClientRequest) {
        let req_id = req.req_id().map(ToString::to_string);
        let result: Result<(), ChampoError> = match req {
            ClientRequest::ClientHello {
                req_id,
                role,
                subscribe,
            } => {
                {
                    let mut clients = self.clients.write().await;
                    if let Some(entry) = clients.get_mut(client_id) {
                        entry.role = role.map(|r| r.as_str().to_string());
                        entry.subscriptions = subscribe.map(|list| list.into_iter().collect());
                    }
                }
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(json!({
                        "protocol_version": PROTOCOL_VERSION,
                        "role": role.map(|r| r.as_str()),
                    })),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::Ping { req_id } => {
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(json!({ "pong": true, "server_time_ms": now_ms() })),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::SnapshotGet { req_id } => {
                match self.build_snapshot(50).await {
                    Ok(snap) => {
                        self.send_to_client(client_id, &snap).await;
                        let resp = make_response(req_id.as_deref(), true, None, None, None);
                        self.send_to_client(client_id, &resp).await;
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::ChatReset { req_id } => {
                let session = self.store.reset_session(None).await;
                match session {
                    Ok(s) => {
                        let resp = make_response(
                            req_id.as_deref(),
                            true,
                            Some(json!({ "session_id": s.id })),
                            None,
                            None,
                        );
                        self.send_to_client(client_id, &resp).await;
                        if let Ok(snap) = self.build_snapshot(50).await {
                            self.broadcast(&snap).await;
                        }
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::ChatCancel { req_id, .. } => {
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(json!({ "cancelled": false })),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::ToolConfirm {
                req_id, confirm_id, ..
            } => {
                let resp = make_response(
                    req_id.as_deref(),
                    false,
                    None,
                    Some(&format!(
                        "Confirmation '{confirm_id}' not found or already resolved."
                    )),
                    Some(ErrorCode::NotFound),
                );
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::ProviderSet {
                req_id,
                provider,
                model,
                routing_mode,
                fallback_enabled,
                context_transfer_policy,
                thinking_level,
                ..
            } => {
                if let Some(p) = provider {
                    *self.active_provider.write().await = p;
                }
                if let Some(m) = model {
                    *self.active_model.write().await = m;
                }
                if let Some(rm) = routing_mode {
                    *self.routing_mode.write().await = rm;
                }
                if let Some(fb) = fallback_enabled {
                    *self.fallback_enabled.write().await = fb;
                }
                if let Some(ctp) = context_transfer_policy {
                    *self.context_transfer_policy.write().await = ctp;
                }
                if let Some(tl) = thinking_level {
                    *self.thinking_level.write().await = tl;
                }
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(json!({ "applied": true, "session_reset": false })),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;

                let providers = self.provider_catalog_snapshot().await;
                let update = json!({
                    "type": "provider.updated",
                    "active_provider": self.active_provider.read().await.clone(),
                    "active_model": self.active_model.read().await.clone(),
                    "routing_mode": self.routing_mode.read().await.as_str(),
                    "fallback_enabled": *self.fallback_enabled.read().await,
                    "context_transfer_policy": self.context_transfer_policy.read().await.as_str(),
                    "thinking_level": self.thinking_level.read().await.map(|t| t.as_str()),
                    "providers": providers,
                });
                self.broadcast(&update).await;
                Ok(())
            }
            ClientRequest::VoiceSet {
                req_id,
                tts_enabled,
                stt_mode,
                ducking_enabled,
            } => {
                if let Some(v) = tts_enabled {
                    *self.tts_enabled.write().await = v;
                }
                if let Some(v) = stt_mode {
                    *self.stt_mode.write().await = v;
                }
                if let Some(v) = ducking_enabled {
                    *self.ducking_enabled.write().await = v;
                }
                let status = self.voice_status().await;
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(serde_json::to_value(&status).unwrap_or(Value::Null)),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;
                self.broadcast(&make_voice_updated(&status)).await;
                Ok(())
            }
            ClientRequest::SessionList { req_id, limit } => {
                match self.store.list_sessions(limit).await {
                    Ok(sessions) => {
                        let resp = make_response(
                            req_id.as_deref(),
                            true,
                            Some(json!({ "sessions": sessions })),
                            None,
                            None,
                        );
                        self.send_to_client(client_id, &resp).await;
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::SessionLoad { req_id, session_id } => {
                match self.store.switch_session(&session_id).await {
                    Ok(session) => {
                        let resp = make_response(
                            req_id.as_deref(),
                            true,
                            Some(json!({ "session_id": session.id })),
                            None,
                            None,
                        );
                        self.send_to_client(client_id, &resp).await;
                        if let Ok(snap) = self.build_snapshot(50).await {
                            self.broadcast(&snap).await;
                        }
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::SessionDelete { req_id, session_id } => {
                match self.store.delete_session(&session_id).await {
                    Ok(true) => match self.store.get_or_create_active().await {
                        Ok(active) => {
                            let resp = make_response(
                                req_id.as_deref(),
                                true,
                                Some(json!({
                                    "deleted": true,
                                    "session_id": session_id,
                                    "active_session_id": active.id,
                                })),
                                None,
                                None,
                            );
                            self.send_to_client(client_id, &resp).await;
                            if let Ok(snap) = self.build_snapshot(50).await {
                                self.broadcast(&snap).await;
                            }
                            Ok(())
                        }
                        Err(err) => Err(err),
                    },
                    Ok(false) => Err(ChampoError::not_found(format!(
                        "Session not found: {session_id}"
                    ))),
                    Err(err) => Err(err),
                }
            }
            ClientRequest::SessionRename {
                req_id,
                session_id,
                title,
            } => match self.store.rename_session(&session_id, &title).await {
                Ok(true) => {
                    let clean: String = title.trim().chars().take(120).collect();
                    let resp = make_response(
                        req_id.as_deref(),
                        true,
                        Some(json!({ "session_id": session_id, "title": clean })),
                        None,
                        None,
                    );
                    self.send_to_client(client_id, &resp).await;
                    Ok(())
                }
                Ok(false) => Err(ChampoError::not_found(format!(
                    "Session not found: {session_id}"
                ))),
                Err(err) => Err(err),
            },
            ClientRequest::SessionPin {
                req_id,
                session_id,
                pinned,
            } => match self.store.pin_session(&session_id, pinned).await {
                Ok(true) => {
                    let resp = make_response(
                        req_id.as_deref(),
                        true,
                        Some(json!({ "session_id": session_id, "pinned": pinned })),
                        None,
                        None,
                    );
                    self.send_to_client(client_id, &resp).await;
                    Ok(())
                }
                Ok(false) => Err(ChampoError::not_found(format!(
                    "Session not found: {session_id}"
                ))),
                Err(err) => Err(err),
            },
            // Phase 2-4 operations (providers, tools, voice)
            ClientRequest::ChatSend { .. }
            | ClientRequest::VoicePttStart { .. }
            | ClientRequest::VoicePttStop { .. }
            | ClientRequest::VoiceWake { .. }
            | ClientRequest::VoiceSpeechEnd { .. }
            | ClientRequest::VoiceSpeechPartial { .. }
            | ClientRequest::TtsStop { .. }
            | ClientRequest::VoiceEnrollSample { .. }
            | ClientRequest::VoiceEnrollClear { .. }
            | ClientRequest::SfxPlay { .. } => Err(ChampoError::new(
                ErrorCode::Unknown,
                "Operation pending Phase 2-4 port.",
            )),
        };

        if let Err(err) = result {
            let resp = make_response(
                req_id.as_deref(),
                false,
                None,
                Some(&err.message),
                Some(err.code),
            );
            self.send_to_client(client_id, &resp).await;
        }
    }
}

/// Adopt systemd socket-activated FD 3 if `LISTEN_PID` and `LISTEN_FDS` match this process.
fn adopt_systemd_socket() -> Option<StdUnixListener> {
    let listen_pid = env::var("LISTEN_PID").ok()?;
    let listen_fds = env::var("LISTEN_FDS").ok()?;
    let pid: u32 = listen_pid.parse().ok()?;
    let fds: i32 = listen_fds.parse().ok()?;
    if pid != std::process::id() || fds < 1 {
        return None;
    }
    env::remove_var("LISTEN_PID");
    env::remove_var("LISTEN_FDS");
    env::remove_var("LISTEN_FDNAMES");
    // SAFETY: systemd guarantees FD 3 is an open listening Unix socket when LISTEN_PID == getpid() and LISTEN_FDS >= 1.
    let listener = unsafe { StdUnixListener::from_raw_fd(3) };
    let _ = listener.set_nonblocking(true);
    Some(listener)
}

/// Probe an existing socket path; unlink if stale, fail if another live daemon owns it.
fn cleanup_stale_socket(socket_path: &Path) -> Result<(), String> {
    if !socket_path.exists() && socket_path.symlink_metadata().is_err() {
        return Ok(());
    }
    match StdUnixStream::connect(socket_path) {
        Ok(_) => Err(format!(
            "Another CHAMPO daemon is already listening on {}",
            socket_path.display()
        )),
        Err(err)
            if matches!(
                err.kind(),
                ErrorKind::ConnectionRefused | ErrorKind::NotFound
            ) =>
        {
            let _ = fs::remove_file(socket_path);
            Ok(())
        }
        Err(err) if err.kind() == ErrorKind::WouldBlock => Err(format!(
            "Another CHAMPO daemon is already listening on {}",
            socket_path.display()
        )),
        Err(err) => Err(format!(
            "Failed to probe existing socket {}: {err}",
            socket_path.display()
        )),
    }
}

pub struct BoundSocket {
    pub listener: UnixListener,
    pub socket_path: PathBuf,
    pub socket_activated: bool,
}

impl BoundSocket {
    pub fn bind(socket_path: &Path) -> Result<Self, String> {
        if let Some(std_listener) = adopt_systemd_socket() {
            let listener = UnixListener::from_std(std_listener)
                .map_err(|e| format!("failed to adopt systemd socket: {e}"))?;
            return Ok(Self {
                listener,
                socket_path: socket_path.to_path_buf(),
                socket_activated: true,
            });
        }

        if let Some(parent) = socket_path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("failed to create socket dir {}: {e}", parent.display()))?;
        }
        cleanup_stale_socket(socket_path)?;
        let listener = UnixListener::bind(socket_path)
            .map_err(|e| format!("failed to bind socket {}: {e}", socket_path.display()))?;
        fs::set_permissions(socket_path, fs::Permissions::from_mode(0o600))
            .map_err(|e| format!("failed to chmod 0600 {}: {e}", socket_path.display()))?;

        Ok(Self {
            listener,
            socket_path: socket_path.to_path_buf(),
            socket_activated: false,
        })
    }
}

pub async fn serve_ipc(
    bound: BoundSocket,
    runtime: Arc<DaemonRuntime>,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    info!(
        socket = %bound.socket_path.display(),
        socket_activated = bound.socket_activated,
        "CHAMPO Rust daemon listening"
    );

    loop {
        tokio::select! {
            _ = shutdown.changed() => {
                if *shutdown.borrow() {
                    break;
                }
            }
            accepted = bound.listener.accept() => {
                match accepted {
                    Ok((stream, _addr)) => {
                        let rt = Arc::clone(&runtime);
                        tokio::spawn(handle_client(stream, rt));
                    }
                    Err(err) => {
                        warn!(error = %err, "Failed to accept IPC client");
                    }
                }
            }
        }
    }

    runtime.clients.write().await.clear();
    if !bound.socket_activated {
        let _ = fs::remove_file(&bound.socket_path);
    }
}

async fn handle_client(stream: UnixStream, runtime: Arc<DaemonRuntime>) {
    let client_id = format!("cli_{}", &Uuid::new_v4().simple().to_string()[..8]);
    let (read_half, mut write_half) = stream.into_split();
    let (tx, mut rx) = mpsc::channel::<Arc<Vec<u8>>>(CLIENT_QUEUE_CAPACITY);

    runtime.clients.write().await.insert(
        client_id.clone(),
        ClientEntry {
            tx,
            role: None,
            subscriptions: None,
        },
    );
    runtime.touch_activity();

    let writer_cid = client_id.clone();
    let writer_rt = Arc::clone(&runtime);
    let writer_task = tokio::spawn(async move {
        while let Some(frame) = rx.recv().await {
            if write_half.write_all(&frame).await.is_err() {
                break;
            }
        }
        writer_rt.clients.write().await.remove(&writer_cid);
    });

    // Connection handshake: immediately push authoritative snapshot.
    match runtime.build_snapshot(50).await {
        Ok(snap) => runtime.send_to_client(&client_id, &snap).await,
        Err(err) => warn!(client_id, error = %err, "Failed to build initial snapshot"),
    }

    let mut reader = BufReader::new(read_half);
    let mut raw_buf: Vec<u8> = Vec::with_capacity(4096);

    loop {
        raw_buf.clear();
        let n = match read_line_bounded(&mut reader, &mut raw_buf, MAX_NDJSON_LINE_BYTES).await {
            Ok(Some(n)) => n,
            Ok(None) => {
                let resp = make_response(
                    None,
                    false,
                    None,
                    Some("Request line exceeds maximum length (1 MiB)."),
                    Some(ErrorCode::InvalidRequest),
                );
                runtime.send_to_client(&client_id, &resp).await;
                continue;
            }
            Err(err) => {
                debug!(client_id, error = %err, "Client read loop ended");
                break;
            }
        };
        if n == 0 {
            break;
        }
        runtime.touch_activity();

        let Ok(line_str) = std::str::from_utf8(&raw_buf) else {
            let resp = make_response(
                None,
                false,
                None,
                Some("Request must be valid UTF-8."),
                Some(ErrorCode::InvalidRequest),
            );
            runtime.send_to_client(&client_id, &resp).await;
            continue;
        };
        let trimmed = line_str.trim();
        if trimmed.is_empty() {
            continue;
        }

        match parse_client_request(trimmed) {
            Ok(req) => runtime.dispatch(&client_id, req).await,
            Err(err) => {
                let resp = make_response(
                    err.req_id.as_deref(),
                    false,
                    None,
                    Some(&err.message),
                    Some(err.code),
                );
                runtime.send_to_client(&client_id, &resp).await;
            }
        }
    }

    runtime.clients.write().await.remove(&client_id);
    writer_task.abort();
}

/// Read up to `max_bytes` until `\n`. Returns `Ok(None)` if line exceeds `max_bytes`
/// (and discards the remainder of the oversized line cleanly).
async fn read_line_bounded<R: AsyncBufReadExt + Unpin>(
    reader: &mut R,
    out: &mut Vec<u8>,
    max_bytes: usize,
) -> std::io::Result<Option<usize>> {
    let mut exceeded = false;
    loop {
        let available = reader.fill_buf().await?;
        if available.is_empty() {
            return if exceeded { Ok(None) } else { Ok(Some(out.len())) };
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if !exceeded && out.len() + take <= max_bytes {
                out.extend_from_slice(&available[..take]);
                reader.consume(take);
                return Ok(Some(out.len()));
            } else {
                reader.consume(take);
                return Ok(None);
            }
        } else {
            let len = available.len();
            if !exceeded && out.len() + len <= max_bytes {
                out.extend_from_slice(available);
            } else {
                exceeded = true;
            }
            reader.consume(len);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;
    use tokio::io::AsyncWriteExt;

    #[tokio::test]
    async fn socket_handshake_ping_and_sessions_end_to_end() {
        let dir = tempdir().unwrap();
        let sock_path = dir.path().join("champo.sock");
        let db_path = dir.path().join("champo.db");

        let mut cfg = ChampoConfig::default();
        cfg.socket_path = sock_path.clone();
        cfg.db_path = db_path.clone();

        let store = SqliteMemoryStore::open(&db_path).unwrap();
        let runtime = DaemonRuntime::new(cfg, store, SecretStore::env_only());
        let bound = BoundSocket::bind(&sock_path).unwrap();
        let (tx_stop, rx_stop) = tokio::sync::watch::channel(false);

        let srv = tokio::spawn(serve_ipc(bound, Arc::clone(&runtime), rx_stop));

        let stream = UnixStream::connect(&sock_path).await.unwrap();
        let (r, mut w) = stream.into_split();
        let mut reader = BufReader::new(r);
        let mut line = String::new();

        // 1. Handshake snapshot
        reader.read_line(&mut line).await.unwrap();
        let snap: Value = serde_json::from_str(line.trim()).unwrap();
        assert_eq!(snap["type"], "snapshot");
        assert_eq!(snap["state"], "IDLE");
        assert_eq!(snap["protocol_version"], 1);

        // 2. Ping
        w.write_all(b"{\"op\":\"ping\",\"req_id\":\"t-1\"}\n")
            .await
            .unwrap();
        line.clear();
        reader.read_line(&mut line).await.unwrap();
        let pong: Value = serde_json::from_str(line.trim()).unwrap();
        assert_eq!(pong["type"], "response");
        assert_eq!(pong["req_id"], "t-1");
        assert_eq!(pong["ok"], true);
        assert_eq!(pong["data"]["pong"], true);

        // 3. Session list
        w.write_all(b"{\"op\":\"session.list\",\"req_id\":\"t-2\"}\n")
            .await
            .unwrap();
        line.clear();
        reader.read_line(&mut line).await.unwrap();
        let sl: Value = serde_json::from_str(line.trim()).unwrap();
        assert_eq!(sl["ok"], true);
        assert_eq!(sl["data"]["sessions"].as_array().unwrap().len(), 1);

        let _ = tx_stop.send(true);
        srv.await.unwrap();
    }
}
