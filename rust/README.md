# CHAMPO Native Rust Sidecars (Reserved Seam — Phase 2+)

This directory reserves a top-level Cargo workspace for future low-overhead native Rust binaries that speak the exact same `$XDG_RUNTIME_DIR/champo.sock` **NDJSON v1** protocol documented in [`../docs/SOCKET_CONTRACT.md`](../docs/SOCKET_CONTRACT.md).

**Not built in Phase 1.** Planned crates:
1. **`champo-ear` (Phase 2):** Always-on PipeWire audio listener running OpenWakeWord (`oww-rs`) + Silero VAD (`silero-vad-rust` / `ort`) to keep 24/7 idle RAM minimal and trigger the Python backend over `champo.sock` via `voice.*` events only when speech is detected.
2. **`champo-ctl` (Optional Phase 1/2):** Sub-5ms native CLI client for Hyprland scripts and keybinds alongside Python `champo-cli`.
