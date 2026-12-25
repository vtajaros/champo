use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
pub use champo_proto::AssistantState;
use serde::Serialize;
use serde_json::Value;
use std::io::{BufRead, BufReader, ErrorKind, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

/// Resolves the CHAMPO Unix domain socket path according to `SOCKET_CONTRACT.md`.
pub fn resolve_socket_path(cli_override: Option<&str>) -> PathBuf {
    champo_proto::default_socket_path(cli_override)
}

/// Computes the next exponential reconnect backoff clamped to `[1s, 10s]`.
pub fn next_backoff(current: Duration) -> Duration {
    let doubled = current.saturating_mul(2);
    doubled.clamp(Duration::from_secs(1), Duration::from_secs(10))
}

#[derive(Serialize)]
struct ClientHello<'a> {
    op: &'static str,
    req_id: &'a str,
    role: &'static str,
    subscribe: &'static [&'static str],
}

#[derive(Serialize)]
struct VoiceWake<'a> {
    op: &'static str,
    req_id: String,
    wake_word: &'a str,
    confidence: f32,
}

#[derive(Serialize)]
struct VoiceSpeechEnd {
    op: &'static str,
    req_id: String,
    audio_wav_b64: String,
    duration_ms: u64,
}

#[derive(Serialize)]
struct VoiceSpeechPartial {
    op: &'static str,
    req_id: String,
    audio_wav_b64: String,
}

#[derive(Serialize)]
struct ChatCancel {
    op: &'static str,
    req_id: String,
}

type TaggedStream = (u64, UnixStream);
type SharedWriter = Arc<Mutex<Option<TaggedStream>>>;
type ReaderHandoff = Arc<(Mutex<Option<TaggedStream>>, Condvar)>;

/// Persistent NDJSON IPC client for `champo-ear`.
/// Runs a background reader/reconnect thread that keeps `assistant_state` synchronized
/// for echo-guard suppression while never subscribing to `chat.chunk`.
pub struct EarIpcClient {
    socket_path: PathBuf,
    on_demand: bool,
    assistant_state: Arc<Mutex<AssistantState>>,
    awaiting_followup: Arc<AtomicBool>,
    followup_ready_at: Arc<Mutex<Option<Instant>>>,
    next_conn_id: AtomicU64,
    writer: SharedWriter,
    reader_handoff: ReaderHandoff,
    shutdown: Arc<AtomicBool>,
    req_seq: AtomicU64,
    worker: Option<JoinHandle<()>>,
}

impl EarIpcClient {
    pub fn start(socket_path: PathBuf) -> Self {
        Self::start_with_mode(socket_path, false)
    }

    /// Starts in lazy/on-demand mode: never connects until a voice event is sent,
    /// allowing `champo.socket` to keep `champo-daemon` asleep at 0 MB RAM while idle.
    pub fn start_on_demand(socket_path: PathBuf) -> Self {
        Self::start_with_mode(socket_path, true)
    }

    fn start_with_mode(socket_path: PathBuf, on_demand: bool) -> Self {
        let assistant_state = Arc::new(Mutex::new(AssistantState::Idle));
        let awaiting_followup = Arc::new(AtomicBool::new(false));
        let followup_ready_at = Arc::new(Mutex::new(None));
        let writer = Arc::new(Mutex::new(None));
        let reader_handoff = Arc::new((Mutex::new(None), Condvar::new()));
        let shutdown = Arc::new(AtomicBool::new(false));

        let path_bg = socket_path.clone();
        let state_bg = Arc::clone(&assistant_state);
        let awaiting_bg = Arc::clone(&awaiting_followup);
        let followup_bg = Arc::clone(&followup_ready_at);
        let writer_bg = Arc::clone(&writer);
        let handoff_bg = Arc::clone(&reader_handoff);
        let shutdown_bg = Arc::clone(&shutdown);

        let worker = thread::Builder::new()
            .name("champo-ear-ipc".to_string())
            .spawn(move || {
                if on_demand {
                    on_demand_reader_loop(
                        handoff_bg,
                        state_bg,
                        awaiting_bg,
                        followup_bg,
                        writer_bg,
                        shutdown_bg,
                    );
                } else {
                    connection_loop(
                        path_bg,
                        state_bg,
                        awaiting_bg,
                        followup_bg,
                        writer_bg,
                        shutdown_bg,
                    );
                }
            })
            .expect("failed to spawn champo-ear-ipc thread");

        Self {
            socket_path,
            on_demand,
            assistant_state,
            awaiting_followup,
            followup_ready_at,
            next_conn_id: AtomicU64::new(0),
            writer,
            reader_handoff,
            shutdown,
            req_seq: AtomicU64::new(0),
            worker: Some(worker),
        }
    }

