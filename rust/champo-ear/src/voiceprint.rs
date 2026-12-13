//! Pure-Rust 3–5 sample personal wake-word matcher (MFCC + cosine DTW)
//! and FFT speech-band adaptive VAD (zero ML runtime overhead).

use std::f32::consts::PI;
use std::fs;
use std::path::PathBuf;
use std::time::{Duration, Instant, UNIX_EPOCH};

pub const SAMPLE_RATE: usize = 16_000;
const N_FFT: usize = 512;
const N_BINS: usize = N_FFT / 2 + 1;
const N_MELS: usize = 26;
const N_MFCC: usize = 13;
const FRAME_LEN: usize = 400; // 25ms @ 16kHz
const HOP_LEN: usize = 160; // 10ms @ 16kHz
pub const REQUIRED_ENROLLMENT_SAMPLES: usize = 3;
pub const MAX_ENROLLMENT_SAMPLES: usize = 5;

fn hz_to_mel(hz: f32) -> f32 {
    2595.0 * (1.0 + hz / 700.0).log10()
}

fn mel_to_hz(mel: f32) -> f32 {
    700.0 * (10.0_f32.powf(mel / 2595.0) - 1.0)
}

/// In-place radix-2 Cooley-Tukey FFT for power-of-two lengths (N=512).
fn fft_in_place(re: &mut [f32; N_FFT], im: &mut [f32; N_FFT]) {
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

struct MfccTables {
    hann: [f32; FRAME_LEN],
    mel_fb: [[f32; N_BINS]; N_MELS],
    dct: [[f32; N_MELS]; N_MFCC],
}

impl MfccTables {
    fn new() -> Self {
        let mut hann = [0.0_f32; FRAME_LEN];
        for (i, slot) in hann.iter_mut().enumerate() {
            *slot = 0.5 * (1.0 - (2.0 * PI * (i as f32) / ((FRAME_LEN - 1) as f32)).cos());
        }

        let low_mel = hz_to_mel(80.0);
        let high_mel = hz_to_mel((SAMPLE_RATE as f32) / 2.0);
        let mut bins = [0usize; N_MELS + 2];
        for (i, b) in bins.iter_mut().enumerate() {
            let mel = low_mel + (high_mel - low_mel) * (i as f32) / ((N_MELS + 1) as f32);
            let hz = mel_to_hz(mel);
            let bin = (((N_FFT + 1) as f32) * hz / (SAMPLE_RATE as f32)).floor() as usize;
            *b = bin.min(N_BINS - 1);
        }

        let mut mel_fb = [[0.0_f32; N_BINS]; N_MELS];
        for m in 1..=N_MELS {
            let left = bins[m - 1];
            let center = bins[m];
            let right = bins[m + 1];
            if center > left {
                let span = (center - left) as f32;
                for k in left..center {
                    mel_fb[m - 1][k] = ((k - left) as f32) / span;
                }
            }
            if right > center {
                let span = (right - center) as f32;
                for k in center..right {
                    mel_fb[m - 1][k] = ((right - k) as f32) / span;
                }
            }
        }

        let mut dct = [[0.0_f32; N_MELS]; N_MFCC];
        for (k, row) in dct.iter_mut().enumerate() {
            for (n, slot) in row.iter_mut().enumerate() {
                *slot = (PI * (k as f32) * (2.0 * (n as f32) + 1.0) / (2.0 * (N_MELS as f32))).cos();
            }
        }

        Self { hann, mel_fb, dct }
    }
}

/// Extract raw s16le PCM samples from a standard RIFF WAV file.
pub fn wav_bytes_to_pcm16(wav: &[u8]) -> Option<Vec<i16>> {
    if wav.len() < 44 || &wav[0..4] != b"RIFF" || &wav[8..12] != b"WAVE" {
        return None;
    }
    let mut pos = 12usize;
    while pos + 8 <= wav.len() {
        let id = &wav[pos..pos + 4];
        let size = u32::from_le_bytes([wav[pos + 4], wav[pos + 5], wav[pos + 6], wav[pos + 7]])
            as usize;
        pos += 8;
        if id == b"data" {
            let end = (pos + size).min(wav.len());
            let data = &wav[pos..end];
            let mut samples = Vec::with_capacity(data.len() / 2);
            for chunk in data.chunks_exact(2) {
                samples.push(i16::from_le_bytes([chunk[0], chunk[1]]));
            }
            return Some(samples);
        }
        pos = pos.saturating_add(size + (size & 1));
    }
    None
}

/// Trim leading/trailing silence so 2.2s enrolled clips match live VAD speech bursts.
pub fn trim_silence(samples: &[i16]) -> &[i16] {
    let win = (SAMPLE_RATE * 20) / 1000; // 320 samples (20ms)
    let n_wins = samples.len() / win;
    if n_wins < 4 {
        return samples;
    }
    let mut rms_vals = Vec::with_capacity(n_wins);
    let mut peak = 0.0_f32;
    for w in 0..n_wins {
        let slice = &samples[w * win..(w + 1) * win];
        let sum_sq: f32 = slice
            .iter()
            .map(|&s| {
                let v = (s as f32) / 32768.0;
                v * v
            })
            .sum();
        let r = (sum_sq / (win as f32)).sqrt();
        if r > peak {
            peak = r;
        }
        rms_vals.push(r);
    }
    if peak < 1e-4 {
        return samples;
    }
    let thresh = (peak * 0.18).max(0.008);
    let first = rms_vals.iter().position(|&r| r >= thresh);
    let last = rms_vals.iter().rposition(|&r| r >= thresh);
    match (first, last) {
        (Some(f), Some(l)) => {
            let start_w = f.saturating_sub(3);
            let end_w = (l + 4).min(n_wins);
            &samples[start_w * win..end_w * win]
        }
        _ => samples,
    }
}

pub fn extract_mfcc(samples: &[i16]) -> Vec<[f32; N_MFCC]> {
    let trimmed = trim_silence(samples);
    if trimmed.len() < FRAME_LEN {
        return Vec::new();
    }
    let tables = MfccTables::new();

    // Pre-emphasis
    let mut emp = Vec::with_capacity(trimmed.len());
    let first = (trimmed[0] as f32) / 32768.0;
    emp.push(first);
    let mut prev = first;
    for &s in &trimmed[1..] {
        let cur = (s as f32) / 32768.0;
        emp.push(cur - 0.97 * prev);
        prev = cur;
    }

    let n_frames = 1 + (emp.len() - FRAME_LEN) / HOP_LEN;
    let mut mfccs = Vec::with_capacity(n_frames);
    let mut re = [0.0_f32; N_FFT];
    let mut im = [0.0_f32; N_FFT];
    let mut mag = [0.0_f32; N_BINS];
    let mut log_mel = [0.0_f32; N_MELS];

    for f in 0..n_frames {
        let start = f * HOP_LEN;
        re.fill(0.0);
        im.fill(0.0);
        for i in 0..FRAME_LEN {
            re[i] = emp[start + i] * tables.hann[i];
        }
        fft_in_place(&mut re, &mut im);
        for k in 0..N_BINS {
            mag[k] = re[k] * re[k] + im[k] * im[k];
        }
        for m in 0..N_MELS {
            let mut e = 0.0_f32;
            for k in 0..N_BINS {
                e += mag[k] * tables.mel_fb[m][k];
            }
            log_mel[m] = e.max(1e-10).ln();
        }
        let mut vec = [0.0_f32; N_MFCC];
        for c in 0..N_MFCC {
            let mut sum = 0.0_f32;
            for m in 0..N_MELS {
                sum += log_mel[m] * tables.dct[c][m];
            }
            vec[c] = sum;
        }
        mfccs.push(vec);
    }

    // Cepstral mean-variance normalization + unit-length frame normalization
    let nf = mfccs.len() as f32;
    let mut mean = [0.0_f32; N_MFCC];
    for frame in &mfccs {
        for c in 0..N_MFCC {
            mean[c] += frame[c];
        }
    }
    for m in &mut mean {
        *m /= nf;
    }
    let mut var = [0.0_f32; N_MFCC];
    for frame in &mfccs {
        for c in 0..N_MFCC {
            let d = frame[c] - mean[c];
            var[c] += d * d;
        }
    }
    let mut std = [0.0_f32; N_MFCC];
    for c in 0..N_MFCC {
        std[c] = (var[c] / nf).sqrt() + 1e-6;
    }
    for frame in &mut mfccs {
        let mut norm_sq = 0.0_f32;
        for c in 0..N_MFCC {
            frame[c] = (frame[c] - mean[c]) / std[c];
            norm_sq += frame[c] * frame[c];
        }
        let norm = norm_sq.sqrt() + 1e-6;
        for v in frame.iter_mut() {
            *v /= norm;
        }
    }

    mfccs
}

pub fn dtw_cosine_distance(a: &[[f32; N_MFCC]], b: &[[f32; N_MFCC]]) -> f32 {
    let n = a.len();
    let m = b.len();
    if n == 0 || m == 0 {
        return 2.0;
    }
    if (n.max(m) as f32) / (n.min(m).max(1) as f32) > 2.2 {
        return 2.0;
    }

    let stride = m + 1;
    let mut dp = vec![f32::INFINITY; (n + 1) * stride];
    dp[0] = 0.0;
    let band = 12usize.max(n.abs_diff(m) + n.max(m) / 3);

    for i in 1..=n {
        let j_start = i.saturating_sub(band).max(1);
        let j_end = (i + band).min(m);
        for j in j_start..=j_end {
            let mut dot = 0.0_f32;
            for c in 0..N_MFCC {
                dot += a[i - 1][c] * b[j - 1][c];
            }
            let cost = 1.0 - dot;
            let best_prev = dp[(i - 1) * stride + j]
                .min(dp[i * stride + (j - 1)])
                .min(dp[(i - 1) * stride + (j - 1)]);
            dp[i * stride + j] = cost + best_prev;
        }
    }
    dp[n * stride + m] / ((n + m) as f32)
}

pub fn default_enroll_dir() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_else(|_| "/tmp".to_string());
    PathBuf::from(home)
        .join(".local")
        .join("share")
        .join("champo")
        .join("wake")
        .join("enrollments")
}

