use crate::orchestrator::{EventBroadcaster, Orchestrator};
use async_trait::async_trait;
use champo_proto::protocol::{
    encode_ndjson, make_response, parse_client_request, ClientRequest, MAX_NDJSON_LINE_BYTES,
    PROTOCOL_VERSION,
};
use champo_proto::{now_ms, ChampoError, ErrorCode};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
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
use tokio::sync::{mpsc, RwLock};
use tracing::{debug, info, warn};
use uuid::Uuid;

const CLIENT_QUEUE_CAPACITY: usize = 256;

struct ClientEntry {
    tx: mpsc::Sender<Arc<Vec<u8>>>,
    close_tx: tokio::sync::watch::Sender<bool>,
    role: Option<String>,
    subscriptions: Option<HashSet<String>>,
}

/// Multi-client NDJSON v1 Unix socket hub wrapping an `Orchestrator`.
pub struct IpcHub {
    pub orchestrator: Arc<Orchestrator>,
    clients: RwLock<HashMap<String, ClientEntry>>,
    started_at: std::time::Instant,
    last_activity_ms: AtomicU64,
}

impl IpcHub {
    pub async fn new(orchestrator: Arc<Orchestrator>) -> Arc<Self> {
        let hub = Arc::new(Self {
            orchestrator: Arc::clone(&orchestrator),
            clients: RwLock::new(HashMap::new()),
            started_at: std::time::Instant::now(),
            last_activity_ms: AtomicU64::new(0),
        });
        orchestrator
            .set_broadcaster(Arc::clone(&hub) as Arc<dyn EventBroadcaster>)
            .await;
        hub
    }

    pub fn touch_activity(&self) {
        let elapsed = self.started_at.elapsed().as_millis().min(u64::MAX as u128) as u64;
        self.last_activity_ms.store(elapsed, Ordering::Relaxed);
    }

