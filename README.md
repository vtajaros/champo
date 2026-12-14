<div align="center">
  <img src="frontend/ChampoCore/assets/champo-mascot.png" alt="CHAMPO Logo" width="110" />
  <h1>🐾 CHAMPO</h1>
  <p><strong>Lightweight, privacy-first AI desktop butler for Arch Linux, Hyprland &amp; Quickshell — with native Rust hands-free voice, local neural TTS, and safe desktop automation.</strong></p>

  <p>
    <img src="https://img.shields.io/badge/version-0.1.0-00C853.svg?style=flat-square" alt="version" />
    <img src="https://img.shields.io/badge/Python-3.12-3776AB.svg?style=flat-square&logo=python&logoColor=white" alt="Python 3.12" />
    <img src="https://img.shields.io/badge/Rust-champo--ear%20%7C%20ctl-DEA584.svg?style=flat-square&logo=rust&logoColor=black" alt="Rust" />
    <img src="https://img.shields.io/badge/Quickshell-QML%20%2F%20Wayland-41CD52.svg?style=flat-square&logo=qt&logoColor=white" alt="Quickshell" />
    <img src="https://img.shields.io/badge/SQLite-WAL%20%2B%20FTS5-003B57.svg?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite" />
    <img src="https://img.shields.io/badge/Platform-Arch%20Linux%20%2F%20Hyprland-1793D1.svg?style=flat-square&logo=archlinux&logoColor=white" alt="Arch Linux / Hyprland" />
  </p>

  <p>
    <a href="#features">Features</a> •
    <a href="#hotkeys--voice-cheatsheet">Hotkeys &amp; Voice</a> •
    <a href="#getting-started">Getting Started</a> •
    <a href="#architecture">Architecture</a> •
    <a href="#footprint--performance">Footprint</a>
  </p>
</div>

---

**CHAMPO** pairs a pure-view **Quickshell (QML)** Wayland overlay with a single-source-of-truth **Python `asyncio`** daemon (`champo-daemon`) and a **3.5 MB native Rust** always-on wake listener (`champo-ear`) communicating over a local Unix Domain Socket (`$XDG_RUNTIME_DIR/champo.sock`) via NDJSON v1. It supports six AI provider adapters, local-first memory and desktop tools, and hands-free voice; API keys and voiceprints stay local—QML never touches secrets or calls LLM APIs directly.

| Pillar | What It Does |
|---|---|
| **Multi-Provider AI & Auto Routing** | Deterministic coding-aware routing, mid-stream & retryable fallback across configured **Groq**, **Gemini**, **OpenRouter**, **NVIDIA NIM**, and **Cloudflare Workers AI**, with optional local **Ollama** fallback. |
| **Native Rust Voice & Kokoro TTS** | Always-on **3.5 MB** Rust `"Hey Champo"` voiceprint listener, FFT adaptive VAD, live dictation, 2.5s follow-up window, PipeWire media ducking, and local **Kokoro-82M** neural TTS. |
| **Safe 3-Tier Desktop Automation** | Zero `shell=True` and zero file-delete tools—Hyprland control, workspace app launcher, Weather/calendar/AI quota context, Tether timers, media, and Tier-2 `ffmpeg` / MCP. |
| **Local Memory & Obsidian RAG** | Encrypted-permission (`0600`) SQLite `WAL` + `FTS5` for sessions, auto-injected user preferences, reminders, and local Markdown vault search. |
| **Caelestia Quickshell UI** | Wallpaper-synced right-edge drawer (detachable to a Hyprland window), grouped provider/model picker, quota headroom dashboard, syntax-highlighted code cards, 2×3 Bento actions, and inline LaTeX rendering. |

---

## Features

### 🧠 Multi-Provider AI, Auto Routing & Fallback