pub struct VoiceprintMatcher {
    enroll_dir: PathBuf,
    templates: Vec<Vec<[f32; N_MFCC]>>,
    threshold: f32,
    last_sig: Vec<(String, u128)>,
    last_check: Instant,
}

impl VoiceprintMatcher {
    pub fn new(enroll_dir: PathBuf) -> Self {
        let mut m = Self {
            enroll_dir,
            templates: Vec::new(),
            threshold: 0.34,
            last_sig: Vec::new(),
            last_check: Instant::now() - Duration::from_secs(10),
        };
        m.reload_if_changed(true);
        m
    }

    pub fn reload_if_changed(&mut self, force: bool) -> bool {
        if !force && self.last_check.elapsed() < Duration::from_secs(2) {
            return self.templates.len() >= REQUIRED_ENROLLMENT_SAMPLES;
        }
        self.last_check = Instant::now();

        let mut sig = Vec::new();
        let mut paths = Vec::new();
        for idx in 1..=MAX_ENROLLMENT_SAMPLES {
            let p = self.enroll_dir.join(format!("sample_{idx}.wav"));
            if let Ok(meta) = fs::metadata(&p) {
                if meta.is_file() {
                    let mtime = meta
                        .modified()
                        .ok()
                        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                        .map(|d| d.as_nanos())
                        .unwrap_or(0);
                    sig.push((format!("sample_{idx}.wav"), mtime));
                    paths.push(p);
                }
            }
        }
        if sig == self.last_sig {
            return self.templates.len() >= REQUIRED_ENROLLMENT_SAMPLES;
        }
        self.last_sig = sig;

        let mut templates = Vec::new();
        for p in &paths {
            if let Ok(bytes) = fs::read(p) {
                if let Some(pcm) = wav_bytes_to_pcm16(&bytes) {
                    let mfcc = extract_mfcc(&pcm);
                    if mfcc.len() >= 12 {
                        templates.push(mfcc);
                    }
                }
            }
        }
        self.templates = templates;
        if self.templates.len() >= 2 {
            let mut sum = 0.0_f32;
            let mut cnt = 0usize;
            for i in 0..self.templates.len() {
                for j in (i + 1)..self.templates.len() {
                    sum += dtw_cosine_distance(&self.templates[i], &self.templates[j]);
                    cnt += 1;
                }
            }
            let avg_self = sum / (cnt.max(1) as f32);
            self.threshold = (avg_self * 1.38 + 0.04).clamp(0.24, 0.42);
            eprintln!(
                "champo-ear: loaded {} personal voiceprint templates (self_dist={:.3}, threshold={:.3})",
                self.templates.len(),
                avg_self,
                self.threshold
            );
        }
        self.templates.len() >= REQUIRED_ENROLLMENT_SAMPLES
    }