    pub fn idle_seconds(&self) -> f64 {
        let last = self.last_activity_ms.load(Ordering::Relaxed);
        let now = self.started_at.elapsed().as_millis().min(u64::MAX as u128) as u64;
        now.saturating_sub(last) as f64 / 1000.0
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
            if let Some(entry) = self.clients.write().await.remove(client_id) {
                let _ = entry.close_tx.send(true);
            }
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
                if let Some(entry) = clients.remove(&cid) {
                    let _ = entry.close_tx.send(true);
                }
            }
        }
    }

    async fn dispatch(self: &Arc<Self>, client_id: &str, req: ClientRequest) {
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
                match self.orchestrator.build_snapshot(50).await {
                    Ok(snap) => {
                        self.send_to_client(client_id, &snap).await;
                        let resp = make_response(req_id.as_deref(), true, None, None, None);
                        self.send_to_client(client_id, &resp).await;
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::ChatSend {
                req_id,
                text,
                session_id,
                provider,
                model,
                speak_reply,
                attachments,
                working_dir,
            } => {
                let att_values: Vec<Value> = attachments
                    .into_iter()
                    .filter_map(|a| serde_json::to_value(a).ok())
                    .collect();
                match self
                    .orchestrator
                    .start_turn(
                        text,
                        session_id,
                        provider,
                        model,
                        speak_reply,
                        att_values,
                        working_dir,
                    )
                    .await
                {
                    Ok((turn_id, sid)) => {
                        let resp = make_response(
                            req_id.as_deref(),
                            true,
                            Some(json!({ "turn_id": turn_id, "session_id": sid })),
                            None,
                            None,
                        );
                        self.send_to_client(client_id, &resp).await;
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::ChatCancel { req_id, turn_id } => {
                let cancelled = self.orchestrator.cancel_turn(turn_id.as_deref()).await;
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(json!({ "cancelled": cancelled })),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::ChatReset { req_id } => match self.orchestrator.reset_session().await {
                Ok(s) => {
                    let resp = make_response(
                        req_id.as_deref(),
                        true,
                        Some(json!({ "session_id": s.id })),
                        None,
                        None,
                    );
                    self.send_to_client(client_id, &resp).await;
                    if let Ok(snap) = self.orchestrator.build_snapshot(50).await {
                        self.broadcast(&snap).await;
                    }
                    Ok(())
                }
                Err(err) => Err(err),
            },
            ClientRequest::ProviderSet {
                req_id,
                provider,
                model,
                routing_mode,
                fallback_enabled,
                context_transfer_policy,
                thinking_level,
                transfer_decision,
            } => {
                match self
                    .orchestrator
                    .set_provider(
                        provider,
                        model,
                        routing_mode,
                        fallback_enabled,
                        context_transfer_policy,
                        thinking_level,
                        transfer_decision,
                    )
                    .await
                {
                    Ok(outcome) => {
                        if let Some(pending) = outcome.pending_transfer {
                            let req_ev = json!({
                                "type": "context.transfer_required",
                                "req_id": req_id,
                                "session_id": pending.session_id,
                                "from_provider": pending.from_provider,
                                "to_provider": pending.to_provider,
                                "to_model": pending.to_model,
                                "message_count": pending.message_count,
                            });
                            self.send_to_client(client_id, &req_ev).await;
                            let resp = make_response(
                                req_id.as_deref(),
                                true,
                                Some(json!({ "pending_transfer": true })),
                                None,
                                None,
                            );
                            self.send_to_client(client_id, &resp).await;
                            return;
                        }

                        let resp = make_response(
                            req_id.as_deref(),
                            true,
                            Some(json!({
                                "applied": true,
                                "session_reset": outcome.session_reset
                            })),
                            None,
                            None,
                        );
                        self.send_to_client(client_id, &resp).await;
                        if outcome.session_reset {
                            if let Ok(snap) = self.orchestrator.build_snapshot(50).await {
                                self.broadcast(&snap).await;
                            }
                        } else if let Some(ev) = outcome.provider_updated_event {
                            self.broadcast(&ev).await;
                        }
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::ToolConfirm {
                req_id,
                confirm_id,
                approved,
            } => {
                let resolved = self
                    .orchestrator
                    .resolve_confirmation(&confirm_id, approved);
                if !resolved {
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
                    return;
                }
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(json!({ "confirm_id": confirm_id, "approved": approved })),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::VoiceSet {
                req_id,
                tts_enabled,
                stt_mode,
                ducking_enabled,
            } => {
                let status = self
                    .orchestrator
                    .set_voice(tts_enabled, stt_mode, ducking_enabled)
                    .await;
                let resp = make_response(
                    req_id.as_deref(),
                    true,
                    Some(serde_json::to_value(&status).unwrap_or(Value::Null)),
                    None,
                    None,
                );
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::SessionList { req_id, limit } => {
                match self.orchestrator.list_sessions(limit).await {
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
                match self.orchestrator.load_session(&session_id).await {
                    Ok(session) => {
                        let resp = make_response(
                            req_id.as_deref(),
                            true,
                            Some(json!({ "session_id": session.id })),
                            None,
                            None,
                        );
                        self.send_to_client(client_id, &resp).await;
                        if let Ok(snap) = self.orchestrator.build_snapshot(50).await {
                            self.broadcast(&snap).await;
                        }
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::SessionDelete { req_id, session_id } => {
                match self.orchestrator.delete_session(&session_id).await {
                    Ok(true) => match self.orchestrator.store.get_or_create_active().await {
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
                            if let Ok(snap) = self.orchestrator.build_snapshot(50).await {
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
            } => match self.orchestrator.rename_session(&session_id, &title).await {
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
            } => match self.orchestrator.pin_session(&session_id, pinned).await {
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
            ClientRequest::VoicePttStart { req_id, auto_send } => {
                match self.orchestrator.start_ptt_with_options(auto_send).await {
                    Ok(data) => {
                        let resp = make_response(req_id.as_deref(), true, Some(data), None, None);
                        self.send_to_client(client_id, &resp).await;
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::VoicePttStop { req_id } => {
                let hub = Arc::clone(self);
                let cid = client_id.to_string();
                tokio::spawn(async move {
                    match hub.orchestrator.stop_ptt().await {
                        Ok(data) => {
                            let resp =
                                make_response(req_id.as_deref(), true, Some(data), None, None);
                            hub.send_to_client(&cid, &resp).await;
                        }
                        Err(err) => {
                            let resp = make_response(
                                req_id.as_deref(),
                                false,
                                None,
                                Some(&err.message),
                                Some(err.code),
                            );
                            hub.send_to_client(&cid, &resp).await;
                        }
                    }
                });
                Ok(())
            }
            ClientRequest::VoiceWake {
                req_id,
                wake_word,
                confidence,
            } => match self
                .orchestrator
                .handle_voice_wake(wake_word, confidence)
                .await
            {
                Ok(data) => {
                    let resp = make_response(req_id.as_deref(), true, Some(data), None, None);
                    self.send_to_client(client_id, &resp).await;
                    Ok(())
                }
                Err(err) => Err(err),
            },
            ClientRequest::VoiceSpeechEnd {
                req_id,
                audio_wav_b64,
                duration_ms,
            } => {
                let hub = Arc::clone(self);
                let cid = client_id.to_string();
                tokio::spawn(async move {
                    match hub
                        .orchestrator
                        .handle_voice_speech_end(audio_wav_b64, duration_ms)
                        .await
                    {
                        Ok(data) => {
                            let resp =
                                make_response(req_id.as_deref(), true, Some(data), None, None);
                            hub.send_to_client(&cid, &resp).await;
                        }
                        Err(err) => {
                            let resp = make_response(
                                req_id.as_deref(),
                                false,
                                None,
                                Some(&err.message),
                                Some(err.code),
                            );
                            hub.send_to_client(&cid, &resp).await;
                        }
                    }
                });
                Ok(())
            }
            ClientRequest::VoiceSpeechPartial {
                req_id,
                audio_wav_b64,
            } => {
                let hub = Arc::clone(self);
                let cid = client_id.to_string();
                tokio::spawn(async move {
                    match hub
                        .orchestrator
                        .handle_voice_speech_partial(audio_wav_b64)
                        .await
                    {
                        Ok(data) => {
                            let resp =
                                make_response(req_id.as_deref(), true, Some(data), None, None);
                            hub.send_to_client(&cid, &resp).await;
                        }
                        Err(err) => {
                            let resp = make_response(
                                req_id.as_deref(),
                                false,
                                None,
                                Some(&err.message),
                                Some(err.code),
                            );
                            hub.send_to_client(&cid, &resp).await;
                        }
                    }
                });
                Ok(())
            }
            ClientRequest::TtsStop { req_id } => {
                let data = self.orchestrator.stop_tts().await;
                let resp = make_response(req_id.as_deref(), true, Some(data), None, None);
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
            ClientRequest::VoiceEnrollSample {
                req_id,
                sample_index,
            } => match self.orchestrator.enroll_wake_sample(sample_index).await {
                Ok(data) => {
                    let resp = make_response(req_id.as_deref(), true, Some(data), None, None);
                    self.send_to_client(client_id, &resp).await;
                    Ok(())
                }
                Err(err) => Err(err),
            },
            ClientRequest::VoiceEnrollClear { req_id } => {
                match self.orchestrator.clear_wake_enrollment().await {
                    Ok(data) => {
                        let resp = make_response(req_id.as_deref(), true, Some(data), None, None);
                        self.send_to_client(client_id, &resp).await;
                        Ok(())
                    }
                    Err(err) => Err(err),
                }
            }
            ClientRequest::SfxPlay { req_id, name } => {
                let data = self.orchestrator.play_sfx(name);
                let resp = make_response(req_id.as_deref(), true, Some(data), None, None);
                self.send_to_client(client_id, &resp).await;
                Ok(())
            }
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

#[async_trait]
impl EventBroadcaster for IpcHub {
    async fn broadcast(&self, payload: &Value) {
        IpcHub::broadcast(self, payload).await;
    }
}

/// Adopt systemd socket-activated FD 3 if `LISTEN_PID` and `LISTEN_FDS` match this process.
pub fn adopt_systemd_socket() -> Option<StdUnixListener> {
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
        Self::bind_with_adopted(socket_path, adopt_systemd_socket())
    }

    pub fn bind_with_adopted(
        socket_path: &Path,
        adopted: Option<StdUnixListener>,
    ) -> Result<Self, String> {
        if let Some(std_listener) = adopted {
            let listener = UnixListener::from_std(std_listener)
                .map_err(|e| format!("failed to adopt systemd socket: {e}"))?;
            return Ok(Self {
                listener,
                socket_path: socket_path.to_path_buf(),
                socket_activated: true,
            });
        }

        if let Some(parent) = socket_path.parent() {
            let existed = parent.exists();
            fs::create_dir_all(parent)
                .map_err(|e| format!("failed to create socket dir {}: {e}", parent.display()))?;
            if !existed {
                let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
            }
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
    hub: Arc<IpcHub>,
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
                        let hub_clone = Arc::clone(&hub);
                        tokio::spawn(handle_client(stream, hub_clone));
                    }
                    Err(err) => {
                        warn!(error = %err, "Failed to accept IPC client");
                    }
                }
            }
        }
    }

    let _ = hub.orchestrator.cancel_turn(None).await;
    hub.clients.write().await.clear();
    if !bound.socket_activated {
        let _ = fs::remove_file(&bound.socket_path);
    }
}

async fn handle_client(stream: UnixStream, hub: Arc<IpcHub>) {
    let client_id = format!("cli_{}", &Uuid::new_v4().simple().to_string()[..8]);
    let (read_half, mut write_half) = stream.into_split();
    let (tx, mut rx) = mpsc::channel::<Arc<Vec<u8>>>(CLIENT_QUEUE_CAPACITY);
    let (close_tx, mut close_rx) = tokio::sync::watch::channel(false);

    hub.clients.write().await.insert(
        client_id.clone(),
        ClientEntry {
            tx,
            close_tx,
            role: None,
            subscriptions: None,
        },
    );
    hub.touch_activity();

    let writer_cid = client_id.clone();
    let writer_hub = Arc::clone(&hub);
    let writer_task = tokio::spawn(async move {
        while let Some(frame) = rx.recv().await {
            if write_half.write_all(&frame).await.is_err() {
                break;
            }
        }
        if let Some(entry) = writer_hub.clients.write().await.remove(&writer_cid) {
            let _ = entry.close_tx.send(true);
        }
    });

    match hub.orchestrator.build_snapshot(50).await {
        Ok(snap) => hub.send_to_client(&client_id, &snap).await,
        Err(err) => warn!(client_id, error = %err, "Failed to build initial snapshot"),
    }

    let mut reader = BufReader::new(read_half);
    let mut raw_buf: Vec<u8> = Vec::with_capacity(4096);

    loop {
        if raw_buf.capacity() > 64 * 1024 {
            raw_buf.clear();
            raw_buf.shrink_to(4096);
        } else {
            raw_buf.clear();
        }
        let read_res = tokio::select! {
            _ = close_rx.changed() => {
                if *close_rx.borrow() {
                    debug!(client_id, "Closing slow/dropped IPC client");
                    break;
                }
                continue;
            }
            res = read_line_bounded(&mut reader, &mut raw_buf, MAX_NDJSON_LINE_BYTES) => res,
        };
        let n = match read_res {
            Ok(Some(n)) => n,
            Ok(None) => {
                let resp = make_response(
                    None,
                    false,
                    None,
                    Some("Request line exceeds maximum length (1 MiB)."),
                    Some(ErrorCode::InvalidRequest),
                );
                hub.send_to_client(&client_id, &resp).await;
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
        hub.touch_activity();

        let Ok(line_str) = std::str::from_utf8(&raw_buf) else {
            let resp = make_response(
                None,
                false,
                None,
                Some("Request must be valid UTF-8."),
                Some(ErrorCode::InvalidRequest),
            );
            hub.send_to_client(&client_id, &resp).await;
            continue;
        };
        let trimmed = line_str.trim();
        if trimmed.is_empty() {
            continue;
        }

        match parse_client_request(trimmed) {
            Ok(req) => hub.dispatch(&client_id, req).await,
            Err(err) => {
                let resp = make_response(
                    err.req_id.as_deref(),
                    false,
                    None,
                    Some(&err.message),
                    Some(err.code),
                );
                hub.send_to_client(&client_id, &resp).await;
            }
        }
    }

    hub.clients.write().await.remove(&client_id);
    writer_task.abort();
}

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
    use crate::config::ChampoConfig;
    use crate::providers::manager::ProviderManager;
    use crate::providers::{
        AiProvider, FinishReason, GenerationOptions, ModelSpec, ProviderCapabilities, StreamEvent,
        ToolDefinition,
    };
    use crate::secrets::SecretStore;
    use crate::storage::SqliteMemoryStore;
    use champo_proto::{ContextTransferPolicy, Message, RoutingMode, Usage};
    use serde_json::Map;
    use tempfile::tempdir;

    struct FakeProvider {
        id: &'static str,
        model: &'static str,
        chunks: Vec<&'static str>,
    }

    #[async_trait]
    impl AiProvider for FakeProvider {
        fn provider_id(&self) -> &'static str {
            self.id
        }
        fn label(&self) -> &'static str {
            self.id
        }
        fn default_model(&self) -> &str {
            self.model
        }
        fn capabilities(&self) -> ProviderCapabilities {
            ProviderCapabilities {
                streaming: true,
                tool_calling: true,
                vision: true,
                max_context_tokens: 128_000,
            }
        }
        fn model_specs(&self) -> Vec<ModelSpec> {
            vec![ModelSpec::simple(self.model)]
        }
        async fn stream_turn(
            &self,
            _messages: &[Message],
            _system_prompt: &str,
            _model: &str,
            _tools: &[ToolDefinition],
            _options: Option<&GenerationOptions>,
            tx: mpsc::Sender<StreamEvent>,
        ) -> Result<(), ChampoError> {
            for c in &self.chunks {
                let _ = tx.send(StreamEvent::TextDelta((*c).to_string())).await;
            }
            let _ = tx
                .send(StreamEvent::TurnComplete {
                    finish_reason: FinishReason::Stop,
                    usage: Usage {
                        prompt_tokens: 10,
                        completion_tokens: 5,
                    },
                    provider_metadata: Map::new(),
                })
                .await;
            Ok(())
        }
    }

    #[tokio::test]
    async fn end_to_end_chat_send_streams_chunks_and_commits_to_sqlite() {
        let dir = tempdir().unwrap();
        let sock_path = dir.path().join("champo.sock");
        let db_path = dir.path().join("champo.db");

        let cfg = ChampoConfig {
            socket_path: sock_path.clone(),
            db_path: db_path.clone(),
            ..Default::default()
        };

        let store = SqliteMemoryStore::open(&db_path).unwrap();
        let fake_groq: Arc<dyn AiProvider> = Arc::new(FakeProvider {
            id: "groq",
            model: "openai/gpt-oss-120b",
            chunks: vec!["Good morning, ", "sir."],
        });
        let fake_gemini: Arc<dyn AiProvider> = Arc::new(FakeProvider {
            id: "gemini",
            model: "gemini-3.5-flash-lite",
            chunks: vec!["Gemini reply"],
        });
        let pm = Arc::new(ProviderManager::new(
            vec![fake_groq, fake_gemini],
            "groq".into(),
            "openai/gpt-oss-120b".into(),
            RoutingMode::Manual,
            true,
            ContextTransferPolicy::Ask,
            None,
        ));
        let tool_registry = Arc::new(crate::tools::registry::ToolRegistry::new());
        crate::tools::builtin::register_builtin_tools(&tool_registry);
        let orch = Orchestrator::new(
            cfg,
            store.clone(),
            SecretStore::env_only(),
            pm,
            tool_registry,
            None,
            crate::voice::sfx::SoundEffectsPlayer::new(false),
        );
        let hub = IpcHub::new(orch).await;
        let bound = BoundSocket::bind(&sock_path).unwrap();
        let (tx_stop, rx_stop) = tokio::sync::watch::channel(false);
        let srv = tokio::spawn(serve_ipc(bound, Arc::clone(&hub), rx_stop));

        let stream = UnixStream::connect(&sock_path).await.unwrap();
        let (r, mut w) = stream.into_split();
        let mut reader = BufReader::new(r);
        let mut line = String::new();

        // 1. Handshake snapshot
        reader.read_line(&mut line).await.unwrap();
        let snap: Value = serde_json::from_str(line.trim()).unwrap();
        assert_eq!(snap["type"], "snapshot");

        // 2. chat.send
        w.write_all(b"{\"op\":\"chat.send\",\"req_id\":\"c-1\",\"text\":\"Hello\"}\n")
            .await
            .unwrap();

        let mut chunks = String::new();
        let mut saw_done = false;
        let mut saw_idle = false;
        for _ in 0..20 {
            line.clear();
            reader.read_line(&mut line).await.unwrap();
            let msg: Value = serde_json::from_str(line.trim()).unwrap();
            match msg["type"].as_str().unwrap_or("") {
                "chat.chunk" => chunks.push_str(msg["delta"].as_str().unwrap_or("")),
                "chat.done" => {
                    assert_eq!(msg["cancelled"], false);
                    assert_eq!(msg["message"]["content"], "Good morning, sir.");
                    assert_eq!(msg["usage"]["prompt_tokens"], 10);
                    saw_done = true;
                }
                "state.changed" if saw_done && msg["state"] == "IDLE" => {
                    saw_idle = true;
                    break;
                }
                _ => {}
            }
        }
        assert_eq!(chunks, "Good morning, sir.");
        assert!(saw_done && saw_idle);

        // 3. provider.set under Ask policy should emit context.transfer_required
        w.write_all(b"{\"op\":\"provider.set\",\"req_id\":\"p-1\",\"provider\":\"gemini\"}\n")
            .await
            .unwrap();
        line.clear();
        reader.read_line(&mut line).await.unwrap();
        let tr: Value = serde_json::from_str(line.trim()).unwrap();
        assert_eq!(tr["type"], "context.transfer_required");
        assert_eq!(tr["from_provider"], "groq");
        assert_eq!(tr["to_provider"], "gemini");

        let _ = tx_stop.send(true);
        srv.await.unwrap();
    }

    type CapturedTurnLog =
        Arc<tokio::sync::Mutex<Vec<(String, Option<crate::providers::ReasoningEffort>)>>>;

    struct CapturingProvider {
        id: &'static str,
        model: &'static str,
        reply: &'static str,
        captured: CapturedTurnLog,
    }

    #[async_trait]
    impl AiProvider for CapturingProvider {
        fn provider_id(&self) -> &'static str {
            self.id
        }
        fn label(&self) -> &'static str {
            self.id
        }
        fn default_model(&self) -> &str {
            self.model
        }
        fn capabilities(&self) -> ProviderCapabilities {
            ProviderCapabilities {
                streaming: true,
                tool_calling: true,
                vision: true,
                max_context_tokens: 128_000,
            }
        }
        fn model_specs(&self) -> Vec<ModelSpec> {
            vec![ModelSpec::simple(self.model)]
        }
        async fn stream_turn(
            &self,
            _messages: &[Message],
            system_prompt: &str,
            _model: &str,
            _tools: &[ToolDefinition],
            options: Option<&GenerationOptions>,
            tx: mpsc::Sender<StreamEvent>,
        ) -> Result<(), ChampoError> {
            self.captured.lock().await.push((
                system_prompt.to_string(),
                options.and_then(|o| o.reasoning_effort),
            ));
            let _ = tx
                .send(StreamEvent::TextDelta(self.reply.to_string()))
                .await;
            let _ = tx
                .send(StreamEvent::TurnComplete {
                    finish_reason: FinishReason::Stop,
                    usage: Usage {
                        prompt_tokens: 12,
                        completion_tokens: 4,
                    },
                    provider_metadata: Map::new(),
                })
                .await;
            Ok(())
        }
    }

    #[tokio::test]
    async fn end_to_end_turn_shaping_routes_injects_directives_and_sets_reasoning_effort() {
        use crate::providers::ReasoningEffort;

        let dir = tempdir().unwrap();
        let sock_path = dir.path().join("champo_shaping.sock");
        let db_path = dir.path().join("champo_shaping.db");

        let cfg = ChampoConfig {
            socket_path: sock_path.clone(),
            db_path: db_path.clone(),
            routing_mode: RoutingMode::Auto,
            ..Default::default()
        };

        let store = SqliteMemoryStore::open(&db_path).unwrap();
        let groq_log = Arc::new(tokio::sync::Mutex::new(Vec::new()));
        let gemini_log = Arc::new(tokio::sync::Mutex::new(Vec::new()));

        let cap_groq: Arc<dyn AiProvider> = Arc::new(CapturingProvider {
            id: "groq",
            model: "openai/gpt-oss-120b",
            reply: "No, `is` checks identity.",
            captured: Arc::clone(&groq_log),
        });
        let cap_gemini: Arc<dyn AiProvider> = Arc::new(CapturingProvider {
            id: "gemini",
            model: "gemini-3.5-flash-lite",
            reply: "Yes, assign `d[k] = v`.",
            captured: Arc::clone(&gemini_log),
        });
        let pm = Arc::new(ProviderManager::new(
            vec![cap_groq, cap_gemini],
            "groq".into(),
            "openai/gpt-oss-120b".into(),
            RoutingMode::Auto,
            true,
            ContextTransferPolicy::CarryOver,
            None,
        ));
        let tool_registry = Arc::new(crate::tools::registry::ToolRegistry::new());
        crate::tools::builtin::register_builtin_tools(&tool_registry);
        let orch = Orchestrator::new(
            cfg,
            store.clone(),
            SecretStore::env_only(),
            pm,
            tool_registry,
            None,
            crate::voice::sfx::SoundEffectsPlayer::new(false),
        );
        let hub = IpcHub::new(Arc::clone(&orch)).await;
        let bound = BoundSocket::bind(&sock_path).unwrap();
        let (tx_stop, rx_stop) = tokio::sync::watch::channel(false);
        let srv = tokio::spawn(serve_ipc(bound, Arc::clone(&hub), rx_stop));

        let stream = UnixStream::connect(&sock_path).await.unwrap();
        let (r, mut w) = stream.into_split();
        let mut reader = BufReader::new(r);
        let mut line = String::new();
        // Skip handshake snapshot
        reader.read_line(&mut line).await.unwrap();

        async fn send_and_wait_idle(
            w: &mut tokio::net::unix::OwnedWriteHalf,
            reader: &mut BufReader<tokio::net::unix::OwnedReadHalf>,
            req_json: &str,
        ) {
            w.write_all(format!("{req_json}\n").as_bytes())
                .await
                .unwrap();
            let mut line = String::new();
            let mut saw_done = false;
            for _ in 0..30 {
                line.clear();
                reader.read_line(&mut line).await.unwrap();
                let msg: Value = serde_json::from_str(line.trim()).unwrap();
                match msg["type"].as_str().unwrap_or("") {
                    "chat.done" => saw_done = true,
                    "state.changed" if saw_done && msg["state"] == "IDLE" => return,
                    _ => {}
                }
            }
            panic!("timed out waiting for turn completion: {req_json}");
        }

        // Turn 1: Quick coding Yes/No -> routes to gemini-3.5-flash-lite with Yes/No directive & Low effort
        send_and_wait_idle(
            &mut w,
            &mut reader,
            r#"{"op":"chat.send","req_id":"t-1","text":"can you edit values in a dict"}"#,
        )
        .await;
        {
            let gl = gemini_log.lock().await;
            assert_eq!(gl.len(), 1, "turn 1 should route to gemini");
            assert!(gl[0].0.contains("Turn type: Yes/No question"));
            assert_eq!(gl[0].1, Some(ReasoningEffort::Low));
            assert_eq!(groq_log.lock().await.len(), 0);
        }

        // Turn 2: Deep coding follow-up -> escalates UP from sticky gemini to groq 120b with Medium effort
        send_and_wait_idle(
            &mut w,
            &mut reader,
            r#"{"op":"chat.send","req_id":"t-2","text":"rate this python code in detail"}"#,
        )
        .await;
        {
            let gql = groq_log.lock().await;
            assert_eq!(gql.len(), 1, "turn 2 should escalate up to groq 120b");
            assert!(gql[0].0.contains("Turn type: Detailed / analytical request"));
            assert_eq!(gql[0].1, Some(ReasoningEffort::Medium));
        }

        // Turn 3: Quick yes/no follow-up on sticky 120b -> stays on groq 120b with Yes/No directive & Low effort
        send_and_wait_idle(
            &mut w,
            &mut reader,
            r#"{"op":"chat.send","req_id":"t-3","text":"does the word is mean the == operator?"}"#,
        )
        .await;
        {
            let gql = groq_log.lock().await;
            assert_eq!(gql.len(), 2, "turn 3 should stay sticky on groq 120b");
            assert!(gql[1].0.contains("Turn type: Yes/No question"));
            assert_eq!(gql[1].1, Some(ReasoningEffort::Low));
        }

        // Turn 4: Voice/TTS turn -> injects spoken overlay and forces Low effort even for 'in detail'
        send_and_wait_idle(
            &mut w,
            &mut reader,
            r#"{"op":"chat.send","req_id":"t-4","text":"explain python dicts in detail","speak_reply":true}"#,
        )
        .await;
        {
            let gql = groq_log.lock().await;
            assert_eq!(gql.len(), 3);
            assert!(gql[2].0.contains("Voice/TTS turn"));
            assert!(gql[2].0.contains("zero Markdown tables"));
            assert_eq!(gql[2].1, Some(ReasoningEffort::Low));
        }

        let _ = tx_stop.send(true);
        srv.await.unwrap();
    }
}
