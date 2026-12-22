//! PipeWire audio capture (`pw-record`) and 16kHz mono s16le WAV encoding.

use crate::tools::runner::which;
use champo_proto::{ChampoError, ErrorCode};
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::AsyncReadExt;
use tokio::process::{Child, Command};
use tokio::sync::Mutex;
use tokio::task::JoinHandle;
use tokio::time::timeout;

pub const DEFAULT_SAMPLE_RATE: u32 = 16_000;
pub const DEFAULT_CHANNELS: u16 = 1;
const MAX_DURATION_SEC: usize = 60;
const MAX_PCM_BYTES: usize = (DEFAULT_SAMPLE_RATE as usize) * (DEFAULT_CHANNELS as usize) * 2 * MAX_DURATION_SEC;

/// Discover the laptop's internal microphone PipeWire/PulseAudio source name.
pub async fn resolve_internal_mic_source() -> Option<String> {
    let pactl = which("pactl")?;
    let output = timeout(
        Duration::from_secs(2),
        Command::new(pactl)
            .args(["list", "sources"])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output(),
    )
    .await
    .ok()?
    .ok()?;
    if !output.status.success() {
        return None;
    }

    let text = String::from_utf8_lossy(&output.stdout);
    let mut candidates: Vec<(String, String)> = Vec::new();
    let mut cur_name: Option<String> = None;
    let mut cur_desc = String::new();
    for raw in text.lines() {
        let line = raw.trim();
        if let Some(rest) = line.strip_prefix("Name:") {
            if let Some(n) = cur_name.take() {
                candidates.push((n, std::mem::take(&mut cur_desc)));
            }
            cur_name = Some(rest.trim().to_string());
        } else if let Some(rest) = line.strip_prefix("Description:") {
            cur_desc = rest.trim().to_string();
        }
    }
    if let Some(n) = cur_name {
        candidates.push((n, cur_desc));
    }

    for (name, desc) in &candidates {
        if name.ends_with(".monitor") {
            continue;
        }
        let low = desc.to_ascii_lowercase();
        if low.contains("internal") || low.contains("built-in") || low.contains("digital microphone") {
            return Some(name.clone());
        }
    }
    for (name, _) in &candidates {
        if !name.ends_with(".monitor")
            && name.contains("alsa_input.")
            && name.to_ascii_lowercase().contains("mic1")
        {
            return Some(name.clone());
        }
    }
    None
}

/// Wrap raw little-endian 16-bit PCM bytes in a standard 44-byte RIFF/WAV header.
pub fn pcm16_to_wav(pcm: &[u8], sample_rate: u32, channels: u16) -> Vec<u8> {
    let data_len = pcm.len() as u32;
    let byte_rate = sample_rate * (channels as u32) * 2;
    let block_align = channels * 2;
    let mut wav = Vec::with_capacity(44 + pcm.len());
    wav.extend_from_slice(b"RIFF");
    wav.extend_from_slice(&(36 + data_len).to_le_bytes());
    wav.extend_from_slice(b"WAVE");
    wav.extend_from_slice(b"fmt ");
    wav.extend_from_slice(&16u32.to_le_bytes());
    wav.extend_from_slice(&1u16.to_le_bytes()); // PCM
    wav.extend_from_slice(&channels.to_le_bytes());
    wav.extend_from_slice(&sample_rate.to_le_bytes());
    wav.extend_from_slice(&byte_rate.to_le_bytes());
    wav.extend_from_slice(&block_align.to_le_bytes());
    wav.extend_from_slice(&16u16.to_le_bytes());
    wav.extend_from_slice(b"data");
    wav.extend_from_slice(&data_len.to_le_bytes());
    wav.extend_from_slice(pcm);
    wav
}

struct ActiveCapture {
    child: Child,
    reader_task: JoinHandle<()>,
    buffer: Arc<Mutex<Vec<u8>>>,
}

pub struct PipeWireRecorder {
    target: String,
    active: Mutex<Option<ActiveCapture>>,
}

impl PipeWireRecorder {
    pub fn new(target: String) -> Self {
        Self {
            target,
            active: Mutex::new(None),
        }
    }

    pub async fn is_recording(&self) -> bool {
        self.active.lock().await.is_some()
    }

    pub async fn start(&self) -> Result<(), ChampoError> {
        let mut guard = self.active.lock().await;
        if guard.is_some() {
            return Err(ChampoError::busy("Microphone capture is already active."));
        }
        let Some(pw_record) = which("pw-record") else {
            return Err(ChampoError::new(
                ErrorCode::NotFound,
                "pw-record binary not found on PATH.",
            ));
        };

        let resolved_target = if self.target == "auto_internal" {
            resolve_internal_mic_source().await
        } else {
            let trimmed = self.target.trim();
            if !trimmed.is_empty() && !trimmed.eq_ignore_ascii_case("default") {
                Some(trimmed.to_string())
            } else {
                None
            }
        };

        let mut cmd = Command::new(pw_record);
        if let Some(ref t) = resolved_target {
            cmd.args(["--target", t]);
        }
        cmd.args([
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
        .kill_on_drop(true);

        let mut child = cmd
            .spawn()
            .map_err(|e| ChampoError::unknown(format!("Failed to start pw-record: {e}")))?;
        let mut stdout = child
            .stdout
            .take()
            .ok_or_else(|| ChampoError::unknown("pw-record did not expose stdout"))?;

        let buffer = Arc::new(Mutex::new(Vec::<u8>::with_capacity(65_536)));
        let buf_bg = Arc::clone(&buffer);
        let reader_task = tokio::spawn(async move {
            let mut chunk = [0u8; 4096];
            loop {
                match stdout.read(&mut chunk).await {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        let mut b = buf_bg.lock().await;
                        let remain = MAX_PCM_BYTES.saturating_sub(b.len());
                        if remain == 0 {
                            break;
                        }
                        b.extend_from_slice(&chunk[..n.min(remain)]);
                    }
                }
            }
        });

        *guard = Some(ActiveCapture {
            child,
            reader_task,
            buffer,
        });
        Ok(())
    }

    pub async fn snapshot_wav(&self) -> Option<Vec<u8>> {
        let guard = self.active.lock().await;
        let active = guard.as_ref()?;
        let pcm = active.buffer.lock().await;
        if pcm.len() < 3200 {
            return None;
        }
        Some(pcm16_to_wav(&pcm, DEFAULT_SAMPLE_RATE, DEFAULT_CHANNELS))
    }

    pub async fn stop(&self) -> Result<Vec<u8>, ChampoError> {
        let mut active = self
            .active
            .lock()
            .await
            .take()
            .ok_or_else(|| ChampoError::invalid_request("No active microphone capture."))?;

        if let Some(pid) = active.child.id() {
            // Graceful SIGTERM so pw-record flushes trailing audio before SIGKILL fallback.
            unsafe {
                libc::kill(pid as libc::pid_t, libc::SIGTERM);
            }
        }
        if timeout(Duration::from_millis(300), active.child.wait())
            .await
            .is_err()
        {
            let _ = active.child.kill().await;
            let _ = active.child.wait().await;
        }
        let _ = timeout(Duration::from_millis(500), &mut active.reader_task).await;

        let pcm = active.buffer.lock().await;
        Ok(pcm16_to_wav(&pcm, DEFAULT_SAMPLE_RATE, DEFAULT_CHANNELS))
    }

    pub async fn cancel(&self) {
        if let Some(mut active) = self.active.lock().await.take() {
            let _ = active.child.kill().await;
            let _ = active.child.wait().await;
            active.reader_task.abort();
        }
    }
}
