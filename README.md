<p align="center">
  <img src="frontend/ChampoCore/assets/champo-mascot.png" alt="CHAMPO Mascot" width="140" />
</p>

<h1 align="center">CHAMPO</h1>

<p align="center">
  <strong>Lightweight, privacy-first AI desktop butler for Arch Linux, Hyprland &amp; Quickshell</strong>
</p>

**CHAMPO** is a modular, open-source AI desktop assistant (mascot: a Siamese cat butler) built for **Arch Linux + Hyprland + Quickshell (QML)**.

It separates a pure-view Wayland/Quickshell overlay from a single-source-of-truth Python `asyncio` daemon (`champo-daemon`) communicating over a local Unix Domain Socket (`$XDG_RUNTIME_DIR/champo.sock`) with NDJSON v1 streaming.

---

## Features

- **Multi-Provider AI with Auto Load-Balancing & Instant Failover**
  - **Groq** (`openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `qwen/qwen3.8-27b`)
  - **Google Gemini** (`gemini-3.5-flash-lite`, `gemini-4-hydrogen`, `gemini-3.8-flash`)
  - **Ollama** local offline fallback (`qwen3:4b` or any installed Ollama model)
  - Smart **Auto** routing alternates everyday turns across Groq & Gemini, routes complex/long prompts to Gemini, and fails over automatically on `429`/rate limits.
  - Per-provider session usage bar in the drawer UI.
- **Hands-Free Voice & Live Dictation**
  - Always-on local **"Hey Champo"** wake-word listener (`champo-wake.service`) with **3–5 sample personal voiceprint enrollment** (MFCC + DTW) and **neural Silero VAD** (ignores room/fan noise).
  - Push-to-talk (`Super+Space`), Stop TTS (`Super+Shift+Space`), live dictation directly in the chatbox, polite instant submit cues (*"please"*, *"thanks"*), and a **2.5s post-response follow-up listening window**.
  - Local pre-warmed **Kokoro-82M** neural TTS (`am_puck`) with single-stream PipeWire playback and gentle PipeWire audio ducking (offline Piper fallback included).
  - Voice turns speak replies aloud; typed drawer chats stay text-only.
- **Safe Desktop Automation (3-Tier Permission Model)**
  - Zero arbitrary shell execution (`shell=True` is forbidden; no file-delete tools).
  - **Tier 0** (read-only): `get_current_time`, `get_system_summary`, `list_windows`, `find_files` (`fd`), `search_text` (`rg`), memory & Obsidian vault RAG search.
  - **Tier 1** (reversible): Hyprland workspace/window control (supports both Hyprland Lua `hl.dsp.*` and legacy dispatchers), `.desktop` app launcher with workspace targeting, Firefox web search, volume/media/brightness/clipboard/notifications, and **Tether** timer/task integration.
  - **Tier 2** (explicit Approve/Deny confirmation in UI): safe `ffmpeg` media presets and external stdio **MCP** tool servers.
- **Persistent Local Memory & Vault RAG**
  - SQLite (`WAL`, `0600`) + `FTS5` full-text search for conversation history, user preferences, and reminders.
  - Local Markdown / Obsidian vault indexer (`search_notes`, `read_note`).
- **Native Rust Sidecars (`rust/`)**
  - `champo-ctl`: sub-5ms native CLI client for Hyprland keybinds/scripts.
  - `champo-ear`: low-overhead Rust mic capture + wake/VAD sidecar speaking the same `champo.sock` NDJSON protocol.

---

## Architecture

```text
champo/
├── backend/src/champo/      # Python 3.12 asyncio daemon, providers, voice, tools, SQLite memory, RAG, MCP
├── frontend/ChampoCore/     # Reusable Quickshell/QML module (chat view, mascot, usage strip, enrollment card)
├── rust/                    # Cargo workspace: champo-ctl & champo-ear native sidecars
├── systemd/                 # systemd --user service units (champo.service, champo-wake.service)
├── docs/                    # ARCHITECTURE.md & SOCKET_CONTRACT.md (NDJSON v1 spec)
└── tests/                   # Offline pytest unit & IPC integration suite (233+ tests)
```

- **Strict separation:** QML never stores API keys or calls LLM APIs directly — all secrets stay in the system keyring or `~/.config/champo/secrets.env` (`chmod 600`), and the UI only receives `has_key: bool`.

---

## Quick Start (Arch Linux + Hyprland + Quickshell)

### 1. Install Dependencies & Python Environment

```bash
# System tools (Arch Linux)
sudo pacman -S uv pipewire wireplumber fd ripgrep ffmpeg gtk3

# Optional local offline LLM fallback
sudo pacman -S ollama
ollama serve &
ollama pull qwen3:4b

# Clone & set up Python 3.12 environment
git clone https://github.com/vtajaros/champo.git
cd champo
uv sync --extra dev --extra voice
```

### 2. Configure API Keys

Store keys in your system keyring or create `~/.config/champo/secrets.env` (`chmod 600`):

```env
CHAMPO_GROQ_API_KEY=gsk_...
CHAMPO_GEMINI_API_KEY=AIza...
```

### 3. Run the Daemon & Test Headless

```bash
# Start daemon manually (or install systemd/*.service into ~/.config/systemd/user/)
uv run champo-daemon

# Headless CLI client
uv run champo-cli
```

### 4. Quickshell Integration

Symlink `frontend/ChampoCore` into your Quickshell config directory (e.g. `~/.config/quickshell/ChampoCore`), wire `ChampoClient` to `$XDG_RUNTIME_DIR/champo.sock`, and bind Hyprland hotkeys:

- `Super+Shift+C` — Toggle Champo drawer
- `Super+Space` — Push-to-talk
- `Super+Shift+Space` — Stop TTS immediately

### 5. Personal *"Hey Champo"* Voice Enrollment

Open the Champo drawer and click **Enroll** (record 3–5 samples of your voice saying *"Hey Champo"*), or run:

```bash
uv run champo-wake --enroll
```

---

## Development & Testing

```bash
# Python tests, linting, and strict type checking
uv run pytest -q
uv run ruff check .
uv run mypy backend/src

# Rust sidecars
cd rust && cargo test && cargo build --release
```

---

## License

MIT
