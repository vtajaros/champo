//! Native Rust Kokoro ONNX TTS (`ort` dynamically loading `/usr/lib/libonnxruntime.so`
//! + `espeak-ng` IPA phonemizer + `voices-v1.0.bin`) with Piper subprocess fallback.

use crate::tools::runner::{home_dir, run_exec, which};
use champo_proto::ChampoError;
use ort::environment::Environment;
use ort::session::Session;
use ort::value::Tensor;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};
use tokio::io::AsyncWriteExt;
use tokio::process::{Child, Command};
use tokio::sync::Mutex;
use tokio::task::JoinHandle;
use tracing::{info, warn};

pub const KOKORO_SAMPLE_RATE: u32 = 24_000;
const PIPER_DEFAULT_SAMPLE_RATE: u32 = 22_050;
const STYLE_DIM: usize = 256;
const MAX_PHONEME_TOKENS: usize = 508;

/// Exact 114-entry Kokoro v1.0 IPA phoneme vocabulary table.
fn kokoro_vocab_id(ch: char) -> Option<i64> {
    let id = match ch {
        ';' => 1,
        ':' => 2,
        ',' => 3,
        '.' => 4,
        '!' => 5,
        '?' => 6,
        '—' => 9,
        '…' => 10,
        '"' => 11,
        '(' => 12,
        ')' => 13,
        '“' => 14,
        '”' => 15,
        ' ' => 16,
        '\u{0303}' => 17,
        'ʣ' => 18,
        'ʥ' => 19,
        'ʦ' => 20,
        'ʨ' => 21,
        'ᵝ' => 22,
        'ꭧ' => 23,
        'A' => 24,
        'I' => 25,
        'O' => 31,
        'Q' => 33,
        'S' => 35,
        'T' => 36,
        'W' => 39,
        'Y' => 41,
        'ᵊ' => 42,
        'a' => 43,
        'b' => 44,
        'c' => 45,
        'd' => 46,
        'e' => 47,
        'f' => 48,
        'h' => 50,
        'i' => 51,
        'j' => 52,
        'k' => 53,
        'l' => 54,
        'm' => 55,
        'n' => 56,
        'o' => 57,
        'p' => 58,
        'q' => 59,
        'r' => 60,
        's' => 61,
        't' => 62,
        'u' => 63,
        'v' => 64,
        'w' => 65,
        'x' => 66,
        'y' => 67,
        'z' => 68,
        'ɑ' => 69,
        'ɐ' => 70,
        'ɒ' => 71,
        'æ' => 72,
        'β' => 75,
        'ɔ' => 76,
        'ɕ' => 77,
        'ç' => 78,
        'ɖ' => 80,
        'ð' => 81,
        'ʤ' => 82,
        'ə' => 83,
        'ɚ' => 85,
        'ɛ' => 86,
        'ɜ' => 87,
        'ɟ' => 90,
        'ɡ' => 92,
        'ɥ' => 99,
        'ɨ' => 101,
        'ɪ' => 102,
        'ʝ' => 103,
        'ɯ' => 110,
        'ɰ' => 111,
        'ŋ' => 112,
        'ɳ' => 113,
        'ɲ' => 114,
        'ɴ' => 115,
        'ø' => 116,
        'ɸ' => 118,
        'θ' => 119,
        'œ' => 120,
        'ɹ' => 123,
        'ɾ' => 125,
        'ɻ' => 126,
        'ʁ' => 128,
        'ɽ' => 129,
        'ʂ' => 130,
        'ʃ' => 131,
        'ʈ' => 132,
        'ʧ' => 133,
        'ʊ' => 135,
        'ʋ' => 136,
        'ʌ' => 138,
        'ɣ' => 139,
        'ɤ' => 140,
        'χ' => 142,
        'ʎ' => 143,
        'ʒ' => 147,
        'ʔ' => 148,
        'ˈ' => 156,
        'ˌ' => 157,
        'ː' => 158,
        'ʰ' => 162,
        'ʲ' => 164,
        '↓' => 169,
        '→' => 171,
        '↗' => 172,
        '↘' => 173,
        'ᵻ' => 177,
        _ => return None,
    };
    Some(id)
}

