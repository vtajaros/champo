//! PipeWire / PulseAudio-compat per-stream media ducking via `pactl` with crash-safe recovery.

use crate::tools::runner::{run_exec, which};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::PathBuf;
use tokio::sync::Mutex;

const EXCLUDED_TOKENS: &[&str] = &[
    "pw-play",
    "piper",
    "champo",
    "speech-dispatcher",
    "sd_dummy",
];

#[derive(Debug, Clone)]
struct ParsedSinkInput {
    sink_input_id: u32,
    volume_pct: u32,
    labels: Vec<String>,
    app_keys: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct DuckedStream {
    sink_input_id: u32,
    orig_pct: u32,
    target_pct: u32,
    app_keys: Vec<String>,
}

#[derive(Serialize, Deserialize)]
struct DuckState {
    streams: Vec<DuckedStream>,
}

fn state_path() -> PathBuf {
    let runtime_dir = std::env::var_os("XDG_RUNTIME_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp"));
    runtime_dir.join("champo_duck_state.json")
}

fn is_champo_or_tts_stream(labels: &[String]) -> bool {
    labels.iter().any(|label| {
        let low = label.to_ascii_lowercase();
        EXCLUDED_TOKENS.iter().any(|tok| low.contains(tok))
    })
}

fn parse_sink_inputs(output: &str) -> Vec<ParsedSinkInput> {
    let mut entries = Vec::new();
    let mut cur_id: Option<u32> = None;
    let mut cur_vol: Option<u32> = None;
    let mut cur_labels: Vec<String> = Vec::new();
    let mut cur_app_keys: Vec<String> = Vec::new();

    let flush = |entries: &mut Vec<ParsedSinkInput>,
                 id: Option<u32>,
                 vol: Option<u32>,
                 labels: &mut Vec<String>,
                 app_keys: &mut Vec<String>| {
        if let (Some(sink_input_id), Some(volume_pct)) = (id, vol) {
            let mut seen = HashSet::new();
            let dedup_keys: Vec<String> = std::mem::take(app_keys)
                .into_iter()
                .filter(|k| seen.insert(k.clone()))
                .collect();
            entries.push(ParsedSinkInput {
                sink_input_id,
                volume_pct,
                labels: std::mem::take(labels),
                app_keys: dedup_keys,
            });
        } else {
            labels.clear();
            app_keys.clear();
        }
    };

    for line in output.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("Sink Input #") {
            if let Ok(id) = rest.trim().parse::<u32>() {
                flush(
                    &mut entries,
                    cur_id,
                    cur_vol,
                    &mut cur_labels,
                    &mut cur_app_keys,
                );
                cur_id = Some(id);
                cur_vol = None;
                continue;
            }
        }
        if cur_id.is_none() {
            continue;
        }
        if trimmed.starts_with("Volume:") && cur_vol.is_none() {
            for tok in trimmed.split_whitespace() {
                if let Some(num) = tok.strip_suffix('%') {
                    if let Ok(pct) = num.parse::<u32>() {
                        cur_vol = Some(pct);
                        break;
                    }
                }
            }
            continue;
        }
        if let Some((k, v)) = trimmed.split_once('=') {
            let prop_name = k.trim();
            if matches!(
                prop_name,
                "application.name" | "application.process.binary" | "media.name"
            ) {
                let prop_val = v.trim().trim_matches('"');
                if !prop_val.is_empty() {
                    cur_labels.push(prop_val.to_string());
                    if matches!(prop_name, "application.name" | "application.process.binary") {
                        cur_app_keys.push(prop_val.to_ascii_lowercase());
                    }
                }
            }
        }
    }
    flush(
        &mut entries,
        cur_id,
        cur_vol,
        &mut cur_labels,
        &mut cur_app_keys,
    );
    entries
}

pub struct PipeWireDucker {
    saved_streams: Mutex<HashMap<u32, DuckedStream>>,
}

impl Default for PipeWireDucker {
    fn default() -> Self {
        Self::new()
    }
}

impl PipeWireDucker {
    pub fn new() -> Self {
        Self {
            saved_streams: Mutex::new(HashMap::new()),
        }
    }

    fn persist_state(streams: &HashMap<u32, DuckedStream>) {
        let sp = state_path();
        if let Some(parent) = sp.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let state = DuckState {
            streams: streams.values().cloned().collect(),
        };
        if let Ok(json) = serde_json::to_string(&state) {
            let tmp = sp.with_extension("json.tmp");
            if fs::write(&tmp, json).is_ok() {
                let _ = fs::rename(&tmp, &sp);
            }
        }
    }

    fn load_persisted_state() -> Vec<DuckedStream> {
        let sp = state_path();
        fs::read_to_string(&sp)
            .ok()
            .and_then(|raw| serde_json::from_str::<DuckState>(&raw).ok())
            .map(|st| st.streams)
            .unwrap_or_default()
    }

