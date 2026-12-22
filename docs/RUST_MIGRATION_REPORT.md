# CHAMPO Python → 100% Rust Migration Report

**Date:** 2026-12-22  
**Baseline Ref:** `python-final` (`7d7e686`, branch `backup/python-v1`)  
**Rust Port Branch:** `feat/rust-daemon`  
**Hardware / OS:** Arch Linux, PipeWire, system `/usr/lib/libonnxruntime.so.1.32.0`, `rustc 1.100.1`  
**Benchmark Fixture:** Ephemeral copy of live `~/.local/share/champo/champo.db` (**47 persisted sessions**) & `knowledge.db`, measured identically against both daemons.

---

## 1. Memory, Latency & Footprint Comparison

| Metric | Python (`python-final`) | Rust (`champo-daemon`) | Improvement |
|---|---:|---:|---|
| **Cold start (spawn → socket + initial `snapshot`)** | 871.33 ms | **26.66 ms** | **32.7× faster** |
| **Idle RAM (`VmRSS`)** | 112.88 MB (`115,584 KB`) | **11.07 MB** (`11,332 KB`) | **10.2× less RAM (-101.8 MB)** |
| **Idle PSS** | 106.65 MB (`109,210 KB`) | **8.50 MB** (`8,704 KB`) | **12.5× less** |
| **Idle Private Anon (`RssAnon`)** | 72.00 MB (`73,724 KB`) | **2.31 MB** (`2,368 KB`) | **31.1× less** |
| **Post-Kokoro TTS RAM (`VmRSS`)** | 320.09 MB (`327,768 KB`) | **238.96 MB** (`244,700 KB`) | **-81.1 MB (-25.3%)** *(still auto-unloads after 5m idle via `malloc_trim(0)`)* |
| **IPC `ping` median / p95 (100×)** | 0.180 ms / 0.594 ms | **0.058 ms / 0.181 ms** | **3.1× / 3.3× faster** |
| **IPC `snapshot.get` median / p95 (20×)** | 4.941 ms / 8.226 ms | **1.160 ms / 1.720 ms** | **4.3× / 4.8× faster** |
| **IPC `session.list` median / p95 (20×, 47 sessions)** | 1.980 ms / 6.299 ms | **1.704 ms / 2.456 ms** | **1.2× / 2.6× faster** |
| **SQLite FTS5 `search_messages` (50× avg)** | 0.363 ms | **0.222 ms** | **1.6× faster** |
| **Kokoro TTS cold load + 1st synthesis** | 1,384.8 ms (`137,216 B` PCM) | **1,605.6 ms** (`159,600 B` PCM) | **~Parity** *(both run the same `kokoro-v1.0.int8.onnx` CPU graph; `espeak-ng` produced 16% longer prosody/PCM)* |
| **Kokoro TTS warm synthesis** | 1,042.7 ms | **1,158.4 ms** | **~Parity** *(ONNX CPU kernel bound)* |
| **Total disk footprint (runtime + code/bins)** | 343.49 MB (`.venv` + `backend/`) | **10.45 MB** (`champo-daemon` 9.56 MB + `champo-ear` 0.50 MB + `champo-ctl` 0.39 MB) | **32.9× smaller (-333.0 MB)** |

### Re-running the Rust Benchmark

```bash
cd rust
cargo build --release
cargo run --release --example bench_daemon
```

---

## 2. Architecture Summary (100% Rust Backend + Quickshell QML Frontend)

All four crates live in a single Cargo workspace (`rust/Cargo.toml`):

1. **`champo-proto`**: Shared zero-async NDJSON v1 protocol (all 23 client ops), domain models, FSM states, error taxonomy, and socket-path resolution.
2. **`champo-daemon`**: Async `tokio` Unix socket daemon with systemd FD 3 socket activation, idle sleep watchdog, `SecretStore` (2s-timeout `secret-tool` + 60s TTL cache + env fallback), SQLite WAL + FTS5 (`champo.db` & `knowledge.db`, 100% schema-compatible), all 5 AI providers (Groq, Gemini w/ `thought_signature` & schema sanitizer, OpenRouter, NVIDIA NIM, Cloudflare Workers AI), deterministic auto-router & mid-stream fallback, context compaction harness, 3-tier `ToolRegistry` + 60s fail-closed `ConfirmationGate`, all 41 tools + MCP stdio bridge + strict read-only TLS Gmail IMAP & `GmailInboxNotifier`, and native Rust voice pipeline (PipeWire capture/ducking, STT, synthesized SFX, native `ort` Kokoro ONNX TTS + Piper fallback).
3. **`champo-ear`**: Always-on ~7.9 MB native Rust PipeWire wake-word + FFT VAD listener (refactored onto `champo-proto`).
4. **`champo-ctl`**: Sub-5ms native CLI client + interactive `champo-ctl repl` (replacing Python `champo-cli`).

Zero changes were required in `frontend/ChampoCore/` QML or existing `~/.local/share/champo/{champo.db,knowledge.db,attachments/}`.

---

## 3. What Was Lost or Changed in the Port

To keep the migration honest and transparent:

1. **Removed Dead / Unwired Python Modules:**
   - Legacy Python `champo-wake` (`wake_listener.py`, `vad.py`, `voiceprint.py`, `sherpa-onnx` dependency) — already superseded by native Rust `champo-ear`.
   - Unwired `EdgeTTSEngine` (cloud WebSocket TTS) and unwired `ollama_provider.py` — neither was instantiated in `python-final`'s `__main__.py`.
2. **Direct HTTP/SSE Instead of Vendor Python SDKs:**
   - `google-genai` and `groq` Python SDKs were replaced by direct `reqwest` (`rustls`) SSE streaming clients. Upstream API changes require updating our typed payloads directly rather than bumping a Python SDK package, in exchange for full control over streaming cancellation, `thought_signature` round-tripping, and zero Python runtime overhead.
3. **Kokoro Phonemization Path:**
   - Python `kokoro-onnx` bundled `phonemizer`/`espeakng-loader`; Rust calls system `/usr/bin/espeak-ng -q --ipa=3 -v en-us` and loads `/usr/lib/libonnxruntime.so` dynamically via `ort`. Audio quality is closely matched, with minor prosody/pause differences possible on edge-case abbreviations or punctuation.
4. **Build Cycle:**
   - Backend edits now require `cargo build --release` (incremental rebuilds ~2–10s) rather than editing `.py` files in place.
5. **Test Suite Transition:**
   - The 29 legacy Python `pytest` files were replaced by native Rust unit and end-to-end Unix socket integration tests (`cargo test` across all 4 crates, running in ~2s including real Kokoro ONNX synthesis).

---

## 4. Rollback Instructions

The complete, working Python codebase (including socket activation) is permanently preserved in Git:

```bash
# Inspect or restore the final Python version
git checkout python-final        # immutable tag at 7d7e686
# or:
git checkout backup/python-v1    # dedicated backup branch

# Rebuild Python venv and restore Python systemd unit if rolling back
uv sync --group dev
./systemd/install-dev.sh
systemctl --user daemon-reload
systemctl --user restart champo.socket champo-ear.service
```