- **Six Provider Adapters Behind One Interface (`BaseAIProvider`)**:
  - **Groq**: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `qwen/qwen3.8-27b`
  - **Google Gemini**: `gemini-3.5-flash-lite`, `gemini-4-hydrogen`, `gemini-3.8-flash` (with native `thinking_level` & `thought_signature` preservation)
  - **OpenRouter**: OpenAI-compatible streaming API, including `openrouter/free`, `openrouter/auto`, and selected free models.
  - **NVIDIA NIM**: OpenAI-compatible streaming API with Nemotron models and tool calling.
  - **Cloudflare Workers AI**: OpenAI-compatible streaming API with Llama and Qwen models (text generation; configure an account ID).
  - **Ollama (Offline Local)**: `qwen3:4b` (or any installed local model at `127.0.0.1:11434`)
- **Smart Auto Routing & Fallback**: Routes coding prompts via a fast-first coding model ranking, routes long prompts, attachments, and deep-reasoning requests to Gemini, balances ordinary turns across configured remote providers, and retries other available providers (including mid-stream fallback) before falling back to reachable local Ollama.
- **Provider, Quota & Model Controls**: The drawer shows provider readiness, groups models by provider, and exposes Auto/Manual routing, supported thinking levels, and a live quota headroom & reset-countdown dashboard alongside per-provider input/output token usage. Provider switches can ask whether to carry the conversation over or start with isolated context.
- **Hands-Free Always Auto; Manual in Drawer**: Voice turns always use Auto routing, while the drawer provides the same provider, model, route, and thinking controls.

### 🎙️ Native Rust Hands-Free Voice & Local Neural TTS

- **3.5 MB Native Rust Listener (`rust/champo-ear`)**: Zero-ML-runtime pure-Rust 512-point FFT, 26-band Mel filterbank, 13-dim MFCC + silence trimming, banded cosine DTW matcher, and a `300–3400 Hz` adaptive speech-band VAD that ignores laptop fan noise.
- **Personal 3–5 Sample *"Hey Champo"* Enrollment**: Enroll your own voice in the drawer (**Settings `󰒓` → Enroll**) or via `champo-wake --enroll`; `champo-ear` hot-reloads `~/.local/share/champo/wake/enrollments/sample_{1..5}.wav` automatically with echo-guard and enrollment lockout.
- **Seamless Siri-Like Flow**:
  - Rising two-tone PipeWire wake beep on `"Hey Champo"` and `Super+Space`.
  - Live interim dictation streamed directly into the drawer chatbox (`voice.speech_partial`).
  - Polite instant submit cues (*"please"*, *"thanks"*, *"thank you"*) and a **2.5s post-response follow-up listening window** (no wake word needed for follow-ups).
  - Voice prompts speak replies aloud via lazy-loaded **Kokoro-82M** (`am_puck`, auto-unloads after 5m idle to keep RAM low) with optional PipeWire media ducking and recovery after daemon restarts; typed drawer chats stay text-only.
  - Sentence-aware TTS cleans Markdown and reads common LaTeX math and clock times naturally; inline and display LaTeX in chat renders as Unicode math without a WebEngine.

### 🖥️ Safe Desktop Automation (3-Tier Permission Model)