/// Extract an uncompressed (method=0 Store) member from a `.npz` / `.bin` ZIP archive.
fn extract_stored_zip_member(zip_bytes: &[u8], target_name: &str) -> Result<Vec<u8>, String> {
    // Locate End of Central Directory (EOCD) signature 0x06054b50
    let eocd_pos = zip_bytes
        .windows(4)
        .rposition(|w| w == [0x50, 0x4b, 0x05, 0x06])
        .ok_or_else(|| "Invalid voices-v1.0.bin: missing ZIP EOCD".to_string())?;
    if eocd_pos + 22 > zip_bytes.len() {
        return Err("Truncated ZIP EOCD".to_string());
    }
    let cd_offset = u32::from_le_bytes(zip_bytes[eocd_pos + 16..eocd_pos + 20].try_into().unwrap()) as usize;
    let cd_entries = u16::from_le_bytes(zip_bytes[eocd_pos + 10..eocd_pos + 12].try_into().unwrap()) as usize;

    let mut cursor = cd_offset;
    for _ in 0..cd_entries {
        if cursor + 46 > zip_bytes.len() || zip_bytes[cursor..cursor + 4] != [0x50, 0x4b, 0x01, 0x02] {
            break;
        }
        let method = u16::from_le_bytes(zip_bytes[cursor + 10..cursor + 12].try_into().unwrap());
        let uncomp_size = u32::from_le_bytes(zip_bytes[cursor + 24..cursor + 28].try_into().unwrap()) as usize;
        let name_len = u16::from_le_bytes(zip_bytes[cursor + 28..cursor + 30].try_into().unwrap()) as usize;
        let extra_len = u16::from_le_bytes(zip_bytes[cursor + 30..cursor + 32].try_into().unwrap()) as usize;
        let comment_len = u16::from_le_bytes(zip_bytes[cursor + 32..cursor + 34].try_into().unwrap()) as usize;
        let local_offset = u32::from_le_bytes(zip_bytes[cursor + 42..cursor + 46].try_into().unwrap()) as usize;

        let name_start = cursor + 46;
        let name_end = name_start + name_len;
        if name_end <= zip_bytes.len() {
            let name = std::str::from_utf8(&zip_bytes[name_start..name_end]).unwrap_or("");
            if name == target_name {
                if method != 0 {
                    return Err(format!("Unsupported ZIP compression method {method} for {target_name}"));
                }
                if local_offset + 30 > zip_bytes.len() {
                    return Err("Truncated ZIP local header".to_string());
                }
                let l_name_len = u16::from_le_bytes(zip_bytes[local_offset + 26..local_offset + 28].try_into().unwrap()) as usize;
                let l_extra_len = u16::from_le_bytes(zip_bytes[local_offset + 28..local_offset + 30].try_into().unwrap()) as usize;
                let data_start = local_offset + 30 + l_name_len + l_extra_len;
                let data_end = data_start + uncomp_size;
                if data_end > zip_bytes.len() {
                    return Err("Truncated ZIP entry payload".to_string());
                }
                return Ok(zip_bytes[data_start..data_end].to_vec());
            }
        }
        cursor = name_end + extra_len + comment_len;
    }
    Err(format!("Voice '{target_name}' not found in voices-v1.0.bin"))
}

/// Parse a `<f4` NumPy `.npy` buffer into raw `f32` values.
fn parse_npy_f32(npy: &[u8]) -> Result<Vec<f32>, String> {
    if npy.len() < 10 || &npy[..6] != b"\x93NUMPY" {
        return Err("Invalid .npy magic header".to_string());
    }
    let major = npy[6];
    let (hdr_len, payload_start) = if major == 1 {
        let len = u16::from_le_bytes([npy[8], npy[9]]) as usize;
        (len, 10 + len)
    } else {
        if npy.len() < 12 {
            return Err("Truncated .npy v2 header".to_string());
        }
        let len = u32::from_le_bytes(npy[8..12].try_into().unwrap()) as usize;
        (len, 12 + len)
    };
    if payload_start > npy.len() || hdr_len == 0 {
        return Err("Truncated .npy payload".to_string());
    }
    let payload = &npy[payload_start..];
    let mut out = Vec::with_capacity(payload.len() / 4);
    for chunk in payload.as_chunks::<4>().0 {
        out.push(f32::from_le_bytes(*chunk));
    }
    Ok(out)
}

