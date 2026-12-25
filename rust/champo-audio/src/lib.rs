//! Zero-dependency shared DSP and PipeWire microphone discovery utilities
//! shared between `champo-daemon` and `champo-ear`.

use std::f32::consts::PI;
use std::process::{Command, Stdio};

pub const N_FFT: usize = 512; // 32ms @ 16kHz
pub const N_BINS: usize = N_FFT / 2 + 1;

/// In-place radix-2 Cooley-Tukey FFT for N=512.
pub fn fft_in_place(re: &mut [f32; N_FFT], im: &mut [f32; N_FFT]) {
    let mut j = 0usize;
    for i in 1..N_FFT {
        let mut bit = N_FFT >> 1;
        while (j & bit) != 0 {
            j ^= bit;
            bit >>= 1;
        }
        j ^= bit;
        if i < j {
            re.swap(i, j);
            im.swap(i, j);
        }
    }

    let mut len = 2usize;
    while len <= N_FFT {
        let half = len >> 1;
        let angle = -2.0 * PI / (len as f32);
        let wlen_re = angle.cos();
        let wlen_im = angle.sin();
        let mut i = 0usize;
        while i < N_FFT {
            let mut w_re = 1.0_f32;
            let mut w_im = 0.0_f32;
            for k in 0..half {
                let u_re = re[i + k];
                let u_im = im[i + k];
                let v_re = re[i + k + half] * w_re - im[i + k + half] * w_im;
                let v_im = re[i + k + half] * w_im + im[i + k + half] * w_re;
                re[i + k] = u_re + v_re;
                im[i + k] = u_im + v_im;
                re[i + k + half] = u_re - v_re;
                im[i + k + half] = u_im - v_im;
                let next_re = w_re * wlen_re - w_im * wlen_im;
                w_im = w_re * wlen_im + w_im * wlen_re;
                w_re = next_re;
            }
            i += len;
        }
        len <<= 1;
    }
}

/// Configurable thresholds for 300–3400 Hz speech-band adaptive VAD.
#[derive(Debug, Clone, Copy)]
pub struct VadThresholds {
    pub floor_multiplier: f32,
    pub min_rms: f32,
    pub min_speech_ratio: f32,
    pub quiet_adapt_alpha: f32,
    pub hangover_frames: usize,
}

impl VadThresholds {
    /// Tuned for push-to-talk capture inside `champo-daemon`.
    pub const DAEMON_PTT: Self = Self {
        floor_multiplier: 2.2,
        min_rms: 0.012,
        min_speech_ratio: 0.26,
        quiet_adapt_alpha: 0.05,
        hangover_frames: 5,
    };

    /// Slightly stricter tuning for always-on wake detection in `champo-ear`.
    pub const EAR_WAKE: Self = Self {
        floor_multiplier: 2.4,
        min_rms: 0.014,
        min_speech_ratio: 0.28,
        quiet_adapt_alpha: 0.04,
        hangover_frames: 5,
    };
}

/// Pure-Rust adaptive voice-band VAD (300–3400 Hz spectral energy vs adaptive room/fan floor).
pub struct AdaptiveSpeechVad {
    thresholds: VadThresholds,
    noise_floor: f32,
    initialized: bool,
    hangover_frames: usize,
}

impl AdaptiveSpeechVad {
    pub fn new(thresholds: VadThresholds) -> Self {
        Self {
            thresholds,
            noise_floor: 0.02,
            initialized: false,
            hangover_frames: 0,
        }
    }

    pub fn reset(&mut self) {
        self.hangover_frames = 0;
    }

