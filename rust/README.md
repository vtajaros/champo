# CHAMPO Native Rust Sidecars

Low-overhead native Rust binaries speaking the `$XDG_RUNTIME_DIR/champo.sock` **NDJSON v1** protocol documented in [`../docs/SOCKET_CONTRACT.md`](../docs/SOCKET_CONTRACT.md).

## Workspace Crates

1. **`champo-ctl`**: Synchronous, sub-5ms native CLI client for Hyprland keybinds and shell scripts (zero async runtime).
2. **`champo-ear`**: Always-on low-RAM PipeWire (`pw-record`) wake-word + VAD sidecar with echo guard, 300ms pre-roll ring buffer, and automatic exponential reconnect backoff (`1s..10s`).

## Build & Test

```bash
cd rust
cargo test
cargo build --release
```

Release binaries are written to:
- `rust/target/release/champo-ctl`
- `rust/target/release/champo-ear`

## `champo-ctl` Usage

Socket path defaults to `$XDG_RUNTIME_DIR/champo.sock` (fallback `/run/user/<uid>/champo.sock`), or override with `--socket <path>`:

```bash
champo-ctl ping
champo-ctl status
champo-ctl ptt-start
champo-ctl ptt-stop
champo-ctl tts-stop
champo-ctl cancel
champo-ctl reset
champo-ctl ask What time is it?
```

Example Hyprland push-to-talk keybind:
```ini
bind  = SUPER, V, exec, champo-ctl ptt-start
bindr = SUPER, V, exec, champo-ctl ptt-stop
```

## `champo-ear` Usage

Requires `pw-record` (PipeWire) in `$PATH`.

```bash
champo-ear \
  --wake-word hey_champo \
  --vad-threshold 0.015 \
  --silence-ms 900 \
  --max-utterance-ms 10000 \
  --trigger-file /tmp/champo-wake
```

### Triggering Wake Detection
- **Signal:** `kill -USR1 $(pidof champo-ear)`
- **Trigger file:** `touch /tmp/champo-wake` (when started with `--trigger-file /tmp/champo-wake`)
- **ONNX model hook:** pass `--wake-model <path>` (reserved for OpenWakeWord ONNX integration)

`champo-ear` registers with `client.hello { "role": "ear", "subscribe": ["state.changed", "tts.speaking"] }` so it is never woken by `chat.chunk` streams, suppresses self-triggering while the assistant is `SPEAKING` (unless barge-in energy exceeds `--barge-in-threshold`), and cleanly terminates `pw-record` on `SIGTERM`/`SIGINT`.