    pub fn is_ready(&mut self) -> bool {
        self.reload_if_changed(false)
    }

    pub fn match_pcm(&mut self, samples: &[i16]) -> (bool, f32) {
        if !self.reload_if_changed(false) {
            return (false, 0.0);
        }
        let cand = extract_mfcc(samples);
        if cand.len() < 12 {
            return (false, 0.0);
        }
        let mut dists: Vec<f32> = self
            .templates
            .iter()
            .map(|t| dtw_cosine_distance(&cand, t))
            .collect();
        dists.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
        let best = dists[0];
        let top2_avg = if dists.len() >= 2 {
            (dists[0] + dists[1]) * 0.5
        } else {
            best
        };
        let matched = best <= self.threshold && top2_avg <= (self.threshold + 0.04);
        let conf = (1.0 - (best / 0.8)).clamp(0.0, 1.0);
        (matched, conf)
    }
}

/// Pure-Rust adaptive voice-band VAD (300–3400 Hz spectral energy vs adaptive room/fan floor).
/// Uses ~0.2% CPU and 0 KB of ONNX runtime RAM while rejecting steady laptop fan noise.
pub struct AdaptiveVoiceVad {
    noise_floor: f32,
    initialized: bool,
    hangover_frames: usize,
}

impl AdaptiveVoiceVad {
    pub fn new() -> Self {
        Self {
            noise_floor: 0.02,
            initialized: false,
            hangover_frames: 0,
        }
    }

