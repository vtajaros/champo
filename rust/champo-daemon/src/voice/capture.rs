//! PipeWire audio capture (`pw-record`), 16kHz mono s16le WAV encoding, and
//! 300–3400 Hz FFT speech-band adaptive VAD for fan-noise-resistant PTT auto-stop.

use crate::tools::runner::which;
use champo_audio::{AdaptiveSpeechVad, VadThresholds, N_FFT};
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
const MAX_PCM_BYTES: usize =
    (DEFAULT_SAMPLE_RATE as usize) * (DEFAULT_CHANNELS as usize) * 2 * MAX_DURATION_SEC;

const FRAME_MS: u64 = 32;
const PTT_BRIEF_PAUSE_MS: u64 = 640;
const PTT_HARD_SILENCE_MS: u64 = 1600;
const PTT_NO_SPEECH_TIMEOUT_MS: u64 = 7500;
const PTT_MIN_SPEECH_MS: u64 = 128;
const PTT_PARTIAL_INTERVAL_MS: u64 = 1150;

/// Pause / speech-progress events emitted by the FFT adaptive VAD during PTT capture.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PttPauseEvent {
    /// Active speech has progressed ~1.15s since the last partial snapshot — emit live transcript.
    SpeechProgress,
    /// Speaker paused for ~640ms after talking — good moment for a semantic/trigger check.
    BriefPause,
    /// Hard trailing silence (~1.6s after speech) or no-speech timeout (~7.5s) — finalize now.
    HardStop,
}

/// Frame-accumulating PTT end-of-speech tracker with two-stage pause detection.
struct PttVadTracker {
    vad: AdaptiveSpeechVad,
    pending_odd_byte: Option<u8>,
    pending_samples: Vec<i16>,
    elapsed_ms: u64,
    no_speech_timeout_ms: u64,
    speech_ms: u64,
    heard_speech: bool,
    trailing_silence_ms: u64,
    since_last_partial_ms: u64,
    brief_pause_emitted_for_burst: bool,
}

impl PttVadTracker {
    fn new(no_speech_timeout_ms: u64) -> Self {
        Self {
            vad: AdaptiveSpeechVad::new(VadThresholds::DAEMON_PTT),
            pending_odd_byte: None,
            pending_samples: Vec::with_capacity(N_FFT * 2),
            elapsed_ms: 0,
            no_speech_timeout_ms,
            speech_ms: 0,
            heard_speech: false,
            trailing_silence_ms: 0,
            since_last_partial_ms: 0,
            brief_pause_emitted_for_burst: false,
        }
    }

    fn feed(&mut self, pcm_bytes: &[u8]) -> Vec<PttPauseEvent> {
        let mut slice = pcm_bytes;
        if let Some(prev) = self.pending_odd_byte.take() {
            if let Some((&first, rest)) = slice.split_first() {
                self.pending_samples.push(i16::from_le_bytes([prev, first]));
                slice = rest;
            } else {
                self.pending_odd_byte = Some(prev);
                return Vec::new();
            }
        }
        let (pairs, rem) = slice.as_chunks::<2>();
        for pair in pairs {
            self.pending_samples.push(i16::from_le_bytes(*pair));
        }
        if let Some(&last) = rem.first() {
            self.pending_odd_byte = Some(last);
        }

        let mut emitted = Vec::new();
        while self.pending_samples.len() >= N_FFT {
            let mut frame = [0i16; N_FFT];
            frame.copy_from_slice(&self.pending_samples[..N_FFT]);
            self.pending_samples.drain(..N_FFT);

            self.elapsed_ms += FRAME_MS;
            let speaking = self.vad.is_speech(&frame);

            if !self.heard_speech {
                if speaking {
                    self.speech_ms += FRAME_MS;
                    if self.speech_ms >= PTT_MIN_SPEECH_MS {
                        self.heard_speech = true;
                        self.trailing_silence_ms = 0;
                        self.since_last_partial_ms = self.speech_ms;
                        self.brief_pause_emitted_for_burst = false;
                    }
                } else {
                    self.speech_ms = self.speech_ms.saturating_sub(FRAME_MS / 2);
                }
                if self.elapsed_ms >= self.no_speech_timeout_ms {
                    emitted.push(PttPauseEvent::HardStop);
                    return emitted;
                }
            } else if speaking {
                self.trailing_silence_ms = 0;
                self.brief_pause_emitted_for_burst = false;
                self.since_last_partial_ms += FRAME_MS;
                if self.since_last_partial_ms >= PTT_PARTIAL_INTERVAL_MS {
                    self.since_last_partial_ms = 0;
                    emitted.push(PttPauseEvent::SpeechProgress);
                }
            } else {
                self.trailing_silence_ms += FRAME_MS;
                self.since_last_partial_ms += FRAME_MS;
                if self.trailing_silence_ms >= PTT_HARD_SILENCE_MS {
                    emitted.push(PttPauseEvent::HardStop);
                    return emitted;
                }
                if self.trailing_silence_ms >= PTT_BRIEF_PAUSE_MS
                    && !self.brief_pause_emitted_for_burst
                {
                    self.brief_pause_emitted_for_burst = true;
                    self.since_last_partial_ms = 0;
                    emitted.push(PttPauseEvent::BriefPause);
                }
            }
        }
        emitted
    }
}