fn ort_dylib_path() -> PathBuf {
    std::env::var("ORT_DYLIB_PATH")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/usr/lib/libonnxruntime.so"))
}

fn get_ort_env() -> Result<&'static Environment, String> {
    static ENV: OnceLock<Result<Environment, String>> = OnceLock::new();
    let res = ENV.get_or_init(|| {
        let dylib = ort_dylib_path();
        let builder = ort::init_from(&dylib)
            .map_err(|e| format!("failed to load {}: {e}", dylib.display()))?;
        builder
            .with_name("champo-kokoro")
            .build()
            .map_err(|e| format!("failed to build ort Environment: {e}"))
    });
    res.as_ref().map_err(Clone::clone)
}

fn discover_kokoro_files(kokoro_dir: &Path) -> Option<(PathBuf, PathBuf)> {
    if !kokoro_dir.is_dir() {
        return None;
    }
    let voices = kokoro_dir.join("voices-v1.0.bin");
    if !voices.is_file() {
        return None;
    }
    for name in ["kokoro-v1.0.int8.onnx", "kokoro-v1.0.onnx"] {
        let cand = kokoro_dir.join(name);
        if cand.is_file() {
            return Some((cand, voices));
        }
    }
    None
}

fn discover_piper_model(voices_dir: &Path, configured: Option<&Path>) -> Option<PathBuf> {
    if let Some(p) = configured {
        if p.is_file() {
            return Some(p.to_path_buf());
        }
    }
    let entries = fs::read_dir(voices_dir).ok()?;
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_file() && p.extension().and_then(|e| e.to_str()) == Some("onnx") {
            return Some(p);
        }
    }
    None
}

fn read_piper_sample_rate(model_path: &Path) -> u32 {
    let json_path = PathBuf::from(format!("{}.json", model_path.display()));
    fs::read_to_string(json_path)
        .ok()
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
        .and_then(|v| v.pointer("/audio/sample_rate").and_then(|x| x.as_u64()))
        .map(|n| n as u32)
        .unwrap_or(PIPER_DEFAULT_SAMPLE_RATE)
}

struct LoadedKokoro {
    session: Session,
    style_table: Vec<f32>,
    last_used: Instant,
}

pub struct TtsEngine {
    kokoro_dir: PathBuf,
    kokoro_voice: String,
    kokoro_speed: f32,
    piper_model_path: Option<PathBuf>,
    idle_unload: Duration,
    kokoro: Arc<std::sync::Mutex<Option<LoadedKokoro>>>,
    unload_task: Mutex<Option<JoinHandle<()>>>,
    next_player_id: std::sync::atomic::AtomicU64,
    active_player: Mutex<Option<(u64, Child)>>,
}

impl TtsEngine {
    pub fn new(
        kokoro_voice: String,
        kokoro_speed: f64,
        piper_model_path: Option<PathBuf>,
        idle_unload_sec: u64,
    ) -> Self {
        let kokoro_dir = home_dir().join(".local/share/champo/voices/kokoro");
        Self {
            kokoro_dir,
            kokoro_voice,
            kokoro_speed: kokoro_speed.clamp(0.5, 2.0) as f32,
            piper_model_path,
            idle_unload: Duration::from_secs(idle_unload_sec),
            kokoro: Arc::new(std::sync::Mutex::new(None)),
            unload_task: Mutex::new(None),
            next_player_id: std::sync::atomic::AtomicU64::new(0),
            active_player: Mutex::new(None),
        }
    }

    pub fn kokoro_available(&self) -> bool {
        discover_kokoro_files(&self.kokoro_dir).is_some()
            && which("espeak-ng").is_some()
            && which("pw-play").is_some()
            && ort_dylib_path().exists()
    }

    pub fn piper_available(&self) -> bool {
        let voices_dir = home_dir().join(".local/share/champo/voices");
        (which("piper").is_some() || which("piper-tts").is_some())
            && which("pw-play").is_some()
            && discover_piper_model(&voices_dir, self.piper_model_path.as_deref()).is_some()
    }