    pub fn set_awaiting_followup(&self, val: bool) {
        self.awaiting_followup.store(val, Ordering::SeqCst);
        if !val {
            *self
                .followup_ready_at
                .lock()
                .unwrap_or_else(|e| e.into_inner()) = None;
        }
    }

    pub fn take_followup_ready(&self) -> bool {
        if self.assistant_state() != AssistantState::Idle {
            return false;
        }
        let mut guard = self
            .followup_ready_at
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        if let Some(at) = *guard {
            if Instant::now() >= at {
                *guard = None;
                self.awaiting_followup.store(false, Ordering::SeqCst);
                return true;
            }
        }
        false
    }

    pub fn assistant_state(&self) -> AssistantState {
        *self
            .assistant_state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
    }

    /// Echo guard: suppresses wake-word / VAD self-triggering while the assistant
    /// is `SPEAKING` unless the microphone energy exceeds `barge_in_threshold`.
    pub fn should_suppress_for_echo(&self, frame_rms: f32, barge_in_threshold: f32) -> bool {
        self.assistant_state() == AssistantState::Speaking && frame_rms < barge_in_threshold
    }

    pub fn is_connected(&self) -> bool {
        self.writer
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .is_some()
    }

    fn next_req_id(&self) -> String {
        let n = self.req_seq.fetch_add(1, Ordering::Relaxed) + 1;
        format!("ear-{n}")
    }

    fn connect_on_demand(&self) -> Result<(), String> {
        let stream = UnixStream::connect(&self.socket_path)
            .map_err(|e| format!("failed to connect to {}: {e}", self.socket_path.display()))?;
        let _ = stream.set_read_timeout(Some(Duration::from_millis(250)));
        let mut write_half = stream
            .try_clone()
            .map_err(|e| format!("socket clone error: {e}"))?;

        let hello = ClientHello {
            op: "client.hello",
            req_id: "ear-hello",
            role: "ear",
            subscribe: &["state.changed", "tts.speaking"],
        };
        let mut hello_line =
            serde_json::to_string(&hello).map_err(|e| format!("json serialize error: {e}"))?;
        hello_line.push('\n');
        write_half
            .write_all(hello_line.as_bytes())
            .and_then(|()| write_half.flush())
            .map_err(|e| format!("handshake write error: {e}"))?;

        let conn_id = self.next_conn_id.fetch_add(1, Ordering::SeqCst) + 1;
        {
            let mut guard = self.writer.lock().unwrap_or_else(|e| e.into_inner());
            *guard = Some((conn_id, write_half));
        }
        {
            let (lock, cvar) = &*self.reader_handoff;
            let mut slot = lock.lock().unwrap_or_else(|e| e.into_inner());
            *slot = Some((conn_id, stream));
            cvar.notify_one();
        }
        Ok(())
    }

    fn send_serialized<T: Serialize>(&self, payload: &T) -> Result<(), String> {
        let mut line =
            serde_json::to_string(payload).map_err(|e| format!("json serialize error: {e}"))?;
        line.push('\n');

        if self.on_demand && !self.is_connected() {
            self.connect_on_demand()?;
        }

        let mut guard = self.writer.lock().unwrap_or_else(|e| e.into_inner());
        let Some((_, stream)) = guard.as_mut() else {
            return Err("not connected to champo.sock".to_string());
        };
        if let Err(err) = stream.write_all(line.as_bytes()).and_then(|()| stream.flush()) {
            *guard = None;
            drop(guard);
            if self.on_demand {
                self.connect_on_demand()?;
                let mut guard2 = self.writer.lock().unwrap_or_else(|e| e.into_inner());
                let Some((_, stream2)) = guard2.as_mut() else {
                    return Err("not connected to champo.sock".to_string());
                };
                if let Err(err2) = stream2.write_all(line.as_bytes()).and_then(|()| stream2.flush()) {
                    *guard2 = None;
                    return Err(format!("socket write error: {err2}"));
                }
                return Ok(());
            }
            return Err(format!("socket write error: {err}"));
        }
        Ok(())
    }

    /// Emits `voice.wake` to `champo.sock`.
    pub fn send_wake(&self, wake_word: &str, confidence: f32) -> Result<(), String> {
        let payload = VoiceWake {
            op: "voice.wake",
            req_id: self.next_req_id(),
            wake_word,
            confidence,
        };
        self.send_serialized(&payload)
    }

