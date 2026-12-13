use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

#[derive(Debug, Clone, PartialEq)]
pub struct WakeHit {
    pub wake_word: String,
    pub confidence: f32,
}

pub trait WakeDetector {
    fn feed(&mut self, frame: &[i16]) -> Option<WakeHit>;
}

/// Baseline wake-word detector supporting:
/// 1. `SIGUSR1` / manual atomic trigger (`Arc<AtomicBool>`)
/// 2. Trigger-file polling (`--trigger-file <path>`), consuming the file on hit
/// 3. Reserved ONNX OpenWakeWord model hook (`--wake-model <path>`)
pub struct TriggerWakeDetector {
    wake_word: String,
    signal_flag: Arc<AtomicBool>,
    trigger_file: Option<PathBuf>,
    wake_model: Option<PathBuf>,
    poll_divider: u32,
    frame_counter: u32,
}

impl TriggerWakeDetector {
    pub fn new(
        wake_word: impl Into<String>,
        signal_flag: Arc<AtomicBool>,
        trigger_file: Option<PathBuf>,
        wake_model: Option<PathBuf>,
    ) -> Self {
        Self {
            wake_word: wake_word.into(),
            signal_flag,
            trigger_file,
            wake_model,
            // Poll filesystem every 4 frames (~128ms at 32ms/frame) to keep idle CPU near 0%
            poll_divider: 4,
            frame_counter: 0,
        }
    }

    pub fn wake_model_path(&self) -> Option<&PathBuf> {
        self.wake_model.as_ref()
    }

    fn check_trigger_file(&self) -> bool {
        let Some(path) = &self.trigger_file else {
            return false;
        };
        if path.exists() {
            let _ = fs::remove_file(path);
            return true;
        }
        false
    }
}

impl WakeDetector for TriggerWakeDetector {
    fn feed(&mut self, _frame: &[i16]) -> Option<WakeHit> {
        if self.signal_flag.swap(false, Ordering::SeqCst) {
            return Some(WakeHit {
                wake_word: self.wake_word.clone(),
                confidence: 1.0,
            });
        }

        if self.trigger_file.is_some() {
            let should_poll = self.frame_counter % self.poll_divider == 0;
            self.frame_counter = self.frame_counter.wrapping_add(1);
            if should_poll && self.check_trigger_file() {
                return Some(WakeHit {
                    wake_word: self.wake_word.clone(),
                    confidence: 1.0,
                });
            }
        }

        // Future hook: when an ONNX OpenWakeWord runtime is linked, score `_frame`
        // against `self.wake_model` here and return `Some(WakeHit)` above threshold.
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn signal_trigger_emits_single_wake_hit_and_clears_flag() {
        let flag = Arc::new(AtomicBool::new(false));
        let mut detector = TriggerWakeDetector::new("hey_champo", Arc::clone(&flag), None, None);
        let frame = [0i16; 512];

        assert!(detector.feed(&frame).is_none());

        flag.store(true, Ordering::SeqCst);
        let hit = detector.feed(&frame).expect("expected wake hit on signal");
        assert_eq!(hit.wake_word, "hey_champo");
        assert_eq!(hit.confidence, 1.0);

        // Flag must be cleared after emitting
        assert!(detector.feed(&frame).is_none());
    }

    #[test]
    fn trigger_file_emits_wake_hit_and_removes_file() {
        let flag = Arc::new(AtomicBool::new(false));
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let trigger_path = std::env::temp_dir().join(format!("champo_ear_wake_{nanos}.trigger"));
        let _ = fs::remove_file(&trigger_path);

        let mut detector = TriggerWakeDetector::new(
            "hey_champo",
            flag,
            Some(trigger_path.clone()),
            Some(PathBuf::from("/tmp/dummy_model.onnx")),
        );
        assert_eq!(
            detector.wake_model_path(),
            Some(&PathBuf::from("/tmp/dummy_model.onnx"))
        );

        let frame = [0i16; 512];
        assert!(detector.feed(&frame).is_none());

        fs::write(&trigger_path, b"wake").unwrap();
        let mut hit = None;
        for _ in 0..5 {
            if let Some(h) = detector.feed(&frame) {
                hit = Some(h);
                break;
            }
        }

        let hit = hit.expect("trigger file should fire wake hit");
        assert_eq!(hit.wake_word, "hey_champo");
        assert!(!trigger_path.exists(), "trigger file should be consumed");
    }
}
