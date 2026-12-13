use std::collections::VecDeque;

/// Normalized RMS amplitude in `[0.0, 1.0]` for a 16-bit PCM frame.
pub fn frame_rms(frame: &[i16]) -> f32 {
    if frame.is_empty() {
        return 0.0;
    }
    let sum_sq: f64 = frame
        .iter()
        .map(|&s| {
            let norm = f64::from(s) / 32768.0;
            norm * norm
        })
        .sum();
    (sum_sq / frame.len() as f64).sqrt() as f32
}

/// Zero-crossing rate in `[0.0, 1.0]` for a 16-bit PCM frame.
pub fn frame_zcr(frame: &[i16]) -> f32 {
    if frame.len() < 2 {
        return 0.0;
    }
    let mut crossings = 0usize;
    for pair in frame.windows(2) {
        if (pair[0] >= 0 && pair[1] < 0) || (pair[0] < 0 && pair[1] >= 0) {
            crossings += 1;
        }
    }
    crossings as f32 / (frame.len() - 1) as f32
}

pub trait VadDetector {
    fn is_speech(&mut self, frame: &[i16]) -> bool;
    fn reset(&mut self);
}

/// Pure-Rust RMS energy + zero-crossing rate VAD with speech-start confirmation
/// and hangover frames to avoid clipping soft syllables.
#[derive(Debug, Clone)]
pub struct EnergyVad {
    rms_threshold: f32,
    min_zcr: f32,
    max_zcr: f32,
    start_frames: usize,
    hangover_frames: usize,
    consecutive_speech: usize,
    hangover_remaining: usize,
    active: bool,
}

impl EnergyVad {
    pub fn new(rms_threshold: f32) -> Self {
        Self {
            rms_threshold,
            min_zcr: 0.01,
            max_zcr: 0.45,
            start_frames: 2,
            hangover_frames: 3,
            consecutive_speech: 0,
            hangover_remaining: 0,
            active: false,
        }
    }

    pub fn with_tuning(
        rms_threshold: f32,
        start_frames: usize,
        hangover_frames: usize,
    ) -> Self {
        Self {
            rms_threshold,
            min_zcr: 0.01,
            max_zcr: 0.45,
            start_frames: start_frames.max(1),
            hangover_frames,
            consecutive_speech: 0,
            hangover_remaining: 0,
            active: false,
        }
    }

    fn raw_is_speech(&self, frame: &[i16]) -> bool {
        let rms = frame_rms(frame);
        if rms < self.rms_threshold {
            return false;
        }
        let zcr = frame_zcr(frame);
        zcr >= self.min_zcr && zcr <= self.max_zcr
    }
}

impl VadDetector for EnergyVad {
    fn is_speech(&mut self, frame: &[i16]) -> bool {
        if self.raw_is_speech(frame) {
            self.consecutive_speech += 1;
            if self.consecutive_speech >= self.start_frames {
                self.active = true;
                self.hangover_remaining = self.hangover_frames;
            }
        } else {
            self.consecutive_speech = 0;
            if self.hangover_remaining > 0 {
                self.hangover_remaining -= 1;
                self.active = true;
            } else {
                self.active = false;
            }
        }
        self.active
    }