    /// Emits `voice.speech_end` with base64-encoded WAV audio to `champo.sock`.
    pub fn send_speech_end(&self, wav_bytes: &[u8], duration_ms: u64) -> Result<(), String> {
        let payload = VoiceSpeechEnd {
            op: "voice.speech_end",
            req_id: self.next_req_id(),
            audio_wav_b64: BASE64_STANDARD.encode(wav_bytes),
            duration_ms,
        };
        self.send_serialized(&payload)
    }

    /// Emits `voice.speech_partial` with an interim WAV snapshot for live dictation.
    pub fn send_speech_partial(&self, wav_bytes: &[u8]) -> Result<(), String> {
        let payload = VoiceSpeechPartial {
            op: "voice.speech_partial",
            req_id: self.next_req_id(),
            audio_wav_b64: BASE64_STANDARD.encode(wav_bytes),
        };
        self.send_serialized(&payload)
    }

    /// Emits `chat.cancel` to cleanly close a timed-out listening/follow-up window.
    pub fn send_cancel(&self) -> Result<(), String> {
        let payload = ChatCancel {
            op: "chat.cancel",
            req_id: self.next_req_id(),
        };
        self.send_serialized(&payload)
    }

    pub fn shutdown(&self) {
        self.shutdown.store(true, Ordering::SeqCst);
        let (lock, cvar) = &*self.reader_handoff;
        let _g = lock.lock().unwrap_or_else(|e| e.into_inner());
        cvar.notify_all();
    }
}

impl Drop for EarIpcClient {
    fn drop(&mut self) {
        self.shutdown.store(true, Ordering::SeqCst);
        {
            let (lock, cvar) = &*self.reader_handoff;
            let _g = lock.lock().unwrap_or_else(|e| e.into_inner());
            cvar.notify_all();
        }
        if let Some(handle) = self.worker.take() {
            let _ = handle.join();
        }
    }
}

fn sleep_interruptible(duration: Duration, shutdown: &AtomicBool) {
    let step = Duration::from_millis(100);
    let mut elapsed = Duration::ZERO;
    while elapsed < duration && !shutdown.load(Ordering::Relaxed) {
        let remaining = duration.saturating_sub(elapsed);
        thread::sleep(remaining.min(step));
        elapsed += step;
    }
}

fn apply_server_event(
    frame: &Value,
    state_lock: &Mutex<AssistantState>,
    awaiting_followup: &AtomicBool,
    followup_ready_at: &Mutex<Option<Instant>>,
) {
    let Some(msg_type) = frame.get("type").and_then(Value::as_str) else {
        return;
    };

    let new_state = match msg_type {
        "snapshot" | "state.changed" => frame
            .get("state")
            .and_then(Value::as_str)
            .and_then(AssistantState::from_wire),
        "tts.speaking" => frame.get("speaking").and_then(Value::as_bool).and_then(|s| {
            if s {
                Some(AssistantState::Speaking)
            } else {
                // Only transition SPEAKING -> IDLE on tts.speaking:false so an interleaved
                // stale stop never clobbers PROCESSING/EXECUTING.
                let cur = *state_lock.lock().unwrap_or_else(|e| e.into_inner());
                (cur == AssistantState::Speaking).then_some(AssistantState::Idle)
            }
        }),
        _ => None,
    };

    if let Some(next) = new_state {
        let mut guard = state_lock.lock().unwrap_or_else(|e| e.into_inner());
        let prev = *guard;
        *guard = next;
        drop(guard);

        if next == AssistantState::Speaking {
            awaiting_followup.store(true, Ordering::SeqCst);
            *followup_ready_at.lock().unwrap_or_else(|e| e.into_inner()) = None;
        } else if prev == AssistantState::Speaking
            && next == AssistantState::Idle
            && awaiting_followup.load(Ordering::SeqCst)
        {
            *followup_ready_at.lock().unwrap_or_else(|e| e.into_inner()) =
                Some(Instant::now() + Duration::from_millis(250));
        } else if matches!(next, AssistantState::Processing | AssistantState::Executing) {
            *followup_ready_at.lock().unwrap_or_else(|e| e.into_inner()) = None;
        }
    }
}

