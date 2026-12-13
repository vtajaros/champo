use champo_ear::ipc::{resolve_socket_path, EarIpcClient};
use champo_ear::vad::{frame_rms, EnergyVad, SegmenterConfig, UtteranceSegmenter};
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

static SHUTDOWN_REQUESTED: AtomicBool = AtomicBool::new(false);
static WAKE_SIGNAL_RECEIVED: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_shutdown_signal(_sig: libc::c_int) {
    SHUTDOWN_REQUESTED.store(true, Ordering::SeqCst);
}

extern "C" fn handle_wake_signal(_sig: libc::c_int) {
    WAKE_SIGNAL_RECEIVED.store(true, Ordering::SeqCst);
}

fn install_signal_handlers() {
    // SAFETY: `handle_shutdown_signal` and `handle_wake_signal` only perform
    // async-signal-safe atomic stores. Omitting `SA_RESTART` allows blocking reads
    // to return `EINTR` promptly on SIGTERM/SIGINT.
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
    }
}

struct EarConfig {
    socket: Option<String>,
    wake_word: String,
    wake_model: Option<PathBuf>,
    vad_threshold: f32,
    silence_ms: u64,
    max_utterance_ms: u64,
    barge_in_threshold: f32,
    trigger_file: Option<PathBuf>,
}

impl Default for EarConfig {
    fn default() -> Self {
        Self {
            socket: None,
            wake_word: "hey_champo".to_string(),
            wake_model: None,
            vad_threshold: 0.015,
            silence_ms: 900,
            max_utterance_ms: 10_000,
            barge_in_threshold: 0.12,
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
       --wake-model <path>          Optional ONNX OpenWakeWord model path\n\
       --vad-threshold <f32>        RMS speech threshold (default: 0.015)\n\
       --silence-ms <u64>           Trailing silence end-of-speech ms (default: 900)\n\
       --max-utterance-ms <u64>     Max utterance duration ms (default: 10000)\n\
       --barge-in-threshold <f32>   RMS threshold to barge-in while SPEAKING (default: 0.12)\n\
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
            "--wake-model" => {
                cfg.wake_model = Some(PathBuf::from(
                    iter.next()
                        .ok_or_else(|| "--wake-model requires a value".to_string())?,
                ));
            }
            "--vad-threshold" => {
                let raw = iter
                    .next()
                    .ok_or_else(|| "--vad-threshold requires a value".to_string())?;
                cfg.vad_threshold = raw
                    .parse::<f32>()
                    .map_err(|_| format!("invalid --vad-threshold: {raw}"))?;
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
                cfg.max_utterance_ms = raw
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --max-utterance-ms: {raw}"))?;
            }
            "--barge-in-threshold" => {
                let raw = iter
                    .next()
                    .ok_or_else(|| "--barge-in-threshold requires a value".to_string())?;
                cfg.barge_in_threshold = raw
                    .parse::<f32>()
                    .map_err(|_| format!("invalid --barge-in-threshold: {raw}"))?;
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

fn spawn_pw_record() -> Result<ChildGuard, String> {
    let child = Command::new("pw-record")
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

fn run(cfg: EarConfig) -> Result<(), String> {
    install_signal_handlers();

    let socket_path = resolve_socket_path(cfg.socket.as_deref());
    eprintln!(
        "champo-ear: starting (socket={}, wake_word={}, vad_threshold={}, silence_ms={})",
        socket_path.display(),
        cfg.wake_word,
        cfg.vad_threshold,
        cfg.silence_ms
    );

    if let Some(model) = &cfg.wake_model {
        eprintln!(
            "champo-ear: wake model hook configured at {} (trigger/signal detector active)",
            model.display()
        );
    }

    let ipc = EarIpcClient::start(socket_path);

    let wake_signal_bridge = Arc::new(AtomicBool::new(false));
    let mut wake_detector = TriggerWakeDetector::new(
        cfg.wake_word.clone(),
        Arc::clone(&wake_signal_bridge),
        cfg.trigger_file.clone(),
        cfg.wake_model.clone(),
    );

    let vad = EnergyVad::new(cfg.vad_threshold);
    let mut segmenter = UtteranceSegmenter::new(
        vad,
        SegmenterConfig {
            sample_rate: SAMPLE_RATE,
            pre_roll_ms: 300,
            silence_ms: cfg.silence_ms,
            max_utterance_ms: cfg.max_utterance_ms,
        },
    );

    let mut raw_buf = [0u8; FRAME_BYTES];
    let mut pcm_frame = [0i16; FRAME_SAMPLES];

    while !SHUTDOWN_REQUESTED.load(Ordering::Relaxed) {
        let mut pw = match spawn_pw_record() {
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

            // Bridge process-level SIGUSR1 flag into the detector's atomic flag.
            if WAKE_SIGNAL_RECEIVED.swap(false, Ordering::SeqCst) {
                wake_signal_bridge.store(true, Ordering::SeqCst);
            }

            decode_s16le_frame(&raw_buf, &mut pcm_frame);

            if !segmenter.is_capturing() {
                segmenter.push_pre_roll(&pcm_frame);

                let rms = frame_rms(&pcm_frame);
                let suppressed = ipc.should_suppress_for_echo(rms, cfg.barge_in_threshold);

                if let Some(hit) = wake_detector.feed(&pcm_frame) {
                    if suppressed {
                        continue;
                    }
                    eprintln!(
                        "champo-ear: wake detected '{}' (confidence={:.2})",
                        hit.wake_word, hit.confidence
                    );
                    if let Err(err) = ipc.send_wake(&hit.wake_word, hit.confidence) {
                        eprintln!("champo-ear: failed to send voice.wake: {err}");
                    }
                    segmenter.begin_capture();
                }
            } else if let Some(utterance) = segmenter.feed(&pcm_frame) {
                let wav_bytes = pcm16_to_wav(&utterance.samples, SAMPLE_RATE);
                eprintln!(
                    "champo-ear: speech ended ({} ms, {} bytes WAV)",
                    utterance.duration_ms,
                    wav_bytes.len()
                );
                if let Err(err) = ipc.send_speech_end(&wav_bytes, utterance.duration_ms) {
                    eprintln!("champo-ear: failed to send voice.speech_end: {err}");
                }
            }
        }

        // `pw` drops here, killing and reaping `pw-record`.
        segmenter.reset();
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