    pub async fn duck(&self, factor: f64) {
        if which("pactl").is_none() {
            return;
        }
        let mut guard = self.saved_streams.lock().await;
        if !guard.is_empty() {
            return;
        }
        let Ok(res) = run_exec(&["pactl", "list", "sink-inputs"], None, 2.0).await else {
            return;
        };
        if res.returncode != 0 {
            return;
        }

        let clamped = factor.clamp(0.05, 1.0);
        let mut to_duck = Vec::new();
        for entry in parse_sink_inputs(&res.stdout) {
            if is_champo_or_tts_stream(&entry.labels) {
                continue;
            }
            let target_pct = ((entry.volume_pct as f64 * clamped) as u32)
                .max(5)
                .min(entry.volume_pct);
            if target_pct >= entry.volume_pct {
                continue;
            }
            let ducked = DuckedStream {
                sink_input_id: entry.sink_input_id,
                orig_pct: entry.volume_pct,
                target_pct,
                app_keys: entry.app_keys,
            };
            guard.insert(entry.sink_input_id, ducked.clone());
            to_duck.push(ducked);
        }
        if to_duck.is_empty() {
            return;
        }
        // Persist state BEFORE awaiting pactl set-sink-input-volume so aborts remain recoverable.
        Self::persist_state(&guard);

        for stream in to_duck {
            let id_str = stream.sink_input_id.to_string();
            let pct_str = format!("{}%", stream.target_pct);
            let _ = run_exec(
                &["pactl", "set-sink-input-volume", &id_str, &pct_str],
                None,
                2.0,
            )
            .await;
        }
    }

    pub async fn restore(&self) {
        let mut guard = self.saved_streams.lock().await;
        let saved: Vec<DuckedStream> = if !guard.is_empty() {
            guard.drain().map(|(_, v)| v).collect()
        } else {
            Self::load_persisted_state()
        };
        if saved.is_empty() {
            let _ = fs::remove_file(state_path());
            return;
        }
        if which("pactl").is_none() {
            return;
        }

        let mut restored_ids = HashSet::new();
        let mut missing = Vec::new();
        for entry in saved {
            let id_str = entry.sink_input_id.to_string();
            let pct_str = format!("{}%", entry.orig_pct);
            match run_exec(
                &["pactl", "set-sink-input-volume", &id_str, &pct_str],
                None,
                2.0,
            )
            .await
            {
                Ok(r) if r.returncode == 0 => {
                    restored_ids.insert(entry.sink_input_id);
                }
                _ => missing.push(entry),
            }
        }

        if missing.is_empty() {
            let _ = fs::remove_file(state_path());
            return;
        }
        // Fallback for apps (e.g., Firefox) that recreate Sink Inputs while ducked.
        let Ok(res) = run_exec(&["pactl", "list", "sink-inputs"], None, 2.0).await else {
            return;
        };
        if res.returncode != 0 {
            return;
        }
        let live_entries = parse_sink_inputs(&res.stdout);
        for missed in missing {
            if missed.app_keys.is_empty() {
                continue;
            }
            for live in &live_entries {
                if restored_ids.contains(&live.sink_input_id)
                    || is_champo_or_tts_stream(&live.labels)
                {
                    continue;
                }
                if !missed.app_keys.iter().any(|k| live.app_keys.contains(k)) {
                    continue;
                }
                if live.volume_pct < missed.orig_pct && live.volume_pct <= missed.target_pct + 3 {
                    let id_str = live.sink_input_id.to_string();
                    let pct_str = format!("{}%", missed.orig_pct);
                    if let Ok(r) = run_exec(
                        &["pactl", "set-sink-input-volume", &id_str, &pct_str],
                        None,
                        2.0,
                    )
                    .await
                    {
                        if r.returncode == 0 {
                            restored_ids.insert(live.sink_input_id);
                        }
                    }
                }
            }
        }
        let _ = fs::remove_file(state_path());
    }

    pub async fn recover(&self) {
        self.restore().await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_sink_inputs_and_excludes_champo_tts_streams() {
        let sample = r#"
Sink Input #42
	Volume: front-left: 65536 / 100% / 0.00 dB,   front-right: 65536 / 100% / 0.00 dB
	Properties:
		application.name = "Firefox"
		application.process.binary = "firefox"
Sink Input #43
	Volume: front-left: 65536 / 100% / 0.00 dB
	Properties:
		application.name = "pw-play"
		media.name = "champo-tts"
"#;
        let parsed = parse_sink_inputs(sample);
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0].sink_input_id, 42);
        assert_eq!(parsed[0].volume_pct, 100);
        assert!(!is_champo_or_tts_stream(&parsed[0].labels));
        assert!(is_champo_or_tts_stream(&parsed[1].labels));
    }
}