fn on_demand_reader_loop(
    handoff: ReaderHandoff,
    state_lock: Arc<Mutex<AssistantState>>,
    awaiting_followup: Arc<AtomicBool>,
    followup_ready_at: Arc<Mutex<Option<Instant>>>,
    writer_lock: SharedWriter,
    shutdown: Arc<AtomicBool>,
) {
    let (lock, cvar) = &*handoff;
    while !shutdown.load(Ordering::Relaxed) {
        let entry = {
            let mut slot = lock.lock().unwrap_or_else(|e| e.into_inner());
            while slot.is_none() && !shutdown.load(Ordering::Relaxed) {
                slot = cvar.wait(slot).unwrap_or_else(|e| e.into_inner());
            }
            slot.take()
        };
        let Some((conn_id, stream)) = entry else {
            break;
        };

        let mut reader = BufReader::new(stream);
        let mut line = String::new();
        while !shutdown.load(Ordering::Relaxed) {
            line.clear();
            match reader.read_line(&mut line) {
                Ok(0) => break, // daemon went to sleep / closed socket
                Ok(_) => {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
                        apply_server_event(
                            &val,
                            &state_lock,
                            &awaiting_followup,
                            &followup_ready_at,
                        );
                    }
                }
                Err(e)
                    if matches!(
                        e.kind(),
                        ErrorKind::WouldBlock | ErrorKind::TimedOut | ErrorKind::Interrupted
                    ) =>
                {
                    continue;
                }
                Err(_) => break,
            }
        }

        // Only clear writer & reset state if a newer reconnect hasn't already replaced us.
        let cleared_current = {
            let mut guard = writer_lock.lock().unwrap_or_else(|e| e.into_inner());
            if guard.as_ref().is_some_and(|(id, _)| *id == conn_id) {
                *guard = None;
                true
            } else {
                guard.is_none()
            }
        };
        if cleared_current {
            *state_lock.lock().unwrap_or_else(|e| e.into_inner()) = AssistantState::Idle;
            awaiting_followup.store(false, Ordering::SeqCst);
            *followup_ready_at.lock().unwrap_or_else(|e| e.into_inner()) = None;
        }
    }
}