- **Strict Safety Contract**: No arbitrary shell execution (`shell=True` forbidden), Pydantic argument validation, `shutil.which` dependency checks, and zero destructive file-delete tools.
- **Tier 0 (Read-Only — Silent Auto-Execute)**: `get_current_time`, `get_system_summary`, `get_weather` (reads Quickshell's local `hyprdeck-weather` cache in <1ms), `get_calendar_events`, `get_ai_usage`, `list_windows`, `find_files` (`fd`), `search_text` (`rg`), memory & Obsidian vault search.
- **Tier 1 (Reversible — Auto-Execute + Status Pill)**:
  - **Hyprland Control**: `switch_workspace`, `focus_window`, `close_window` (supports both Hyprland Lua `hl.dsp.*` and legacy dispatchers).
  - **Apps & Browser**: `launch_app` (`.desktop`-only with optional `workspace=N` targeting) and `web_search` (detached Firefox tab/window with workspace targeting).
  - **System & Media**: `control_volume` (`wpctl`), `control_media` (`playerctl`), `control_brightness` (`brightnessctl`), Wayland clipboard, desktop notifications.
  - **Tether Integration**: Direct Unix socket tools (`tether_add_timer`, `tether_add_task`, `tether_pomodoro`, `tether_status`).
- **Tier 2 (Explicit Approve/Deny Confirmation Card in UI)**: Safe `ffmpeg` media presets (`convert_media`) and external stdio **MCP** tool servers.

### 🗄️ Local-First Memory & Obsidian Vault RAG

- **SQLite (`WAL`, `chmod 600`) + `FTS5`**: Persists conversation sessions, full-text searchable history (`search_memory`), reminders (`add_reminder`, `list_reminders`), and user preferences (`set_preference` / `get_preference`).
- **Automatic Preference Injection**: Saved names, nicknames, and personal preferences are injected into the system prompt on every turn across all sessions and reboots.
- **Local Markdown / Obsidian RAG**: Indexes local notes into `knowledge.db` (`FTS5`) for instant `search_notes` and `read_note` retrieval.
- **Relevant Desktop Context**: Weather, upcoming calendar events, and AI-provider quota summaries are read from local Quickshell caches when a prompt asks about them; explicit read-only tools are also available.

### 🎨 Caelestia Quickshell UI & Mascot Easter Egg

- **Morphing & Detachable Wayland Overlays**: Wallpaper-synced right-edge concave-fillet drawer (`ChampoDrawer.qml`) that can detach into a floating Hyprland window (`/detach` / `/dock`), paired with an ultra-minimal avatar-only wake tab (`ChampoWakePill.qml`) that auto-opens the drawer as soon as Champo begins outputting or speaking.
- **Provider Controls & Quota Dashboard**: Grouped provider/model picker with credential readiness, Auto/Manual route toggle, supported thinking-level controls, and an expandable `UsageStrip` showing live per-provider quota headroom, reset countdown timers, and session token usage (`/usage`).
- **Rich Code Cards & Math in Chat**: Fenced code blocks (including while streaming) render as `CodeBlockCard`s with language badges, lightweight syntax highlighting, horizontal scrolling, and one-click `wl-copy` / Qt clipboard copy; common inline/display LaTeX renders as Unicode math without embedding a browser engine.
- **Clean Layout & Slash Menu**: Time-aware empty-state hero with a **2×3 Bento Quick-Action Grid** (`Weather`, `Timer 5m`, `Windows`, `System`, `Media`, `Reminders`), collapsible **Settings (`󰒓`)**, interactive `/commands` slash-command menu, and auto-dismissing error banners.
- **Cat Petting Easter Egg**: Click Champo's avatar (hero or header) 3 times for a synthesized **`meow`** (`Meow~ 🐾`), or 5 times for a warm 25Hz **`purr`** (`purrrr… 🐾`)!

---

## Hotkeys & Voice Cheatsheet

| Trigger | Action |
|---|---|
| `Super+Shift+C` | Toggle Champo side-drawer |
| `Super+Space` | Start / stop push-to-talk voice dictation |
| `Super+Shift+Space` | Immediately stop TTS speech playback |
| Say **"Hey Champo"** | Hands-free wake (plays wake beep + shows right-edge avatar tab) |
| End with **"please"** / **"thanks"** | Submit voice prompt immediately without waiting for silence |
| Speak within **2.5s** after reply | Follow-up conversation without repeating *"Hey Champo"* |
| Click Champo avatar **3× / 5×** | Synthesized **Meow~** / **Purr** easter egg |
| `/model`, `/route`, `/think`, `/clear` | Browse models, change routing/thinking level, or start a fresh session |
| `/voice`, `/mute`, `/stop`, `/usage` | Control voice/playback or inspect model quotas & token usage |
| `/history`, `/settings`, `/detach`, `/dock`, `/status`, `/commands` | Toggle history/settings, detach/dock window, inspect status, or list commands |

---

## Getting Started

### 1. System Prerequisites (Arch Linux)

```bash
sudo pacman -S uv pipewire wireplumber fd ripgrep ffmpeg gtk3 rust
```

<details>
<summary><b>🦙 Optional: Local Offline LLM Fallback (Ollama)</b></summary>

```bash
sudo pacman -S ollama
sudo systemctl enable --now ollama
ollama pull qwen3:4b
```

Ollama keeps `qwen3:4b` unloaded when idle and can act as the local fallback when configured remote providers fail with retryable errors.

</details>

### 2. Install Python Daemon & Build Rust Sidecars

```bash
git clone https://github.com/vtajaros/champo.git
cd champo

# Python 3.12 daemon + voice dependencies
uv sync --group dev

# Native Rust wake listener (champo-ear) & sub-5ms CLI (champo-ctl)
cd rust && cargo build --release && cd ..
```

### 3. Configure API Keys

Store keys in your system keyring or create `~/.config/champo/secrets.env` (`chmod 600`):

```env
CHAMPO_GROQ_API_KEY=gsk_...
CHAMPO_GEMINI_API_KEY=AIza...
CHAMPO_OPENROUTER_API_KEY=sk-or-...
CHAMPO_NVIDIA_API_KEY=nvapi-...
CHAMPO_CLOUDFLARE_API_KEY=...
CHAMPO_CLOUDFLARE_ACCOUNT_ID=...
```

Only configure the providers you use. Keys can also be stored in the system keyring; Cloudflare requires both an API token and account ID. Local Ollama does not require an API key.

### 4. Enable `systemd --user` Services & Quickshell

```bash
# Install and start user services
cp systemd/champo.service systemd/champo-ear.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now champo.service champo-ear.service

# Symlink the reusable QML module into Quickshell
ln -s "$(pwd)/frontend/ChampoCore" ~/.config/quickshell/ChampoCore
```

Open the Champo drawer (`Super+Shift+C`), click **`󰒓` Settings**, and record 3–5 samples of your voice saying **"Hey Champo"**.

### Developer Commands

| Command | Directory | Purpose |
|---|---|---|
| `uv run champo-daemon` | repo root | Run backend daemon in foreground |
| `uv run champo-cli` | repo root | Headless interactive IPC CLI client |
| `uv run pytest -q` | repo root | Run the offline Python unit & IPC test suite (255 tests) |
| `uv run ruff check .` | repo root | Lint Python codebase |
| `uv run mypy backend/src` | repo root | Strict static type checking across 59 modules |
| `cargo test` | `rust/` | Run Rust `champo-ctl` & `champo-ear` tests (16 tests) |
| `cargo build --release` | `rust/` | Build optimized native Rust binaries |

---

## Architecture

CHAMPO enforces strict frontend/backend separation over a local Unix Domain Socket (`$XDG_RUNTIME_DIR/champo.sock`) using NDJSON v1 framing (documented in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/SOCKET_CONTRACT.md](docs/SOCKET_CONTRACT.md)).