    pub fn is_available(&self) -> bool {
        self.kokoro_available() || self.piper_available()
    }

    async fn phonemize_espeak(text: &str) -> Result<String, ChampoError> {
        let res = run_exec(
            &["espeak-ng", "-q", "--ipa=3", "-v", "en-us", "--stdin"],
            Some(text.as_bytes()),
            5.0,
        )
            .await
            .map_err(|e| ChampoError::unknown(format!("espeak-ng failed: {e}")))?;
        if res.returncode != 0 {
            return Err(ChampoError::unknown(format!(
                "espeak-ng exited {}: {}",
                res.returncode,
                res.stderr.trim()
            )));
        }
        // Strip zero-width joiners and collapse multiline IPA sentences cleanly
        let joined: Vec<&str> = res
            .stdout
            .lines()
            .map(|l| l.trim())
            .filter(|l| !l.is_empty())
            .collect();
        Ok(joined.join(", ").replace('\u{200d}', ""))
    }

    async fn schedule_idle_unload(&self) {
        if self.idle_unload.is_zero() {
            return;
        }
        let mut guard = self.unload_task.lock().await;
        if let Some(h) = guard.take() {
            h.abort();
        }
        let kokoro_arc = Arc::clone(&self.kokoro);
        let dur = self.idle_unload;
        *guard = Some(tokio::spawn(async move {
            tokio::time::sleep(dur).await;
            let _ = tokio::task::spawn_blocking(move || {
                let mut k = kokoro_arc.lock().unwrap_or_else(|e| e.into_inner());
                if let Some(loaded) = k.as_ref() {
                    if loaded.last_used.elapsed() >= dur {
                        *k = None;
                        // SAFETY: glibc malloc_trim(0) safely returns freed heap pages to OS.
                        unsafe {
                            libc::malloc_trim(0);
                        }
                        info!("Unloaded idle Kokoro ONNX session to free RAM.");
                    }
                }
            })
            .await;
        }));
    }

