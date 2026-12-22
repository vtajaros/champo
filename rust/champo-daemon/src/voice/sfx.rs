//! Lightweight synthesized butler sound effects played non-blockingly via PipeWire (`pw-play`).

use crate::tools::runner::which;
use champo_proto::protocol::SfxName;
use std::f64::consts::PI;
use std::process::Stdio;
use std::sync::OnceLock;
use tokio::io::AsyncWriteExt;
use tokio::process::Command;

const SAMPLE_RATE: u32 = 24_000;

fn silence_pcm(duration_sec: f64) -> Vec<u8> {
    let samples = ((SAMPLE_RATE as f64) * duration_sec).max(0.0) as usize;
    vec![0u8; samples * 2]
}

fn synthesize_tone_pcm(notes: &[(f64, f64)], volume: f64) -> Vec<u8> {
    let mut frames = Vec::new();
    for &(freq_hz, duration_sec) in notes {
        let total = ((SAMPLE_RATE as f64) * duration_sec).max(1.0) as usize;
        let attack = ((SAMPLE_RATE as f64) * 0.008).max(1.0) as usize;
        for i in 0..total {
            let t = i as f64 / SAMPLE_RATE as f64;
            let env = if i < attack {
                i as f64 / attack as f64
            } else {
                let progress = (i - attack) as f64 / (total - attack).max(1) as f64;
                (-4.2 * progress).exp()
            };
            let sample = (0.78 * (2.0 * PI * freq_hz * t).sin()
                + 0.22 * (2.0 * PI * (freq_hz * 2.0) * t).sin())
                * env
                * volume;
            let clamped = sample.clamp(-1.0, 1.0);
            frames.extend_from_slice(&((clamped * 32767.0) as i16).to_le_bytes());
        }
    }
    frames
}

fn synthesize_meow_pcm(volume: f64) -> Vec<u8> {
    let duration_sec = 0.42;
    let total = (SAMPLE_RATE as f64 * duration_sec) as usize;
    let mut out = silence_pcm(0.06);
    let mut phase = 0.0f64;
    for i in 0..total {
        let p = i as f64 / (total.saturating_sub(1)).max(1) as f64;
        let freq = if p < 0.35 {
            540.0 + (860.0 - 540.0) * ((p / 0.35) * (PI / 2.0)).sin()
        } else {
            860.0 - (860.0 - 460.0) * ((p - 0.35) / 0.65).powf(1.25)
        };
        phase += 2.0 * PI * freq / SAMPLE_RATE as f64;
        let env = (PI * p).sin().powf(0.7);
        let sample = (0.58 * phase.sin() + 0.28 * (2.0 * phase).sin() + 0.14 * (3.0 * phase).sin())
            * env
            * volume;
        out.extend_from_slice(&((sample.clamp(-1.0, 1.0) * 32767.0) as i16).to_le_bytes());
    }
    out.extend_from_slice(&silence_pcm(0.12));
    out
}

fn synthesize_purr_pcm(volume: f64) -> Vec<u8> {
    let duration_sec = 0.85;
    let total = (SAMPLE_RATE as f64 * duration_sec) as usize;
    let mut out = silence_pcm(0.06);
    for i in 0..total {
        let t = i as f64 / SAMPLE_RATE as f64;
        let p = i as f64 / (total.saturating_sub(1)).max(1) as f64;
        let macro_env = (PI * p).sin().powf(0.85);
        let flutter = 0.55 + 0.45 * (2.0 * PI * 25.0 * t).sin();
        let carrier = 0.55 * (2.0 * PI * 58.0 * t).sin()
            + 0.30 * (2.0 * PI * 116.0 * t).sin()
            + 0.15 * (2.0 * PI * 174.0 * t).sin();
        let sample = carrier * flutter * macro_env * volume;
        out.extend_from_slice(&((sample.clamp(-1.0, 1.0) * 32767.0) as i16).to_le_bytes());
    }
    out.extend_from_slice(&silence_pcm(0.12));
    out
}

fn sfx_pcm(name: SfxName) -> &'static [u8] {
    static LISTEN: OnceLock<Vec<u8>> = OnceLock::new();
    static CONFIRM: OnceLock<Vec<u8>> = OnceLock::new();
    static ERROR: OnceLock<Vec<u8>> = OnceLock::new();
    static MEOW: OnceLock<Vec<u8>> = OnceLock::new();
    static PURR: OnceLock<Vec<u8>> = OnceLock::new();

    match name {
        SfxName::Listen => LISTEN.get_or_init(|| {
            let mut v = silence_pcm(0.08);
            v.extend_from_slice(&synthesize_tone_pcm(&[(659.25, 0.085), (880.0, 0.13)], 0.52));
            v.extend_from_slice(&silence_pcm(0.14));
            v
        }),
        SfxName::Confirm => CONFIRM.get_or_init(|| {
            let mut v = silence_pcm(0.06);
            v.extend_from_slice(&synthesize_tone_pcm(&[(880.0, 0.09), (1174.66, 0.14)], 0.45));
            v.extend_from_slice(&silence_pcm(0.12));
            v
        }),
        SfxName::Error => ERROR.get_or_init(|| {
            let mut v = silence_pcm(0.06);
            v.extend_from_slice(&synthesize_tone_pcm(&[(330.0, 0.11), (246.94, 0.16)], 0.45));
            v.extend_from_slice(&silence_pcm(0.12));
            v
        }),
        SfxName::Meow => MEOW.get_or_init(|| synthesize_meow_pcm(0.48)),
        SfxName::Purr => PURR.get_or_init(|| synthesize_purr_pcm(0.45)),
    }
}

#[derive(Clone)]
pub struct SoundEffectsPlayer {
    enabled: bool,
}

impl SoundEffectsPlayer {
    pub fn new(enabled: bool) -> Self {
        Self { enabled }
    }

    pub fn play(&self, name: SfxName) -> bool {
        if !self.enabled {
            return false;
        }
        let Some(pw_play) = which("pw-play") else {
            return false;
        };
        let pcm = sfx_pcm(name);
        tokio::spawn(async move {
            let Ok(mut child) = Command::new(pw_play)
                .args([
                    "--raw",
                    "--rate",
                    "24000",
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
            else {
                return;
            };
            let _ = tokio::time::timeout(std::time::Duration::from_secs(3), async move {
                if let Some(mut stdin) = child.stdin.take() {
                    let _ = stdin.write_all(pcm).await;
                    drop(stdin);
                }
                let _ = child.wait().await;
            })
            .await;
        });
        true
    }
}
