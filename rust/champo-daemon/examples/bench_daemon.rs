//! Pure-Rust repeatable benchmark harness for `champo-daemon`.
//! Run with: `cargo run --release --example bench_daemon`

use champo_daemon::storage::SqliteMemoryStore;
use champo_daemon::voice::tts::TtsEngine;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

fn read_proc_mem_kb(pid: u32) -> BTreeMap<String, u64> {
    let mut out = BTreeMap::new();
    if let Ok(status) = fs::read_to_string(format!("/proc/{pid}/status")) {
        for line in status.lines() {
            for key in ["VmRSS", "VmHWM", "RssAnon", "RssFile", "RssShmem"] {
                if let Some(rest) = line.strip_prefix(&format!("{key}:")) {
                    if let Some(v) = rest.split_whitespace().next().and_then(|s| s.parse().ok()) {
                        out.insert(key.to_string(), v);
                    }
                }
            }
        }
    }
    if let Ok(smaps) = fs::read_to_string(format!("/proc/{pid}/smaps_rollup")) {
        for line in smaps.lines() {
            if let Some(rest) = line.strip_prefix("Pss:") {
                if let Some(v) = rest.split_whitespace().next().and_then(|s| s.parse().ok()) {
                    out.insert("Pss".to_string(), v);
                }
            }
        }
    }
    out
}

fn wait_for_snapshot(sock_path: &Path) -> (BufReader<UnixStream>, UnixStream, Instant, Value) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if sock_path.exists() {
            if let Ok(stream) = UnixStream::connect(sock_path) {
                let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
                if let Ok(read_stream) = stream.try_clone() {
                    let mut reader = BufReader::new(read_stream);
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) > 0 {
                        if let Ok(val) = serde_json::from_str::<Value>(line.trim()) {
                            return (reader, stream, Instant::now(), val);
                        }
                    }
                }
            }
        }
        thread::sleep(Duration::from_millis(1));
    }
    panic!("Rust daemon failed to become ready on {}", sock_path.display());
}

fn send_req(
    reader: &mut BufReader<UnixStream>,
    writer: &mut UnixStream,
    req: &Value,
) -> (Value, f64) {
    let req_id = req["req_id"].as_str().unwrap();
    let mut payload = serde_json::to_string(req).unwrap();
    payload.push('\n');
    let t0 = Instant::now();
    writer.write_all(payload.as_bytes()).unwrap();
    writer.flush().unwrap();

    let mut line = String::new();
    loop {
        line.clear();
        let n = reader.read_line(&mut line).unwrap();
        assert!(n > 0, "socket closed");
        let msg: Value = serde_json::from_str(line.trim()).unwrap();
        if msg.get("type").and_then(Value::as_str) == Some("response")
            && msg.get("req_id").and_then(Value::as_str) == Some(req_id)
        {
            return (msg, t0.elapsed().as_secs_f64() * 1000.0);
        }
    }
}

fn median(mut vals: Vec<f64>) -> f64 {
    vals.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let mid = vals.len() / 2;
    if vals.len() % 2 == 1 {
        vals[mid]
    } else {
        (vals[mid - 1] + vals[mid]) / 2.0
    }
}

fn p95(mut vals: Vec<f64>) -> f64 {
    vals.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let idx = ((vals.len() as f64) * 0.95) as usize;
    vals[idx.min(vals.len().saturating_sub(1))]
}

fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

