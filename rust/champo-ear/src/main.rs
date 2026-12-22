use champo_ear::ipc::{resolve_socket_path, AssistantState, EarIpcClient};
use champo_ear::voiceprint::{default_enroll_dir, AdaptiveVoiceVad, VoiceprintMatcher};
use champo_ear::wav::pcm16_to_wav;
use champo_ear::wake::{TriggerWakeDetector, WakeDetector};
use std::env;
use std::io::{ErrorKind, Read};
use std::path::PathBuf;
use std::process::{Child, Command, ExitCode, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

const SAMPLE_RATE: u32 = 16_000;
const FRAME_SAMPLES: usize = 512; // 32ms at 16 kHz
const FRAME_BYTES: usize = FRAME_SAMPLES * 2; // s16le
const FRAME_MS: u64 = 32;

static SHUTDOWN_REQUESTED: AtomicBool = AtomicBool::new(false);
static WAKE_SIGNAL_RECEIVED: AtomicBool = AtomicBool::new(false);
static RELOAD_SIGNAL_RECEIVED: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_shutdown_signal(_sig: libc::c_int) {
    SHUTDOWN_REQUESTED.store(true, Ordering::SeqCst);
}

extern "C" fn handle_wake_signal(_sig: libc::c_int) {
    WAKE_SIGNAL_RECEIVED.store(true, Ordering::SeqCst);
}

extern "C" fn handle_reload_signal(_sig: libc::c_int) {
    RELOAD_SIGNAL_RECEIVED.store(true, Ordering::SeqCst);
}

fn install_signal_handlers() {
    unsafe {
        let mut sa_term: libc::sigaction = std::mem::zeroed();
        sa_term.sa_sigaction = handle_shutdown_signal as *const () as usize;
        sa_term.sa_flags = 0;
        libc::sigemptyset(&mut sa_term.sa_mask);
        libc::sigaction(libc::SIGTERM, &sa_term, std::ptr::null_mut());
        libc::sigaction(libc::SIGINT, &sa_term, std::ptr::null_mut());

        let mut sa_usr1: libc::sigaction = std::mem::zeroed();
        sa_usr1.sa_sigaction = handle_wake_signal as *const () as usize;
        sa_usr1.sa_flags = libc::SA_RESTART;
        libc::sigemptyset(&mut sa_usr1.sa_mask);
        libc::sigaction(libc::SIGUSR1, &sa_usr1, std::ptr::null_mut());

        let mut sa_hup: libc::sigaction = std::mem::zeroed();
        sa_hup.sa_sigaction = handle_reload_signal as *const () as usize;
        sa_hup.sa_flags = libc::SA_RESTART;
        libc::sigemptyset(&mut sa_hup.sa_mask);
        libc::sigaction(libc::SIGHUP, &sa_hup, std::ptr::null_mut());
    }
}

struct EarConfig {
    socket: Option<String>,
    wake_word: String,
    enroll_dir: PathBuf,
    audio_target: String,
    silence_ms: u64,
    max_utterance_ms: u64,
    followup_timeout_ms: u64,
    trigger_file: Option<PathBuf>,
}

impl Default for EarConfig {
    fn default() -> Self {
        Self {
            socket: None,
            wake_word: "hey_champo".to_string(),
            enroll_dir: default_enroll_dir(),
            audio_target: "auto_internal".to_string(),
            silence_ms: 1000,
            max_utterance_ms: 12_000,
            followup_timeout_ms: 0,
            trigger_file: None,
        }
    }
}

fn usage() -> &'static str {
    "Usage: champo-ear [options]\n\
     \n\
     Options:\n\
       --socket <path>              CHAMPO Unix socket path\n\
       --wake-word <name>           Wake word label (default: hey_champo)\n\
       --enroll-dir <path>          Personal voiceprint sample directory\n\
       --audio-target <name>        PipeWire source ('auto_internal', 'default', or node name)\n\
       --silence-ms <u64>           Trailing silence end-of-speech ms (default: 1000)\n\
       --max-utterance-ms <u64>     Max utterance duration ms (default: 12000)\n\
       --followup-timeout-ms <u64>  Post-response follow-up timeout ms (default: 0 = disabled)\n\
       --trigger-file <path>        Optional file path polled to trigger wake\n"
}