```mermaid
flowchart LR
    subgraph UI [Quickshell / QML Overlay]
        Drawer[ChampoDrawer &amp; ChampoWakePill]
    end
    subgraph Rust [Native Rust Sidecars]
        Ear[champo-ear · 3.5 MB<br/>MFCC+DTW &amp; FFT VAD]
        Ctl[champo-ctl · sub-5ms CLI]
    end
    subgraph Daemon [Python asyncio — champo-daemon]
        IPC[NDJSON Unix Socket] --> Orch[Orchestrator &amp; FSM]
        Orch --> PM[ProviderManager<br/>Groq · Gemini · OpenRouter · NVIDIA · Cloudflare · Ollama]
        Orch --> Tools[3-Tier ToolRegistry<br/>Hyprland / Weather / Calendar / AI usage / Tether / MCP]
        Orch --> Mem[SQLite WAL + FTS5<br/>Memory &amp; Vault RAG]
        Orch --> TTS[Kokoro-82M Neural TTS<br/>Lazy-Load / 5m Idle Unload]
    end
    Drawer <-->|champo.sock| IPC
    Ear <-->|champo.sock| IPC
    Ctl <-->|champo.sock| IPC
```

### Project Structure

```text
champo/
├── backend/src/champo/
│   ├── core/            # FSM, Orchestrator, Pydantic models, typed errors
│   ├── ipc/             # Unix socket NDJSON v1 server & protocol schemas
│   ├── providers/       # Groq, Gemini, Ollama, OpenRouter, NVIDIA, Cloudflare & Auto routing
│   ├── security/        # Keyring + 0600 secrets.env loader (never exposed to QML)
│   ├── storage/         # SQLite WAL + FTS5 sessions, preferences, reminders & Vault RAG
│   ├── tools/           # 3-tier ToolRegistry, Hyprland, Weather, Calendar, AI usage, Tether, ffmpeg, MCP
│   └── voice/           # Kokoro-82M / Piper TTS, Groq / whisper.cpp STT, ducking, SFX
├── frontend/ChampoCore/ # Reusable QML components (ChampoChatView, CodeBlockCard, UsageStrip, math renderer)
├── rust/
│   ├── champo-ear/      # Pure-Rust always-on voiceprint wake + FFT VAD + follow-up daemon
│   └── champo-ctl/      # Sub-5ms native CLI client for Hyprland scripts/hotkeys
├── systemd/             # systemd --user service units (champo.service, champo-ear.service)
├── docs/                # ARCHITECTURE.md & SOCKET_CONTRACT.md
└── tests/               # Offline pytest unit & IPC integration tests
```