#[tokio::main]
async fn main() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let release_dir = manifest_dir.parent().unwrap().join("target/release");
    let daemon_bin = release_dir.join("champo-daemon");
    let ctl_bin = release_dir.join("champo-ctl");
    let ear_bin = release_dir.join("champo-ear");

    let daemon_size = fs::metadata(&daemon_bin).map(|m| m.len()).unwrap_or(0);
    let ctl_size = fs::metadata(&ctl_bin).map(|m| m.len()).unwrap_or(0);
    let ear_size = fs::metadata(&ear_bin).map(|m| m.len()).unwrap_or(0);

    let home = PathBuf::from(env::var("HOME").unwrap());
    let real_db = home.join(".local/share/champo/champo.db");
    let real_kdb = home.join(".local/share/champo/knowledge.db");

    let tmp_dir = env::temp_dir().join(format!("champo-rust-bench-{}", std::process::id()));
    let _ = fs::create_dir_all(&tmp_dir);
    let db_copy = tmp_dir.join("champo.db");
    let kdb_copy = tmp_dir.join("knowledge.db");
    if real_db.is_file() {
        let _ = fs::copy(&real_db, &db_copy);
    }
    if real_kdb.is_file() {
        let _ = fs::copy(&real_kdb, &kdb_copy);
    }

    let mut cold_starts_ms = Vec::new();
    let mut idle_mem = BTreeMap::new();
    let mut ping_ms = Vec::new();
    let mut snap_ms = Vec::new();
    let mut sl_ms = Vec::new();
    let mut sessions_loaded = 0usize;

    for run in 0..3 {
        let sock_path = tmp_dir.join(format!("champo_{run}.sock"));
        let t0 = Instant::now();
        let mut child = Command::new(&daemon_bin)
            .args(["--socket", &sock_path.to_string_lossy(), "--idle-timeout", "0"])
            .env("CHAMPO_DB_PATH", &db_copy)
            .env("CHAMPO_KNOWLEDGE_DB_PATH", &kdb_copy)
            .env("CHAMPO_IDLE_TIMEOUT_SEC", "0")
            .env("CHAMPO_GMAIL_POLL_INTERVAL_SEC", "99999")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("failed to spawn champo-daemon");

        let (mut reader, mut writer, t_ready, _snap) = wait_for_snapshot(&sock_path);
        cold_starts_ms.push(round3(t_ready.duration_since(t0).as_secs_f64() * 1000.0));

        if run == 2 {
            thread::sleep(Duration::from_millis(500));
            idle_mem = read_proc_mem_kb(child.id());

            for i in 0..100 {
                let (_, dt) = send_req(&mut reader, &mut writer, &json!({"op": "ping", "req_id": format!("p-{i}")}));
                ping_ms.push(dt);
            }
            for i in 0..20 {
                let (_, dt) = send_req(&mut reader, &mut writer, &json!({"op": "snapshot.get", "req_id": format!("s-{i}")}));
                snap_ms.push(dt);
            }
            for i in 0..20 {
                let (resp, dt) = send_req(
                    &mut reader,
                    &mut writer,
                    &json!({"op": "session.list", "req_id": format!("sl-{i}"), "limit": 50}),
                );
                sl_ms.push(dt);
                if i == 0 {
                    sessions_loaded = resp["data"]["sessions"].as_array().map(|a| a.len()).unwrap_or(0);
                }
            }
        }
        drop(reader);
        drop(writer);
        let _ = child.kill();
        let _ = child.wait();
    }

    // FTS5 search speed
    let store = SqliteMemoryStore::open(&db_copy).unwrap();
    let t_fts = Instant::now();
    for _ in 0..50 {
        let _ = store.search_messages("champo", 20).await.unwrap();
    }
    let fts_avg_ms = round3((t_fts.elapsed().as_secs_f64() / 50.0) * 1000.0);

    // Native Rust Kokoro TTS cold + warm synthesis & post-TTS RSS
    let tts = TtsEngine::new("am_puck".into(), 1.05, None, 0);
    let kokoro_json = if tts.kokoro_available() {
        let t0 = Instant::now();
        let _pcm1 = tts
            .synthesize_kokoro_pcm("Good morning, sir. All systems are online and ready.")
            .await
            .unwrap();
        let t1 = Instant::now();
        let pcm2 = tts
            .synthesize_kokoro_pcm("Good morning, sir. All systems are online and ready.")
            .await
            .unwrap();
        let t2 = Instant::now();
        let post_mem = read_proc_mem_kb(std::process::id());
        json!({
            "cold_load_and_synth_ms": round3(t1.duration_since(t0).as_secs_f64() * 1000.0),
            "warm_synth_ms": round3(t2.duration_since(t1).as_secs_f64() * 1000.0),
            "pcm_bytes": pcm2.len(),
            "post_tts_memory_kb": post_mem,
        })
    } else {
        Value::Null
    };

    let _ = fs::remove_dir_all(&tmp_dir);

    let report = json!({
        "runtime": "rust-final",
        "binary_bytes": {
            "champo_daemon": daemon_size,
            "champo_ctl": ctl_size,
            "champo_ear": ear_size,
            "total_rust_binaries": daemon_size + ctl_size + ear_size,
        },
        "cold_start_ms": {
            "runs": cold_starts_ms,
            "median": round3(median(cold_starts_ms.clone())),
        },
        "idle_memory_kb": idle_mem,
        "ipc_ping_ms": {
            "count": ping_ms.len(),
            "median": round3(median(ping_ms.clone())),
            "p95": round3(p95(ping_ms.clone())),
        },
        "ipc_snapshot_get_ms": {
            "count": snap_ms.len(),
            "median": round3(median(snap_ms.clone())),
            "p95": round3(p95(snap_ms.clone())),
        },
        "ipc_session_list_ms": {
            "count": sl_ms.len(),
            "median": round3(median(sl_ms.clone())),
            "p95": round3(p95(sl_ms.clone())),
        },
        "fts5_search_50x_avg_ms": fts_avg_ms,
        "real_champo_db_sessions_loaded": sessions_loaded,
        "kokoro_tts": kokoro_json,
    });

    println!("{}", serde_json::to_string_pretty(&report).unwrap());
}