    pub fn reset(&mut self) {
        self.hangover_frames = 0;
    }

    /// Returns `true` when the 512-sample (32ms) frame contains human speech above room/fan noise.
    pub fn is_speech(&mut self, frame: &[i16; N_FFT]) -> bool {
        let mut re = [0.0_f32; N_FFT];
        let mut im = [0.0_f32; N_FFT];
        for (i, &s) in frame.iter().enumerate() {
            let hann = 0.5 * (1.0 - (2.0 * PI * (i as f32) / ((N_FFT - 1) as f32)).cos());
            re[i] = ((s as f32) / 32768.0) * hann;
        }
        fft_in_place(&mut re, &mut im);

        // Bin spacing = 16000 / 512 = 31.25 Hz
        // Speech band: 300 Hz..3400 Hz -> bins 10..109
        // Total band: bins 1..256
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

        let trigger_thresh = (self.noise_floor * 2.4).max(0.014);
        let is_active = speech_rms >= trigger_thresh && speech_ratio >= 0.28;

        if is_active {
            // Very slow noise-floor drift while speaking
            self.noise_floor = self.noise_floor * 0.998 + speech_rms * 0.002;
            self.hangover_frames = 5; // ~160ms smooth hangover
            true
        } else {
            // Adapt smoothly to steady room/fan noise when quiet
            self.noise_floor = self.noise_floor * 0.96 + speech_rms * 0.04;
            if self.hangover_frames > 0 {
                self.hangover_frames -= 1;
                true
            } else {
                false
            }
        }
    }
}

impl Default for AdaptiveVoiceVad {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wav::pcm16_to_wav;

    fn synth_chirp(f0: f32, f1: f32, dur_s: f32) -> Vec<i16> {
        let n = (SAMPLE_RATE as f32 * dur_s) as usize;
        (0..n)
            .map(|i| {
                let t = (i as f32) / (SAMPLE_RATE as f32);
                let phase = 2.0 * PI * (f0 * t + 0.5 * (f1 - f0) * t * t / dur_s);
                let s = 0.5 * (0.65 * phase.sin() + 0.35 * (2.0 * phase + 0.3).sin());
                (s * 32767.0).clamp(-32768.0, 32767.0) as i16
            })
            .collect()
    }

    #[test]
    fn mfcc_and_dtw_distinguish_same_vs_different_phrases() {
        let a = synth_chirp(260.0, 680.0, 0.7);
        let a2 = synth_chirp(265.0, 690.0, 0.7);
        let b = synth_chirp(1500.0, 240.0, 0.7);

        let ma = extract_mfcc(&a);
        let ma2 = extract_mfcc(&a2);
        let mb = extract_mfcc(&b);

        let d_same = dtw_cosine_distance(&ma, &ma2);
        let d_diff = dtw_cosine_distance(&ma, &mb);
        assert!(d_same < 0.15, "expected small same-phrase dist, got {d_same}");
        assert!(d_diff > d_same + 0.2, "expected larger diff dist: {d_diff} vs {d_same}");
    }

    #[test]
    fn voiceprint_matcher_loads_enrolled_wavs_and_matches() {
        let dir = std::env::temp_dir().join(format!("champo_ear_vp_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        for idx in 1..=3 {
            let pcm = synth_chirp(260.0 + (idx as f32) * 4.0, 680.0 + (idx as f32) * 5.0, 0.7);
            let wav = pcm16_to_wav(&pcm, SAMPLE_RATE as u32);
            fs::write(dir.join(format!("sample_{idx}.wav")), wav).unwrap();
        }

        let mut matcher = VoiceprintMatcher::new(dir.clone());
        assert!(matcher.is_ready());

        let ok_cand = synth_chirp(266.0, 688.0, 0.7);
        let (matched, conf) = matcher.match_pcm(&ok_cand);
        assert!(matched, "expected match for similar chirp");
        assert!(conf > 0.5);

        let bad_cand = synth_chirp(1600.0, 220.0, 0.7);
        let (matched_bad, _) = matcher.match_pcm(&bad_cand);
        assert!(!matched_bad, "expected rejection for different chirp");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn adaptive_vad_rejects_silence_and_detects_voice_band_tone() {
        let mut vad = AdaptiveVoiceVad::new();
        let quiet = [0i16; N_FFT];
        for _ in 0..5 {
            assert!(!vad.is_speech(&quiet));
        }
        let mut tone = [0i16; N_FFT];
        for (i, slot) in tone.iter_mut().enumerate() {
            let t = (i as f32) / (SAMPLE_RATE as f32);
            *slot = ((2.0 * PI * 750.0 * t).sin() * 12000.0) as i16;
        }
        assert!(vad.is_speech(&tone));
    }
}