    /// Synthesize text to raw 24kHz mono s16le PCM bytes using native Rust Kokoro ONNX.
    pub async fn synthesize_kokoro_pcm(&self, text: &str) -> Result<Vec<u8>, ChampoError> {
        let cleaned = text.trim();
        if cleaned.is_empty() {
            return Ok(Vec::new());
        }
        let ipa = Self::phonemize_espeak(cleaned).await?;
        let mut token_ids: Vec<i64> = ipa.chars().filter_map(kokoro_vocab_id).collect();
        if token_ids.is_empty() {
            return Ok(Vec::new());
        }
        if token_ids.len() > MAX_PHONEME_TOKENS {
            token_ids.truncate(MAX_PHONEME_TOKENS);
        }

        let (model_path, voices_path) = discover_kokoro_files(&self.kokoro_dir)
            .ok_or_else(|| ChampoError::not_found("Kokoro ONNX model files not found."))?;
        let voice_name = self.kokoro_voice.clone();
        let speed = self.kokoro_speed;
        let kokoro_arc = Arc::clone(&self.kokoro);

        let pcm_res = tokio::task::spawn_blocking(move || -> Result<Vec<u8>, String> {
            let env = get_ort_env()?;
            let mut guard = kokoro_arc.lock().unwrap_or_else(|e| e.into_inner());
            if guard.is_none() {
                let session = Session::builder(env)
                    .map_err(|e| format!("ort session builder error: {e}"))?
                    .with_intra_threads(4)
                    .map_err(|e| format!("ort thread config error: {e}"))?
                    .commit_from_file(&model_path)
                    .map_err(|e| format!("failed to load Kokoro ONNX: {e}"))?;

                let zip_bytes = fs::read(&voices_path)
                    .map_err(|e| format!("failed reading voices-v1.0.bin: {e}"))?;
                let member = format!("{voice_name}.npy");
                let npy_bytes = extract_stored_zip_member(&zip_bytes, &member)?;
                let style_table = parse_npy_f32(&npy_bytes)?;
                if style_table.len() < STYLE_DIM {
                    return Err("Kokoro voice style tensor too short".to_string());
                }
                *guard = Some(LoadedKokoro {
                    session,
                    style_table,
                    last_used: Instant::now(),
                });
            }

            let loaded = guard.as_mut().unwrap();
            loaded.last_used = Instant::now();

            let num_tokens = token_ids.len();
            let mut padded = Vec::with_capacity(num_tokens + 2);
            padded.push(0i64);
            padded.extend_from_slice(&token_ids);
            padded.push(0i64);

            let max_rows = loaded.style_table.len() / STYLE_DIM;
            let row_idx = num_tokens.min(max_rows.saturating_sub(1));
            let style_slice = loaded.style_table[row_idx * STYLE_DIM..(row_idx + 1) * STYLE_DIM].to_vec();

            let tokens_tensor = Tensor::<i64>::from_array(([1usize, padded.len()], padded))
                .map_err(|e| format!("tokens tensor error: {e}"))?;
            let style_tensor = Tensor::<f32>::from_array(([1usize, STYLE_DIM], style_slice))
                .map_err(|e| format!("style tensor error: {e}"))?;
            let speed_tensor = Tensor::<f32>::from_array(([1usize], vec![speed]))
                .map_err(|e| format!("speed tensor error: {e}"))?;

            let outputs = loaded
                .session
                .run(ort::inputs![
                    "tokens" => tokens_tensor,
                    "style" => style_tensor,
                    "speed" => speed_tensor,
                ])
                .map_err(|e| format!("Kokoro ONNX inference failed: {e}"))?;

            let (_shape, audio_f32) = outputs[0]
                .try_extract_tensor::<f32>()
                .map_err(|e| format!("failed extracting Kokoro audio tensor: {e}"))?;

            let mut pcm_bytes = Vec::with_capacity(audio_f32.len() * 2);
            for &s in audio_f32 {
                let sample = (s.clamp(-1.0, 1.0) * 32767.0) as i16;
                pcm_bytes.extend_from_slice(&sample.to_le_bytes());
            }
            Ok(pcm_bytes)
        })
        .await
        .map_err(|e| ChampoError::unknown(format!("Kokoro task join error: {e}")))?
        .map_err(ChampoError::unknown);

        if self.kokoro.lock().unwrap_or_else(|e| e.into_inner()).is_some() {
            self.schedule_idle_unload().await;
        }
        pcm_res
    }
}

/// Pre-synthesized s16le mono PCM audio ready for gapless streaming playback.
#[derive(Debug, Clone)]
pub struct SynthesizedChunk {
    pub pcm: Vec<u8>,
    pub sample_rate: u32,
    pub duration_ms: u64,
}

/// Persistent `pw-play` stream keeping a single PipeWire playback node alive
/// across all sentences of a spoken reply for zero-gap transitions.
pub struct PersistentPcmPlayer {
    engine: Arc<TtsEngine>,
    play_id: u64,
    sample_rate: u32,
    stdin: Option<tokio::process::ChildStdin>,
    stream_origin: Instant,
    written_ms: f64,
}

const STREAM_LEAD_BUFFER_MS: f64 = 100.0;

impl PersistentPcmPlayer {
    pub fn new(engine: Arc<TtsEngine>) -> Self {
        Self {
            engine,
            play_id: 0,
            sample_rate: 0,
            stdin: None,
            stream_origin: Instant::now(),
            written_ms: 0.0,
        }
    }

    async fn ensure_rate(&mut self, sample_rate: u32) -> Result<(), ChampoError> {
        if self.stdin.is_some()
            && self.sample_rate == sample_rate
            && self.engine.is_player_active(self.play_id).await
        {
            return Ok(());
        }
        self.finish().await;

        let Some(pw_play) = which("pw-play") else {
            return Err(ChampoError::not_found("pw-play not found on PATH."));
        };
        let mut child = Command::new(pw_play)
            .args([
                "--raw",
                "--rate",
                &sample_rate.to_string(),
                "--channels",
                "1",
                "--format",
                "s16",
                "-",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .map_err(|e| ChampoError::unknown(format!("Failed to start pw-play: {e}")))?;

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| ChampoError::unknown("pw-play stdin missing"))?;

        let play_id = self
            .engine
            .next_player_id
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst)
            + 1;
        {
            let mut guard = self.engine.active_player.lock().await;
            if let Some((_, mut prev)) = guard.replace((play_id, child)) {
                let _ = prev.kill().await;
                let _ = prev.wait().await;
            }
        }

        self.play_id = play_id;
        self.sample_rate = sample_rate;
        self.stdin = Some(stdin);
        self.stream_origin = Instant::now();
        self.written_ms = 0.0;
        Ok(())
    }