fn parse_args<I>(args: I) -> Result<EarConfig, String>
where
    I: IntoIterator<Item = String>,
{
    let mut cfg = EarConfig::default();
    let mut iter = args.into_iter();

    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--socket" | "-s" => {
                cfg.socket = Some(
                    iter.next()
                        .ok_or_else(|| "--socket requires a value".to_string())?,
                );
            }
            "--wake-word" => {
                cfg.wake_word = iter
                    .next()
                    .ok_or_else(|| "--wake-word requires a value".to_string())?;
            }
            "--enroll-dir" => {
                cfg.enroll_dir = PathBuf::from(
                    iter.next()
                        .ok_or_else(|| "--enroll-dir requires a value".to_string())?,
                );
            }
            "--audio-target" => {
                cfg.audio_target = iter
                    .next()
                    .ok_or_else(|| "--audio-target requires a value".to_string())?;
            }
            "--silence-ms" => {
                let raw = iter
                    .next()
                    .ok_or_else(|| "--silence-ms requires a value".to_string())?;
                cfg.silence_ms = raw
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --silence-ms: {raw}"))?;
            }
            "--max-utterance-ms" => {
                let raw = iter
                    .next()
                    .ok_or_else(|| "--max-utterance-ms requires a value".to_string())?;
                let parsed = raw
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --max-utterance-ms: {raw}"))?;
                cfg.max_utterance_ms = parsed.clamp(1_000, 22_000);
            }
            "--followup-timeout-ms" => {
                let raw = iter
                    .next()
                    .ok_or_else(|| "--followup-timeout-ms requires a value".to_string())?;
                cfg.followup_timeout_ms = raw
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --followup-timeout-ms: {raw}"))?;
            }
            "--trigger-file" => {
                cfg.trigger_file = Some(PathBuf::from(
                    iter.next()
                        .ok_or_else(|| "--trigger-file requires a value".to_string())?,
                ));
            }
            "--help" | "-h" => return Err(usage().to_string()),
            other => return Err(format!("unknown option '{other}'\n\n{}", usage())),
        }
    }

    Ok(cfg)
}

/// Auto-detect the laptop's built-in internal microphone via `pactl list short sources`.
fn resolve_internal_mic_source() -> Option<String> {
    let output = Command::new("pactl")
        .args(["list", "short", "sources"])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    let mut fallback: Option<String> = None;
    for line in stdout.lines() {
        let mut cols = line.split_whitespace();
        let _idx = cols.next();
        let Some(name) = cols.next() else {
            continue;
        };
        if name.contains(".monitor") || name.contains("bluez") {
            continue;
        }
        let lower = name.to_ascii_lowercase();
        if lower.contains("mic1") || lower.contains("internal") || lower.contains("digital") {
            return Some(name.to_string());
        }
        if fallback.is_none() && lower.starts_with("alsa_input.pci-") {
            fallback = Some(name.to_string());
        }
    }
    fallback
}

/// Ensures `pw-record` is always terminated and reaped on drop.
struct ChildGuard {
    child: Child,
}