/// Discover the laptop's internal microphone PipeWire/PulseAudio source name.
pub async fn resolve_internal_mic_source() -> Option<String> {
    which("pactl")?;
    timeout(
        Duration::from_secs(2),
        tokio::task::spawn_blocking(champo_audio::resolve_internal_mic_source),
    )
    .await
    .ok()?
    .ok()?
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
    capture_id: u64,
    child: Child,
    reader_task: JoinHandle<()>,
    buffer: Arc<Mutex<Vec<u8>>>,
}

impl Drop for ActiveCapture {
    fn drop(&mut self) {
        self.reader_task.abort();
    }
}

pub struct PipeWireRecorder {
    target: String,
    next_capture_id: std::sync::atomic::AtomicU64,
    active: Mutex<Option<ActiveCapture>>,
}

impl PipeWireRecorder {
    pub fn new(target: String) -> Self {
        Self {
            target,
            next_capture_id: std::sync::atomic::AtomicU64::new(0),
            active: Mutex::new(None),
        }
    }

    pub async fn is_recording(&self) -> bool {
        self.active.lock().await.is_some()
    }

    pub async fn start(&self) -> Result<(), ChampoError> {
        self.start_with_vad(None).await.map(|_| ())
    }

    pub async fn start_with_vad(
        &self,
        on_pause_event: Option<Box<dyn Fn(u64, PttPauseEvent) + Send + Sync + 'static>>,
    ) -> Result<u64, ChampoError> {
        self.start_with_vad_timeout(PTT_NO_SPEECH_TIMEOUT_MS, on_pause_event)
            .await
    }