    /// Rebase the pacing clock if synthesis stalled longer than the buffered audio.
    fn sync_clock_if_underran(&mut self) {
        let elapsed_ms = self.stream_origin.elapsed().as_secs_f64() * 1000.0;
        if elapsed_ms > self.written_ms {
            self.stream_origin = Instant::now();
            self.written_ms = 0.0;
        }
    }

    /// Write raw PCM bytes into the persistent `pw-play` stream in paced 40ms frames.
    pub async fn write_pcm<FCancel, FLevel, FutLevel>(
        &mut self,
        pcm: &[u8],
        sample_rate: u32,
        is_cancelled: &FCancel,
        on_level: &FLevel,
    ) -> Result<(), ChampoError>
    where
        FCancel: Fn() -> bool,
        FLevel: Fn(f32) -> FutLevel,
        FutLevel: std::future::Future<Output = ()>,
    {
        if pcm.is_empty() || is_cancelled() {
            return Ok(());
        }
        self.ensure_rate(sample_rate).await?;
        self.sync_clock_if_underran();

        let bytes_per_ms = (sample_rate as f64) * 2.0 / 1000.0;
        let frame_bytes = (((sample_rate as usize) * 2 * 40 / 1000).max(960)) & !1;
        let play_id = self.play_id;

        for chunk in pcm.chunks(frame_bytes) {
            if is_cancelled() || !self.engine.is_player_active(play_id).await {
                break;
            }
            let rms = compute_pcm16_rms(chunk);
            on_level(rms).await;
            let Some(ref mut stdin) = self.stdin else {
                break;
            };
            if stdin.write_all(chunk).await.is_err() {
                self.stdin = None;
                break;
            }
            self.written_ms += (chunk.len() as f64) / bytes_per_ms;

            // Keep PipeWire ~100ms ahead of real time so audio never underruns while
            // karaoke transitions and level meters stay tightly locked to speakers.
            let pace_target_ms = (self.written_ms - STREAM_LEAD_BUFFER_MS).max(0.0);
            let target = self.stream_origin + Duration::from_secs_f64(pace_target_ms / 1000.0);
            let now = Instant::now();
            if target > now {
                tokio::time::sleep(target - now).await;
            }
        }
        Ok(())
    }

    /// Inject a controlled, sample-accurate breath pause directly into the active stream.
    pub async fn write_silence_ms<FCancel>(
        &mut self,
        ms: u64,
        is_cancelled: &FCancel,
    ) -> Result<(), ChampoError>
    where
        FCancel: Fn() -> bool,
    {
        if ms == 0 || self.stdin.is_none() || self.sample_rate == 0 || is_cancelled() {
            return Ok(());
        }
        let sr = self.sample_rate;
        let total_bytes = (((sr as usize) * 2 * (ms as usize)) / 1000) & !1;
        if total_bytes == 0 {
            return Ok(());
        }
        let silence = vec![0u8; total_bytes];
        self.write_pcm(&silence, sr, is_cancelled, &|_| async {})
            .await
    }

    /// Close stdin and wait for the final buffered ~100ms to drain cleanly.
    pub async fn finish(&mut self) {
        self.stdin = None;
        let play_id = self.play_id;
        if play_id == 0 {
            return;
        }
        let child_opt = {
            let mut guard = self.engine.active_player.lock().await;
            if guard.as_ref().is_some_and(|(id, _)| *id == play_id) {
                guard.take().map(|(_, c)| c)
            } else {
                None
            }
        };
        if let Some(mut c) = child_opt {
            let _ = c.wait().await;
        }
    }
}

impl TtsEngine {
    async fn is_player_active(&self, play_id: u64) -> bool {
        self.active_player
            .lock()
            .await
            .as_ref()
            .is_some_and(|(id, _)| *id == play_id)
    }