impl Drop for ChildGuard {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn spawn_pw_record(target: Option<&str>) -> Result<ChildGuard, String> {
    let mut cmd = Command::new("pw-record");
    if let Some(t) = target {
        cmd.args(["--target", t]);
    }
    let child = cmd
        .args([
            "--raw",
            "--format",
            "s16",
            "--rate",
            "16000",
            "--channels",
            "1",
            "-",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("failed to spawn pw-record: {e}"))?;
    Ok(ChildGuard { child })
}

fn read_frame_exact(
    reader: &mut impl Read,
    buf: &mut [u8; FRAME_BYTES],
) -> Result<bool, std::io::Error> {
    let mut filled = 0;
    while filled < buf.len() {
        if SHUTDOWN_REQUESTED.load(Ordering::Relaxed) {
            return Ok(false);
        }
        match reader.read(&mut buf[filled..]) {
            Ok(0) => return Ok(false),
            Ok(n) => filled += n,
            Err(e) if e.kind() == ErrorKind::Interrupted => {
                if SHUTDOWN_REQUESTED.load(Ordering::Relaxed) {
                    return Ok(false);
                }
                continue;
            }
            Err(e) => return Err(e),
        }
    }
    Ok(true)
}

fn decode_s16le_frame(raw: &[u8; FRAME_BYTES], out: &mut [i16; FRAME_SAMPLES]) {
    for (i, chunk) in raw.chunks_exact(2).enumerate() {
        out[i] = i16::from_le_bytes([chunk[0], chunk[1]]);
    }
}

struct CaptureState {
    active: bool,
    samples: Vec<i16>,
    total_frames: u64,
    ignore_frames: u64,
    saw_speech: bool,
    silence_frames: u64,
    silence_end_frames: u64,
    no_speech_frames: u64,
    max_frames: u64,
    partial_tick: u64,
    last_partial_samples: usize,
}

impl CaptureState {
    fn new(silence_ms: u64, max_utterance_ms: u64) -> Self {
        Self {
            active: false,
            samples: Vec::with_capacity(SAMPLE_RATE as usize * 6),
            total_frames: 0,
            ignore_frames: 6, // ~192ms ignore right after wake beep
            saw_speech: false,
            silence_frames: 0,
            silence_end_frames: (silence_ms / FRAME_MS).max(1),
            no_speech_frames: 6000 / FRAME_MS,
            max_frames: (max_utterance_ms / FRAME_MS).max(1),
            partial_tick: 0,
            last_partial_samples: 0,
        }
    }

    fn begin(&mut self, no_speech_timeout_ms: u64, ignore_frames: u64) {
        self.samples.clear();
        self.active = true;
        self.total_frames = 0;
        self.ignore_frames = ignore_frames;
        self.saw_speech = false;
        self.silence_frames = 0;
        self.no_speech_frames = (no_speech_timeout_ms / FRAME_MS).max(1);
        self.partial_tick = 0;
        self.last_partial_samples = 0;
    }

    fn reset(&mut self) {
        self.active = false;
        self.samples.clear();
        self.total_frames = 0;
        self.saw_speech = false;
        self.silence_frames = 0;
        self.partial_tick = 0;
        self.last_partial_samples = 0;
    }