    pub async fn start_with_vad_timeout(
        &self,
        no_speech_timeout_ms: u64,
        on_pause_event: Option<Box<dyn Fn(u64, PttPauseEvent) + Send + Sync + 'static>>,
    ) -> Result<u64, ChampoError> {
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

        let capture_id = self
            .next_capture_id
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst)
            + 1;
        let buffer = Arc::new(Mutex::new(Vec::<u8>::with_capacity(65_536)));
        let buf_bg = Arc::clone(&buffer);
        let reader_task = tokio::spawn(async move {
            let mut chunk = [0u8; 2048]; // ~64ms at 16kHz mono s16le
            let mut vad = PttVadTracker::new(no_speech_timeout_ms);
            let mut hard_stopped = false;
            loop {
                match stdout.read(&mut chunk).await {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        let reached_max = {
                            let mut b = buf_bg.lock().await;
                            let remain = MAX_PCM_BYTES.saturating_sub(b.len());
                            if remain == 0 {
                                true
                            } else {
                                b.extend_from_slice(&chunk[..n.min(remain)]);
                                b.len() >= MAX_PCM_BYTES
                            }
                        };
                        if reached_max {
                            if !hard_stopped {
                                if let Some(ref cb) = on_pause_event {
                                    cb(capture_id, PttPauseEvent::HardStop);
                                }
                            }
                            break;
                        }
                        if !hard_stopped && on_pause_event.is_some() {
                            for ev in vad.feed(&chunk[..n]) {
                                if ev == PttPauseEvent::HardStop {
                                    hard_stopped = true;
                                }
                                if let Some(ref cb) = on_pause_event {
                                    cb(capture_id, ev);
                                }
                                if hard_stopped {
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        });

        *guard = Some(ActiveCapture {
            capture_id,
            child,
            reader_task,
            buffer,
        });
        Ok(capture_id)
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

    pub async fn snapshot_wav_if_capture(&self, expected_capture_id: u64) -> Option<Vec<u8>> {
        let guard = self.active.lock().await;
        let active = guard.as_ref()?;
        if active.capture_id != expected_capture_id {
            return None;
        }
        let pcm = active.buffer.lock().await;
        if pcm.len() < 3200 {
            return None;
        }
        Some(pcm16_to_wav(&pcm, DEFAULT_SAMPLE_RATE, DEFAULT_CHANNELS))
    }

    pub async fn stop(&self) -> Result<Vec<u8>, ChampoError> {
        let active = self
            .active
            .lock()
            .await
            .take()
            .ok_or_else(|| ChampoError::invalid_request("No active microphone capture."))?;
        Self::finish_capture(active).await
    }

    pub async fn stop_if_capture(&self, expected_capture_id: u64) -> Result<Vec<u8>, ChampoError> {
        let active = {
            let mut guard = self.active.lock().await;
            if guard
                .as_ref()
                .is_some_and(|a| a.capture_id == expected_capture_id)
            {
                guard.take()
            } else {
                None
            }
        }
        .ok_or_else(|| ChampoError::invalid_request("No matching active microphone capture."))?;
        Self::finish_capture(active).await
    }

    async fn finish_capture(mut active: ActiveCapture) -> Result<Vec<u8>, ChampoError> {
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
        if timeout(Duration::from_millis(500), &mut active.reader_task)
            .await
            .is_err()
        {
            active.reader_task.abort();
        }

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

#[cfg(test)]
mod tests {
    use super::*;
    use std::f32::consts::PI;

    fn synth_tone_pcm(ms: usize, freq_hz: f32, amplitude: f32) -> Vec<u8> {
        let samples = (DEFAULT_SAMPLE_RATE as usize) * ms / 1000;
        let mut out = Vec::with_capacity(samples * 2);
        for i in 0..samples {
            let t = (i as f32) / (DEFAULT_SAMPLE_RATE as f32);
            let v = ((2.0 * PI * freq_hz * t).sin() * amplitude * 32767.0) as i16;
            out.extend_from_slice(&v.to_le_bytes());
        }
        out
    }

    #[test]
    fn fft_vad_ignores_loud_low_freq_fan_noise_and_detects_speech_pause() {
        let mut vad = PttVadTracker::new(PTT_NO_SPEECH_TIMEOUT_MS);
        // Simulate loud 90Hz laptop fan rumble (~0.06 RMS, matching real hardware measurement!)
        let fan_rumble = synth_tone_pcm(64, 90.0, 0.085);
        // Simulate human voice-band tone (800Hz)
        let speech = synth_tone_pcm(64, 800.0, 0.16);

        // 500ms of steady fan noise must NOT trigger speech detection
        for _ in 0..8 {
            assert!(vad.feed(&fan_rumble).is_empty());
        }
        assert!(!vad.heard_speech, "fan rumble should not trigger speech");

        // Speaker talks for ~450ms
        for _ in 0..7 {
            let _ = vad.feed(&speech);
        }
        assert!(vad.heard_speech, "800Hz speech-band tone must trigger speech");

        // Return to fan noise: should emit BriefPause (~640ms) then HardStop (~1600ms)
        let mut saw_brief = false;
        let mut saw_hard = false;
        for _ in 0..32 {
            for ev in vad.feed(&fan_rumble) {
                match ev {
                    PttPauseEvent::BriefPause => saw_brief = true,
                    PttPauseEvent::HardStop => {
                        saw_hard = true;
                        break;
                    }
                    PttPauseEvent::SpeechProgress => {}
                }
            }
            if saw_hard {
                break;
            }
        }
        assert!(saw_brief, "expected BriefPause after ~640ms of fan-only noise");
        assert!(saw_hard, "expected HardStop after ~1600ms of fan-only noise");
    }

    #[test]
    fn fft_vad_times_out_when_no_speech_detected() {
        let mut vad = PttVadTracker::new(PTT_NO_SPEECH_TIMEOUT_MS);
        let fan_rumble = synth_tone_pcm(64, 90.0, 0.08);
        let mut saw_hard = false;
        for _ in 0..130 {
            if vad.feed(&fan_rumble).contains(&PttPauseEvent::HardStop) {
                saw_hard = true;
                break;
            }
        }
        assert!(saw_hard, "expected HardStop timeout after 7.5s with no speech");
        assert!(!vad.heard_speech);
    }

    #[test]
    fn fft_vad_preserves_sample_alignment_across_odd_byte_chunks() {
        let mut vad = PttVadTracker::new(PTT_NO_SPEECH_TIMEOUT_MS);
        let fan_rumble = synth_tone_pcm(320, 90.0, 0.08);
        let speech = synth_tone_pcm(512, 800.0, 0.18);
        let mut combined = Vec::with_capacity(fan_rumble.len() + speech.len());
        combined.extend_from_slice(&fan_rumble);
        combined.extend_from_slice(&speech);
        // Feed in odd-sized chunks (333 bytes) to verify leftover byte carryover.
        for chunk in combined.chunks(333) {
            let _ = vad.feed(chunk);
        }
        assert!(
            vad.heard_speech,
            "odd-byte chunking must not corrupt 16-bit PCM sample alignment"
        );
    }
}