    async fn synthesize_piper_pcm(&self, text: &str) -> Result<(Vec<u8>, u32), ChampoError> {
        let piper = which("piper")
            .or_else(|| which("piper-tts"))
            .ok_or_else(|| ChampoError::not_found("piper binary not found"))?;
        let voices_dir = home_dir().join(".local/share/champo/voices");
        let model = discover_piper_model(&voices_dir, self.piper_model_path.as_deref())
            .ok_or_else(|| ChampoError::not_found("Piper ONNX model not found"))?;
        let sr = read_piper_sample_rate(&model);

        let mut child = Command::new(piper)
            .args(["--model", &model.to_string_lossy(), "--output-raw"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .map_err(|e| ChampoError::unknown(format!("Failed to spawn piper: {e}")))?;

        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(text.as_bytes()).await;
            drop(stdin);
        }
        let out = tokio::time::timeout(Duration::from_secs(30), child.wait_with_output())
            .await
            .map_err(|_| ChampoError::unknown("Piper synthesis timed out"))?
            .map_err(|e| ChampoError::unknown(format!("Piper wait failed: {e}")))?;
        if !out.status.success() {
            return Err(ChampoError::unknown("Piper synthesis failed"));
        }
        Ok((out.stdout, sr))
    }

    /// Synthesize a single cleaned sentence to silence-trimmed PCM without playing it,
    /// enabling lookahead synthesis while the previous sentence is streaming to speakers.
    pub async fn synthesize_pcm(&self, text: &str) -> Result<SynthesizedChunk, ChampoError> {
        let (raw_pcm, sample_rate) = if self.kokoro_available() {
            match self.synthesize_kokoro_pcm(text).await {
                Ok(pcm) => (pcm, KOKORO_SAMPLE_RATE),
                Err(err) => {
                    warn!(error = %err, "Kokoro TTS failed; falling back to Piper");
                    self.synthesize_piper_pcm(text).await?
                }
            }
        } else {
            self.synthesize_piper_pcm(text).await?
        };

        let trimmed = trim_pcm16_silence(&raw_pcm, sample_rate).to_vec();
        let duration_ms = pcm16_duration_ms(trimmed.len(), sample_rate);
        Ok(SynthesizedChunk {
            pcm: trimmed,
            sample_rate,
            duration_ms,
        })
    }

    /// Speak a single cleaned sentence via Kokoro primary with Piper fallback.
    /// Drops synthesized PCM without spawning `pw-play` if `is_cancelled()` became true during synthesis.
    /// Invokes `on_start(duration_ms)` right as synthesized PCM playback begins.
    pub async fn speak_sentence<FCancel, FStart, FutStart, FLevel, FutLevel>(
        self: &Arc<Self>,
        text: &str,
        is_cancelled: FCancel,
        on_start: FStart,
        on_level: FLevel,
    ) -> Result<(), ChampoError>
    where
        FCancel: Fn() -> bool,
        FStart: FnOnce(u64) -> FutStart,
        FutStart: std::future::Future<Output = ()>,
        FLevel: Fn(f32) -> FutLevel,
        FutLevel: std::future::Future<Output = ()>,
    {
        if is_cancelled() {
            return Ok(());
        }
        let chunk = self.synthesize_pcm(text).await?;
        if is_cancelled() || chunk.pcm.is_empty() {
            return Ok(());
        }
        on_start(chunk.duration_ms).await;
        let mut player = PersistentPcmPlayer::new(Arc::clone(self));
        player
            .write_pcm(&chunk.pcm, chunk.sample_rate, &is_cancelled, &on_level)
            .await?;
        on_level(0.0).await;
        player.finish().await;
        Ok(())
    }

    pub async fn stop(&self) {
        if let Some((_, mut child)) = self.active_player.lock().await.take() {
            let _ = child.kill().await;
            let _ = child.wait().await;
        }
    }
}

/// Trim excessive leading/trailing near-silence from synthesized s16le PCM while
/// preserving small 20ms/25ms safety margins so consonants and tails are never clipped.
pub fn trim_pcm16_silence(pcm: &[u8], sample_rate: u32) -> &[u8] {
    if pcm.len() < 4 || sample_rate == 0 {
        return pcm;
    }
    let aligned_len = pcm.len() & !1;
    let pcm = &pcm[..aligned_len];
    let win_bytes = (((sample_rate as usize) * 2 / 100) & !1).max(2); // 10ms window
    let n_wins = pcm.len() / win_bytes;
    if n_wins < 4 {
        return pcm;
    }
    const PEAK_THRESH: i32 = 200; // ~ -44 dBFS (above Kokoro padding noise, below quiet fricatives)

    let mut first_active: Option<usize> = None;
    let mut last_active: Option<usize> = None;
    for w in 0..n_wins {
        let slice = &pcm[w * win_bytes..(w + 1) * win_bytes];
        let mut peak = 0i32;
        for pair in slice.as_chunks::<2>().0 {
            let v = (i16::from_le_bytes(*pair) as i32).abs();
            if v > peak {
                peak = v;
            }
        }
        if peak >= PEAK_THRESH {
            if first_active.is_none() {
                first_active = Some(w);
            }
            last_active = Some(w);
        }
    }

    match (first_active, last_active) {
        (Some(first), Some(last)) => {
            let start_w = first.saturating_sub(2); // 20ms lead margin
            let end_w = (last + 3).min(n_wins); // 25–30ms tail margin
            let start_b = start_w * win_bytes;
            let end_b = (end_w * win_bytes).min(pcm.len());
            &pcm[start_b..end_b]
        }
        _ => &[],
    }
}

fn pcm16_duration_ms(pcm_bytes: usize, sample_rate: u32) -> u64 {
    if pcm_bytes == 0 || sample_rate == 0 {
        return 0;
    }
    ((pcm_bytes as u64) * 1000) / ((sample_rate as u64) * 2)
}

fn compute_pcm16_rms(pcm: &[u8]) -> f32 {
    if pcm.len() < 2 {
        return 0.0;
    }
    let mut sum_sq = 0.0f64;
    let mut count = 0usize;
    for pair in pcm.as_chunks::<2>().0 {
        let s = i16::from_le_bytes(*pair) as f64 / 32768.0;
        sum_sq += s * s;
        count += 1;
    }
    if count == 0 {
        return 0.0;
    }
    ((sum_sq / count as f64).sqrt() * 3.2).clamp(0.0, 1.0) as f32
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn kokoro_synthesizes_real_pcm_when_local_model_present() {
        let engine = TtsEngine::new("am_puck".into(), 1.05, None, 0);
        if !engine.kokoro_available() {
            return;
        }
        let pcm = engine
            .synthesize_kokoro_pcm("Good morning, sir. All systems are online and ready.")
            .await
            .unwrap();
        assert!(pcm.len() > 20_000, "expected substantial 24kHz PCM audio, got {} bytes", pcm.len());
        let trimmed = trim_pcm16_silence(&pcm, KOKORO_SAMPLE_RATE);
        assert!(trimmed.len() <= pcm.len() && !trimmed.is_empty());
    }

    #[test]
    fn trim_pcm16_silence_removes_outer_padding_and_keeps_margin() {
        // 200ms silence + 100ms tone + 200ms silence at 24kHz mono s16le (48 bytes/ms)
        let sr = KOKORO_SAMPLE_RATE;
        let bytes_per_ms = (sr as usize) * 2 / 1000;
        let mut pcm = vec![0u8; 500 * bytes_per_ms];
        for i in (200 * 24)..(300 * 24) {
            let sample: i16 = 4000;
            let b = sample.to_le_bytes();
            pcm[i * 2] = b[0];
            pcm[i * 2 + 1] = b[1];
        }
        let trimmed = trim_pcm16_silence(&pcm, sr);
        // Should trim most of the 400ms dead silence while retaining ~145–150ms (100ms tone + 20ms lead + 25–30ms tail).
        assert!(
            trimmed.len() >= 130 * bytes_per_ms && trimmed.len() <= 165 * bytes_per_ms,
            "unexpected trimmed len: {} ms",
            trimmed.len() / bytes_per_ms
        );

        let all_silent = vec![0u8; 200 * bytes_per_ms];
        assert!(trim_pcm16_silence(&all_silent, sr).is_empty());
    }
}
