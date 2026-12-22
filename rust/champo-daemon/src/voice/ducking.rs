//! PipeWire audio ducking via `wpctl` with crash-safe recovery state file.

use crate::tools::runner::{home_dir, run_exec, which};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::PathBuf;
use tokio::sync::Mutex;

#[derive(Serialize, Deserialize)]
struct DuckState {
    original_volume: f64,
}

fn state_path() -> PathBuf {
    home_dir().join(".local/share/champo/ducking_state.json")
}

pub struct PipeWireDucker {
    original_volume: Mutex<Option<f64>>,
}

impl Default for PipeWireDucker {
    fn default() -> Self {
        Self::new()
    }
}

impl PipeWireDucker {
    pub fn new() -> Self {
        Self {
            original_volume: Mutex::new(None),
        }
    }

    async fn read_sink_volume() -> Option<f64> {
        which("wpctl")?;
        let res = run_exec(&["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], None, 2.0)
            .await
            .ok()?;
        if res.returncode != 0 {
            return None;
        }
        // Output: "Volume: 0.75" or "Volume: 0.75 [MUTED]"
        res.stdout
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse::<f64>().ok())
    }

    async fn set_sink_volume(vol: f64) {
        if which("wpctl").is_none() {
            return;
        }
        let v_str = format!("{:.2}", vol.clamp(0.0, 1.5));
        let _ = run_exec(
            &["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", &v_str],
            None,
            2.0,
        )
        .await;
    }

    pub async fn duck(&self, factor: f64) {
        let mut guard = self.original_volume.lock().await;
        if guard.is_some() {
            return;
        }
        let Some(cur) = Self::read_sink_volume().await else {
            return;
        };
        let target = (cur * factor.clamp(0.05, 1.0)).max(0.02);
        let sp = state_path();
        if let Some(parent) = sp.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Ok(json) = serde_json::to_string(&DuckState {
            original_volume: cur,
        }) {
            let _ = fs::write(&sp, json);
        }
        Self::set_sink_volume(target).await;
        *guard = Some(cur);
    }

    pub async fn restore(&self) {
        let orig = self.original_volume.lock().await.take();
        if let Some(v) = orig {
            Self::set_sink_volume(v).await;
        }
        let _ = fs::remove_file(state_path());
    }

    pub async fn recover(&self) {
        let sp = state_path();
        if let Ok(raw) = fs::read_to_string(&sp) {
            if let Ok(st) = serde_json::from_str::<DuckState>(&raw) {
                Self::set_sink_volume(st.original_volume).await;
            }
            let _ = fs::remove_file(&sp);
        }
    }
}
