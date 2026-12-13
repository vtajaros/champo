# CHAMPO

Lightweight, modular, privacy-conscious AI desktop assistant (Siamese cat butler) for **Arch Linux + Hyprland + Quickshell**.

## Documentation
- [Architecture & Phase 1 Blueprint](docs/ARCHITECTURE.md)
- [Unix Socket NDJSON Contract (v1)](docs/SOCKET_CONTRACT.md)
- [Future Rust Sidecar Seam](rust/README.md)

## Local Development (Arch Linux + `uv`)
```bash
uv sync --group dev
uv run pytest
```

## Phase 1 Milestones
- [x] Stage 0: Architecture & Socket Contract frozen, `uv` Python 3.12 scaffold
- [x] Stage 1: Core FSM, Providers (`groq`, `google-genai`), 3-Tier `ToolRegistry`, Orchestrator (TDD)
- [x] Stage 2: Unix Socket NDJSON Server, `champo-cli`, `systemd/champo.service`
- [x] Stage 3: Quickshell `ChampoCore` + Caelestia Side-Drawer Integration (`Super+Shift+C`)
- [x] Stage 4: Two-Axis Code Review & Verification Gate