fn connection_loop(
    socket_path: PathBuf,
    state_lock: Arc<Mutex<AssistantState>>,
    awaiting_followup: Arc<AtomicBool>,
    followup_ready_at: Arc<Mutex<Option<Instant>>>,
    writer_lock: SharedWriter,
    shutdown: Arc<AtomicBool>,
) {
    let mut backoff = Duration::from_secs(1);
    let mut conn_seq: u64 = 0;

    while !shutdown.load(Ordering::Relaxed) {
        match UnixStream::connect(&socket_path) {
            Ok(stream) => {
                backoff = Duration::from_secs(1);
                conn_seq += 1;
                let _ = stream.set_read_timeout(Some(Duration::from_millis(250)));

                let Ok(mut write_half) = stream.try_clone() else {
                    sleep_interruptible(backoff, &shutdown);
                    backoff = next_backoff(backoff);
                    continue;
                };

                // Immediately register role & minimal subscription filter so we are
                // never woken by high-rate `chat.chunk` streams.
                let hello = ClientHello {
                    op: "client.hello",
                    req_id: "ear-hello",
                    role: "ear",
                    subscribe: &["state.changed", "tts.speaking"],
                };
                let Ok(mut hello_line) = serde_json::to_string(&hello) else {
                    sleep_interruptible(backoff, &shutdown);
                    backoff = next_backoff(backoff);
                    continue;
                };
                hello_line.push('\n');
                if write_half.write_all(hello_line.as_bytes()).is_err()
                    || write_half.flush().is_err()
                {
                    sleep_interruptible(backoff, &shutdown);
                    backoff = next_backoff(backoff);
                    continue;
                }

                {
                    let mut guard = writer_lock.lock().unwrap_or_else(|e| e.into_inner());
                    *guard = Some((conn_seq, write_half));
                }

                let mut reader = BufReader::new(stream);
                let mut line = String::new();

                while !shutdown.load(Ordering::Relaxed) {
                    line.clear();
                    match reader.read_line(&mut line) {
                        Ok(0) => break, // server closed socket
                        Ok(_) => {
                            let trimmed = line.trim();
                            if trimmed.is_empty() {
                                continue;
                            }
                            if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
                                apply_server_event(
                                    &val,
                                    &state_lock,
                                    &awaiting_followup,
                                    &followup_ready_at,
                                );
                            }
                        }
                        Err(e)
                            if matches!(
                                e.kind(),
                                ErrorKind::WouldBlock
                                    | ErrorKind::TimedOut
                                    | ErrorKind::Interrupted
                            ) =>
                        {
                            continue;
                        }
                        Err(_) => break,
                    }
                }

                {
                    let mut guard = writer_lock.lock().unwrap_or_else(|e| e.into_inner());
                    *guard = None;
                }
                *state_lock.lock().unwrap_or_else(|e| e.into_inner()) = AssistantState::Idle;
                awaiting_followup.store(false, Ordering::SeqCst);
                *followup_ready_at.lock().unwrap_or_else(|e| e.into_inner()) = None;
            }
            Err(_) => {
                sleep_interruptible(backoff, &shutdown);
                backoff = next_backoff(backoff);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::os::unix::net::UnixListener;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn exponential_backoff_clamps_between_1s_and_10s() {
        let mut d = Duration::from_secs(1);
        d = next_backoff(d);
        assert_eq!(d, Duration::from_secs(2));
        d = next_backoff(d);
        assert_eq!(d, Duration::from_secs(4));
        d = next_backoff(d);
        assert_eq!(d, Duration::from_secs(8));
        d = next_backoff(d);
        assert_eq!(d, Duration::from_secs(10));
        d = next_backoff(d);
        assert_eq!(d, Duration::from_secs(10));
    }

    #[test]
    fn ipc_client_sends_hello_tracks_state_and_emits_voice_events() {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let sock_path = std::env::temp_dir().join(format!("champo_ear_ipc_{nanos}.sock"));
        let _ = std::fs::remove_file(&sock_path);

        let listener = UnixListener::bind(&sock_path).unwrap();

        let server_thread = thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            // Push initial snapshot
            conn.write_all(b"{\"type\":\"snapshot\",\"state\":\"IDLE\"}\n")
                .unwrap();
            conn.flush().unwrap();

            let mut reader = BufReader::new(conn.try_clone().unwrap());
            let mut received = Vec::new();

            // Expect client.hello
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            received.push(serde_json::from_str::<Value>(line.trim()).unwrap());

            // Push state.changed -> SPEAKING
            conn.write_all(b"{\"type\":\"state.changed\",\"state\":\"SPEAKING\"}\n")
                .unwrap();
            conn.flush().unwrap();

            // Expect voice.wake
            line.clear();
            reader.read_line(&mut line).unwrap();
            received.push(serde_json::from_str::<Value>(line.trim()).unwrap());

            // Expect voice.speech_end
            line.clear();
            reader.read_line(&mut line).unwrap();
            received.push(serde_json::from_str::<Value>(line.trim()).unwrap());

            received
        });

        let client = EarIpcClient::start(sock_path.clone());

        // Wait up to 2s for connection & SPEAKING state update
        for _ in 0..40 {
            if client.is_connected() && client.assistant_state() == AssistantState::Speaking {
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }

        assert!(client.is_connected());
        assert_eq!(client.assistant_state(), AssistantState::Speaking);
        assert!(client.should_suppress_for_echo(0.03, 0.12));
        assert!(!client.should_suppress_for_echo(0.20, 0.12));

        client.send_wake("hey_champo", 0.95).unwrap();
        client.send_speech_end(b"RIFFtest", 1250).unwrap();

        let received = server_thread.join().unwrap();
        drop(client);
        let _ = std::fs::remove_file(&sock_path);

        assert_eq!(received[0]["op"], "client.hello");
        assert_eq!(received[0]["role"], "ear");
        assert_eq!(
            received[0]["subscribe"],
            json!(["state.changed", "tts.speaking"])
        );

        assert_eq!(received[1]["op"], "voice.wake");
        assert_eq!(received[1]["wake_word"], "hey_champo");

        assert_eq!(received[2]["op"], "voice.speech_end");
        assert_eq!(received[2]["duration_ms"], 1250);
        assert_eq!(
            received[2]["audio_wav_b64"],
            BASE64_STANDARD.encode(b"RIFFtest")
        );
    }

    #[test]
    fn tts_speaking_false_does_not_override_processing_state() {
        let state = Mutex::new(AssistantState::Processing);
        let awaiting = AtomicBool::new(false);
        let ready = Mutex::new(None);
        let frame = json!({ "type": "tts.speaking", "speaking": false });
        apply_server_event(&frame, &state, &awaiting, &ready);
        assert_eq!(*state.lock().unwrap(), AssistantState::Processing);

        *state.lock().unwrap() = AssistantState::Speaking;
        apply_server_event(&frame, &state, &awaiting, &ready);
        assert_eq!(*state.lock().unwrap(), AssistantState::Idle);
    }
}