    fn reset(&mut self) {
        self.consecutive_speech = 0;
        self.hangover_remaining = 0;
        self.active = false;
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SegmenterState {
    Idle,
    Capturing,
}

#[derive(Debug, Clone)]
pub struct SegmenterConfig {
    pub sample_rate: u32,
    pub pre_roll_ms: u64,
    pub silence_ms: u64,
    pub max_utterance_ms: u64,
}

impl Default for SegmenterConfig {
    fn default() -> Self {
        Self {
            sample_rate: 16_000,
            pre_roll_ms: 300,
            silence_ms: 900,
            max_utterance_ms: 10_000,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompletedUtterance {
    pub samples: Vec<i16>,
    pub duration_ms: u64,
}

/// Utterance segmentation state machine (`Idle` -> `Capturing` -> emits `CompletedUtterance`)
/// with a 300ms pre-roll ring buffer so the first syllable is never clipped.
pub struct UtteranceSegmenter<V: VadDetector> {
    vad: V,
    config: SegmenterConfig,
    state: SegmenterState,
    pre_roll_capacity: usize,
    pre_roll: VecDeque<i16>,
    capture_buf: Vec<i16>,
    speech_seen: bool,
    trailing_silence_ms: u64,
}

impl<V: VadDetector> UtteranceSegmenter<V> {
    pub fn new(vad: V, config: SegmenterConfig) -> Self {
        let pre_roll_capacity =
            ((u64::from(config.sample_rate) * config.pre_roll_ms) / 1000) as usize;
        Self {
            vad,
            config,
            state: SegmenterState::Idle,
            pre_roll_capacity,
            pre_roll: VecDeque::with_capacity(pre_roll_capacity),
            capture_buf: Vec::new(),
            speech_seen: false,
            trailing_silence_ms: 0,
        }
    }

    pub fn state(&self) -> SegmenterState {
        self.state
    }

    pub fn is_capturing(&self) -> bool {
        self.state == SegmenterState::Capturing
    }

    /// Buffers audio into the pre-roll ring buffer while idle (without triggering VAD).
    pub fn push_pre_roll(&mut self, frame: &[i16]) {
        if self.pre_roll_capacity == 0 {
            return;
        }
        for &s in frame {
            if self.pre_roll.len() >= self.pre_roll_capacity {
                self.pre_roll.pop_front();
            }
            self.pre_roll.push_back(s);
        }
    }

    /// Explicitly transitions from `Idle` to `Capturing` (e.g., immediately upon wake-word hit),
    /// prepending the buffered pre-roll audio.
    pub fn begin_capture(&mut self) {
        if self.state == SegmenterState::Capturing {
            return;
        }
        self.capture_buf.clear();
        self.capture_buf.extend(self.pre_roll.iter().copied());
        self.pre_roll.clear();
        self.vad.reset();
        self.speech_seen = false;
        self.trailing_silence_ms = 0;
        self.state = SegmenterState::Capturing;
    }

    pub fn reset(&mut self) {
        self.state = SegmenterState::Idle;
        self.capture_buf.clear();
        self.pre_roll.clear();
        self.vad.reset();
        self.speech_seen = false;
        self.trailing_silence_ms = 0;
    }

    /// Feeds one PCM frame into the segmenter.
    /// - In `Idle`: transitions to `Capturing` when VAD detects speech (prepending pre-roll).
    /// - In `Capturing`: accumulates samples until `silence_ms` of trailing silence or
    ///   `max_utterance_ms` is reached, then emits `CompletedUtterance` and returns to `Idle`.
    pub fn feed(&mut self, frame: &[i16]) -> Option<CompletedUtterance> {
        if frame.is_empty() {
            return None;
        }
        let frame_ms = (frame.len() as u64 * 1000) / u64::from(self.config.sample_rate);
        let is_speech = self.vad.is_speech(frame);

        match self.state {
            SegmenterState::Idle => {
                if is_speech {
                    self.capture_buf.clear();
                    self.capture_buf.extend(self.pre_roll.iter().copied());
                    self.pre_roll.clear();
                    self.capture_buf.extend_from_slice(frame);
                    self.speech_seen = true;
                    self.trailing_silence_ms = 0;
                    self.state = SegmenterState::Capturing;
                    self.maybe_finish()
                } else {
                    self.push_pre_roll(frame);
                    None
                }
            }
            SegmenterState::Capturing => {
                self.capture_buf.extend_from_slice(frame);
                if is_speech {
                    self.speech_seen = true;
                    self.trailing_silence_ms = 0;
                } else {
                    self.trailing_silence_ms = self.trailing_silence_ms.saturating_add(frame_ms);
                }
                self.maybe_finish()
            }
        }
    }

    fn maybe_finish(&mut self) -> Option<CompletedUtterance> {
        let duration_ms =
            (self.capture_buf.len() as u64 * 1000) / u64::from(self.config.sample_rate);

        let silence_done = if self.speech_seen {
            self.trailing_silence_ms >= self.config.silence_ms
        } else {
            // If explicitly armed via wake-word and user says nothing, allow 2x silence window.
            self.trailing_silence_ms >= self.config.silence_ms.saturating_mul(2)
        };

        if silence_done || duration_ms >= self.config.max_utterance_ms {
            let max_samples = ((u64::from(self.config.sample_rate) * self.config.max_utterance_ms)
                / 1000) as usize;
            if self.capture_buf.len() > max_samples {
                self.capture_buf.truncate(max_samples);
            }
            let final_duration_ms =
                (self.capture_buf.len() as u64 * 1000) / u64::from(self.config.sample_rate);
            let samples = std::mem::take(&mut self.capture_buf);
            self.state = SegmenterState::Idle;
            self.speech_seen = false;
            self.trailing_silence_ms = 0;
            self.vad.reset();
            Some(CompletedUtterance {
                samples,
                duration_ms: final_duration_ms,
            })
        } else {
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f32::consts::PI;

    fn silence_frame(len: usize) -> Vec<i16> {
        vec![0i16; len]
    }

    fn speech_sine_frame(len: usize, sample_rate: u32, freq_hz: f32, amp: f32) -> Vec<i16> {
        (0..len)
            .map(|i| {
                let t = i as f32 / sample_rate as f32;
                let s = (2.0 * PI * freq_hz * t).sin() * amp * 32767.0;
                s as i16
            })
            .collect()
    }

    #[test]
    fn energy_vad_distinguishes_silence_and_speech_with_hangover() {
        let mut vad = EnergyVad::with_tuning(0.015, 2, 2);
        let quiet = silence_frame(512);
        let voiced = speech_sine_frame(512, 16_000, 440.0, 0.2);

        assert!(!vad.is_speech(&quiet));
        // Single speech frame does not trigger before start_frames=2
        assert!(!vad.is_speech(&voiced));
        // Second consecutive speech frame activates speech
        assert!(vad.is_speech(&voiced));
        // Two hangover frames remain active despite silence
        assert!(vad.is_speech(&quiet));
        assert!(vad.is_speech(&quiet));
        // Third silent frame drops back to non-speech
        assert!(!vad.is_speech(&quiet));
    }

    #[test]
    fn segmenter_silence_speech_silence_preserves_preroll_and_emits() {
        let vad = EnergyVad::with_tuning(0.015, 2, 1);
        let cfg = SegmenterConfig {
            sample_rate: 16_000,
            pre_roll_ms: 300,
            silence_ms: 320, // 10 frames of 32ms
            max_utterance_ms: 10_000,
        };
        let mut seg = UtteranceSegmenter::new(vad, cfg);

        let quiet = silence_frame(512); // 32ms
        let voiced = speech_sine_frame(512, 16_000, 500.0, 0.25);

        // Feed 15 silent frames (480ms) -> fills 300ms pre-roll, stays Idle
        for _ in 0..15 {
            assert!(seg.feed(&quiet).is_none());
            assert_eq!(seg.state(), SegmenterState::Idle);
        }

        // Feed 10 voiced frames (320ms) -> transitions to Capturing
        for _ in 0..10 {
            assert!(seg.feed(&voiced).is_none());
        }
        assert_eq!(seg.state(), SegmenterState::Capturing);

        // Feed silent frames until utterance completes
        let mut completed = None;
        for _ in 0..20 {
            if let Some(utt) = seg.feed(&quiet) {
                completed = Some(utt);
                break;
            }
        }

        let utt = completed.expect("utterance should complete after silence_ms");
        assert_eq!(seg.state(), SegmenterState::Idle);
        // Must include ~300ms pre-roll + speech + trailing silence (> 600ms total)
        assert!(
            utt.duration_ms >= 600,
            "expected >= 600ms with pre-roll, got {}ms",
            utt.duration_ms
        );
        assert!(utt.samples.len() > 4800);
    }

    #[test]
    fn segmenter_enforces_max_utterance_ms_cutoff() {
        let vad = EnergyVad::with_tuning(0.015, 1, 1);
        let cfg = SegmenterConfig {
            sample_rate: 16_000,
            pre_roll_ms: 300,
            silence_ms: 900,
            max_utterance_ms: 1_000, // 1s cap for fast test
        };
        let mut seg = UtteranceSegmenter::new(vad, cfg);
        let voiced = speech_sine_frame(512, 16_000, 440.0, 0.3);

        let mut completed = None;
        for _ in 0..50 {
            if let Some(utt) = seg.feed(&voiced) {
                completed = Some(utt);
                break;
            }
        }

        let utt = completed.expect("utterance must cut off at max_utterance_ms");
        assert_eq!(utt.duration_ms, 1_000);
        assert_eq!(utt.samples.len(), 16_000);
        assert_eq!(seg.state(), SegmenterState::Idle);
    }
}