    /// Feed one 32ms frame. Returns `Some(Option<(wav_bytes, duration_ms)>)` when capture ends.
    fn feed(
        &mut self,
        frame: &[i16; FRAME_SAMPLES],
        is_speech: bool,
    ) -> (Option<Option<(Vec<u8>, u64)>>, Option<Vec<u8>>) {
        self.total_frames += 1;
        if self.total_frames <= self.ignore_frames {
            return (None, None);
        }

        self.samples.extend_from_slice(frame);
        if is_speech {
            self.saw_speech = true;
            self.silence_frames = 0;
        } else if self.saw_speech {
            self.silence_frames += 1;
        }

        if self.saw_speech && self.silence_frames >= self.silence_end_frames {
            let wav = pcm16_to_wav(&self.samples, SAMPLE_RATE);
            let dur = self.total_frames * FRAME_MS;
            self.reset();
            return (Some(Some((wav, dur))), None);
        }

        if !self.saw_speech && self.total_frames >= self.no_speech_frames {
            self.reset();
            return (Some(None), None);
        }

        if self.total_frames >= self.max_frames {
            let out = if self.saw_speech {
                Some((
                    pcm16_to_wav(&self.samples, SAMPLE_RATE),
                    self.total_frames * FRAME_MS,
                ))
            } else {
                None
            };
            self.reset();
            return (Some(out), None);
        }

        // Emit interim partial WAV snapshot every ~0.9s (28 frames) for live chatbox dictation
        self.partial_tick += 1;
        let partial = if self.saw_speech
            && self.partial_tick >= 28
            && self.samples.len() >= self.last_partial_samples + 4800
        {
            self.partial_tick = 0;
            self.last_partial_samples = self.samples.len();
            Some(pcm16_to_wav(&self.samples, SAMPLE_RATE))
        } else {
            None
        };

        (None, partial)
    }
}

fn run(cfg: EarConfig) -> Result<(), String> {
    install_signal_handlers();

    let socket_path = resolve_socket_path(cfg.socket.as_deref());
    let mic_target: Option<String> = match cfg.audio_target.as_str() {
        "auto_internal" => resolve_internal_mic_source(),
        "default" => None,
        other => Some(other.to_string()),
    };

    eprintln!(
        "champo-ear (native Rust): starting (socket={}, mic={}, enroll_dir={})",
        socket_path.display(),
        mic_target.as_deref().unwrap_or("system-default"),
        cfg.enroll_dir.display()
    );

    let on_demand = env::var("CHAMPO_EAR_ON_DEMAND")
        .map(|v| v != "0" && !v.eq_ignore_ascii_case("false"))
        .unwrap_or(true);
    let ipc = if on_demand {
        EarIpcClient::start_on_demand(socket_path)
    } else {
        EarIpcClient::start(socket_path)
    };
    let mut voiceprint = VoiceprintMatcher::new(cfg.enroll_dir.clone());
    let mut vad = AdaptiveVoiceVad::new();
    let mut capture = CaptureState::new(cfg.silence_ms, cfg.max_utterance_ms);

    let wake_signal_bridge = Arc::new(AtomicBool::new(false));
    let mut manual_trigger = TriggerWakeDetector::new(
        cfg.wake_word.clone(),
        Arc::clone(&wake_signal_bridge),
        cfg.trigger_file.clone(),
        None,
    );

    let mut raw_buf = [0u8; FRAME_BYTES];
    let mut pcm_frame = [0i16; FRAME_SAMPLES];
    let mut vp_buf: Vec<i16> = Vec::with_capacity(SAMPLE_RATE as usize * 2);
    let mut vp_in_speech = false;
    let mut vp_quiet_frames: usize = 0;

    while !SHUTDOWN_REQUESTED.load(Ordering::Relaxed) {
        let mut pw = match spawn_pw_record(mic_target.as_deref()) {
            Ok(guard) => guard,
            Err(err) => {
                eprintln!("champo-ear: {err}; retrying in 2s");
                thread::sleep(Duration::from_secs(2));
                continue;
            }
        };

        let Some(mut stdout) = pw.child.stdout.take() else {
            return Err("pw-record stdout pipe unavailable".to_string());
        };

        while !SHUTDOWN_REQUESTED.load(Ordering::Relaxed) {
            match read_frame_exact(&mut stdout, &mut raw_buf) {
                Ok(true) => {}
                Ok(false) => break,
                Err(err) => {
                    eprintln!("champo-ear: audio read error: {err}");
                    break;
                }
            }

            if WAKE_SIGNAL_RECEIVED.swap(false, Ordering::SeqCst) {
                wake_signal_bridge.store(true, Ordering::SeqCst);
            }
            if RELOAD_SIGNAL_RECEIVED.swap(false, Ordering::SeqCst) {
                voiceprint.reload_if_changed(true);
            }

            decode_s16le_frame(&raw_buf, &mut pcm_frame);

            let remote_state = ipc.assistant_state();

            // Echo guard: ignore room/speaker audio while Champo is busy or speaking
            if !capture.active
                && matches!(
                    remote_state,
                    AssistantState::Speaking
                        | AssistantState::Processing
                        | AssistantState::Executing
                )
            {
                vp_buf.clear();
                vp_in_speech = false;
                vp_quiet_frames = 0;
                vad.reset();
                continue;
            }

            // Optional post-response follow-up listening window (disabled when followup_timeout_ms == 0)
            if !capture.active && ipc.take_followup_ready() {
                if cfg.followup_timeout_ms == 0 {
                    continue;
                }
                vp_buf.clear();
                vp_in_speech = false;
                vp_quiet_frames = 0;
                vad.reset();
                if ipc.send_wake("followup", 1.0).is_ok() {
                    capture.begin(cfg.followup_timeout_ms, 2);
                    eprintln!(
                        "champo-ear: opened {}ms follow-up listening window",
                        cfg.followup_timeout_ms
                    );
                }
                continue;
            }

            let is_speech = vad.is_speech(&pcm_frame);

            if capture.active {
                let (finished, partial_wav) = capture.feed(&pcm_frame, is_speech);
                if let Some(wav) = partial_wav {
                    let _ = ipc.send_speech_partial(&wav);
                }
                if let Some(result) = finished {
                    vad.reset();
                    match result {
                        Some((wav_bytes, duration_ms)) => {
                            ipc.set_awaiting_followup(cfg.followup_timeout_ms > 0);
                            eprintln!(
                                "champo-ear: speech ended ({duration_ms} ms, {} bytes WAV)",
                                wav_bytes.len()
                            );
                            if let Err(err) = ipc.send_speech_end(&wav_bytes, duration_ms) {
                                eprintln!("champo-ear: failed to send voice.speech_end: {err}");
                            }
                        }
                        None => {
                            ipc.set_awaiting_followup(false);
                            let _ = ipc.send_cancel();
                        }
                    }
                }
                continue;
            }

            // Manual SIGUSR1 / trigger-file wake support
            if let Some(hit) = manual_trigger.feed(&pcm_frame) {
                if ipc.send_wake(&hit.wake_word, hit.confidence).is_ok() {
                    capture.begin(6000, 6);
                }
                continue;
            }

            // Personal 3-5 sample MFCC + DTW wake-word matcher
            if voiceprint.is_ready() {
                if is_speech {
                    vp_in_speech = true;
                    vp_quiet_frames = 0;
                    if vp_buf.len() < (SAMPLE_RATE as usize) * 2 {
                        vp_buf.extend_from_slice(&pcm_frame);
                    }
                } else if vp_in_speech {
                    vp_quiet_frames += 1;
                    vp_buf.extend_from_slice(&pcm_frame);
                    if vp_quiet_frames >= 8 {
                        // ~256ms pause ends wake candidate
                        let min_samples = (SAMPLE_RATE as usize * 35) / 100;
                        if vp_buf.len() >= min_samples {
                            let (matched, conf) = voiceprint.match_pcm(&vp_buf);
                            if matched {
                                eprintln!(
                                    "champo-ear: personal voiceprint wake matched (conf={conf:.2})"
                                );
                                if ipc.send_wake(&cfg.wake_word, conf).is_ok() {
                                    capture.begin(6000, 6);
                                }
                            }
                        }
                        vp_buf.clear();
                        vp_in_speech = false;
                        vp_quiet_frames = 0;
                    }
                }
            }
        }

        capture.reset();
        if !SHUTDOWN_REQUESTED.load(Ordering::Relaxed) {
            eprintln!("champo-ear: pw-record stream ended; restarting in 1s");
            thread::sleep(Duration::from_secs(1));
        }
    }

    ipc.shutdown();
    eprintln!("champo-ear: shutdown complete");
    Ok(())
}

fn main() -> ExitCode {
    let cfg = match parse_args(env::args().skip(1)) {
        Ok(c) => c,
        Err(msg) => {
            eprintln!("{msg}");
            return ExitCode::from(2);
        }
    };

    if let Err(err) = run(cfg) {
        eprintln!("champo-ear: {err}");
        return ExitCode::from(1);
    }

    ExitCode::SUCCESS
}