---

## Footprint & Performance

Measured live on Arch Linux (Intel i7-1355U, 15.3 GB RAM, PipeWire):

| Component | Idle RAM | Idle CPU | Notes |
|---|---|---|---|
| **`champo-daemon`** | **~133 MB** | **~0.5%** | Kokoro-82M lazy-loads on first spoken turn and auto-unloads after 5m idle (`malloc_trim`) |
| **`champo-ear` (Rust)** | **~3.5 MB** | **~1.1%** | Pure-Rust FFT VAD + 5-sample MFCC/DTW voiceprint + follow-up + live partials |
| **Total Idle** | **~136.6 MB** | **~1.6%** | Well below the 200–300 MB design target |
| **Local Assets (`~/.local/share/champo/`)** | **197 MB** | — | Kokoro int8 model, voices, Piper fallback, Silero VAD, SQLite DBs |

---

## License

CHAMPO is licensed under the **[MIT License](LICENSE)** (matching `pyproject.toml` and `rust/Cargo.toml`).

- **What the MIT License means**: It is a short, permissive open-source license that lets anyone use, copy, modify, merge, publish, distribute, sublicense, and sell copies of this software, provided the original copyright and license notice in [LICENSE](LICENSE) are kept intact. The software is provided "as is", without warranty.
- **Why MIT**: CHAMPO's own Python, QML, and Rust code is original and builds on a largely permissive ecosystem (`pydantic`, `aiosqlite`, `keyring`, `onnxruntime`, `anyio`, and Rust's `serde`/`libc`/`base64` are MIT or MIT/Apache-2.0; `groq`, `google-genai`, and `sherpa-onnx` are Apache-2.0; `psutil` and `httpx` are BSD-3-Clause). Note that third-party TTS dependencies (`edge-tts` under `LGPL-3.0-only AND MIT`, and `phonemizer` under `GPL-3.0` via `kokoro-onnx`) remain governed by their own upstream licenses.