    /// Returns `true` when the 512-sample (32ms @ 16kHz) frame contains human speech above room/fan noise.
    pub fn is_speech(&mut self, frame: &[i16; N_FFT]) -> bool {
        let mut re = [0.0_f32; N_FFT];
        let mut im = [0.0_f32; N_FFT];
        for (i, &s) in frame.iter().enumerate() {
            let hann = 0.5 * (1.0 - (2.0 * PI * (i as f32) / ((N_FFT - 1) as f32)).cos());
            re[i] = ((s as f32) / 32768.0) * hann;
        }
        fft_in_place(&mut re, &mut im);

        // Bin spacing = 16000 / 512 = 31.25 Hz -> speech band 300..3400 Hz = bins 10..109
        let mut speech_e = 0.0_f32;
        let mut total_e = 1e-10_f32;
        for k in 1..N_BINS {
            let p = re[k] * re[k] + im[k] * im[k];
            total_e += p;
            if (10..=109).contains(&k) {
                speech_e += p;
            }
        }
        let speech_rms = (speech_e / (N_FFT as f32)).sqrt();
        let speech_ratio = speech_e / total_e;

        if !self.initialized {
            self.noise_floor = speech_rms.max(0.004);
            self.initialized = true;
            return false;
        }

        let trigger_thresh =
            (self.noise_floor * self.thresholds.floor_multiplier).max(self.thresholds.min_rms);
        let is_active = speech_rms >= trigger_thresh && speech_ratio >= self.thresholds.min_speech_ratio;

        if is_active {
            self.noise_floor = self.noise_floor * 0.998 + speech_rms * 0.002;
            self.hangover_frames = self.thresholds.hangover_frames;
            true
        } else {
            let a = self.thresholds.quiet_adapt_alpha;
            self.noise_floor = self.noise_floor * (1.0 - a) + speech_rms * a;
            if self.hangover_frames > 0 {
                self.hangover_frames -= 1;
                true
            } else {
                false
            }
        }
    }
}

/// Parse `pactl list short sources` output and pick the laptop's built-in internal microphone,
/// excluding `.monitor` loopback sinks and Bluetooth (`bluez`) headsets.
pub fn resolve_internal_mic_source_from_list(short_sources_stdout: &str) -> Option<String> {
    let mut fallback: Option<String> = None;
    for line in short_sources_stdout.lines() {
        let mut cols = line.split_whitespace();
        let _idx = cols.next();
        let Some(name) = cols.next() else {
            continue;
        };
        let lower = name.to_ascii_lowercase();
        if lower.contains(".monitor") || lower.contains("bluez") {
            continue;
        }
        if lower.contains("mic1") || lower.contains("internal") || lower.contains("digital") {
            return Some(name.to_string());
        }
        if fallback.is_none() && lower.starts_with("alsa_input.pci-") {
            fallback = Some(name.to_string());
        }
    }
    fallback
}

/// Auto-detect the laptop's built-in internal microphone via `pactl list short sources`.
pub fn resolve_internal_mic_source() -> Option<String> {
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
    resolve_internal_mic_source_from_list(&stdout)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_internal_mic_and_skips_monitors_and_bluez() {
        let sample = "\
42\talsa_output.pci-0000_00_1f.3.analog-stereo.monitor\tPipeWire\ts32le 2ch 48000Hz\tIDLE
43\tbluez_input.AA_BB_CC_DD_EE_FF.0\tPipeWire\ts16le 1ch 16000Hz\tRUNNING
44\talsa_input.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Mic1__source\tPipeWire\ts32le 2ch 48000Hz\tRUNNING
";
        assert_eq!(
            resolve_internal_mic_source_from_list(sample).as_deref(),
            Some("alsa_input.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Mic1__source")
        );

        let bluez_only = "43\tbluez_input.AA_BB_CC_DD_EE_FF.0\tPipeWire\ts16le 1ch 16000Hz\tRUNNING\n";
        assert_eq!(resolve_internal_mic_source_from_list(bluez_only), None);
    }

    #[test]
    fn adaptive_vad_rejects_low_freq_rumble_and_detects_speech() {
        let mut vad = AdaptiveSpeechVad::new(VadThresholds::DAEMON_PTT);
        let mut rumble = [0i16; N_FFT];
        let mut voice = [0i16; N_FFT];
        for i in 0..N_FFT {
            let t = (i as f32) / 16_000.0;
            rumble[i] = ((2.0 * PI * 90.0 * t).sin() * 2800.0) as i16;
            voice[i] = ((2.0 * PI * 750.0 * t).sin() * 6000.0) as i16;
        }
        for _ in 0..6 {
            assert!(!vad.is_speech(&rumble));
        }
        assert!(vad.is_speech(&voice));
    }
}
