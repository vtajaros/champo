<div align="center">
  <img src="frontend/ChampoCore/assets/champo-mascot.png" alt="CHAMPO Logo" width="110" />
  <h1>🐾 CHAMPO</h1>
  <p><strong>Lightweight, privacy-first AI desktop butler for Arch Linux, Hyprland &amp; Quickshell — with native Rust hands-free voice, local neural TTS, and safe desktop automation.</strong></p>

  <p>
    <img src="https://img.shields.io/badge/version-0.1.0-00C853.svg?style=flat-square" alt="version" />
    <img src="https://img.shields.io/badge/Rust-100%25%20Backend-DEA584.svg?style=flat-square&logo=rust&logoColor=black" alt="100% Rust Backend" />
    <img src="https://img.shields.io/badge/Quickshell-QML%20%2F%20Wayland-41CD52.svg?style=flat-square&logo=qt&logoColor=white" alt="Quickshell" />
    <img src="https://img.shields.io/badge/SQLite-WAL%20%2B%20FTS5-003B57.svg?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite" />
    <img src="https://img.shields.io/badge/Platform-Arch%20Linux%20%2F%20Hyprland-1793D1.svg?style=flat-square&logo=archlinux&logoColor=white" alt="Arch Linux / Hyprland" />
  </p>

  <p>
    <a href="#features">Features</a> •
    <a href="#context-aware-harness--voice-pipeline">Harness</a> •
    <a href="#hotkeys--voice-cheatsheet">Hotkeys &amp; Voice</a> •
    <a href="#getting-started">Getting Started</a> •
    <a href="#architecture">Architecture</a> •
    <a href="#footprint--performance">Footprint</a>
  </p>
</div>

---

**CHAMPO** pairs a pure-view **Quickshell (QML)** Wayland overlay with a **100% native Rust** backend workspace — `champo-daemon` (~11 MB idle RAM, 27 ms socket-activated cold start), `champo-ear` (~7.9 MB always-on wake listener), and `champo-ctl` (sub-5ms CLI & REPL) — all sharing `champo-proto` over a local Unix Domain Socket (`$XDG_RUNTIME_DIR/champo.sock`) via NDJSON v1. It supports five AI provider adapters, 41 local-first memory/desktop/Gmail tools, MCP, and native Rust Kokoro ONNX neural TTS; API keys and voiceprints stay local—QML never touches secrets or calls LLM APIs directly. See [docs/RUST_MIGRATION_REPORT.md](docs/RUST_MIGRATION_REPORT.md) for Python → Rust benchmarks and rollback notes.

| Pillar | What It Does |
|---|---|
| **Multi-Provider AI & Auto Routing** | Deterministic coding-aware routing, mid-stream & retryable fallback across **Groq**, **Gemini**, **OpenRouter**, **NVIDIA NIM**, and **Cloudflare Workers AI**, plus auto-routing to **Gemini** for images and Gmail. |
| **Native Rust Voice & Kokoro TTS** | Always-on **3.5 MB** Rust `"Hey Champo"` voiceprint listener, FFT adaptive VAD, live dictation, 2.5s follow-up window, PipeWire media ducking, and local **Kokoro-82M** neural TTS. |
| **Safe 3-Tier Desktop & Gmail Automation** | Tier-0 read-only inspection (`list_directory`, `read_file`, `fetch_url`, read-only Gmail IMAP + zero-token background notifier) and Tier-2 confirmed `run_shell_command`, `write_file`, `web_search`, `ffmpeg`, and MCP. |
| **Local Memory & Obsidian RAG** | Encrypted-permission (`0600`) SQLite `WAL` + `FTS5` for pinned/renamed sessions, auto-injected user preferences, reminders, and local Markdown vault search. |
| **Antigravity & Caelestia Quickshell UI** | Wallpaper-synced right-edge drawer + Antigravity-style detached window with searchable/pinnable sidebar, working-folder bar, Claude-style pasted-text chips, 1-image vision paste, styled Markdown tables, and 2×2 Bento actions. |

---

## Features

### 🧠 Multi-Provider AI, Auto Routing & Fallback

- **Five Provider Adapters Behind One Interface (`BaseAIProvider`)**:
  - **Groq**: `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `qwen/qwen3.8-27b`
  - **Google Gemini**: `gemini-3.5-flash-lite`, `gemini-4-hydrogen`, `gemini-3.8-flash` (with native vision, `thinking_level` & `thought_signature` preservation)
  - **OpenRouter**: OpenAI-compatible streaming API, including `openrouter/free`, `openrouter/auto`, and selected free models.
  - **NVIDIA NIM**: OpenAI-compatible streaming API with Nemotron models and tool calling.
  - **Cloudflare Workers AI**: OpenAI-compatible streaming API with Llama and Qwen models (text generation; configure an account ID).
- **Smart Auto Routing & Privacy Locks**: Routes coding prompts via a fast-first coding model ranking, auto-routes pasted images to **Gemini Vision** (even in Manual mode), locks **Gmail** turns strictly to **Google Gemini** with zero third-party fallback, balances ordinary turns across configured providers, and retries other available providers on retryable errors.
- **Provider, Quota & Model Controls**: The drawer shows provider readiness, groups models by provider, and exposes Auto/Manual routing, supported thinking levels, and a live quota headroom & reset-countdown dashboard alongside per-provider input/output token usage. Provider switches can ask whether to carry the conversation over or start with isolated context.
- **Hands-Free Always Auto; Manual in Drawer**: Voice turns always use Auto routing, while the drawer provides the same provider, model, route, and thinking controls.

- **Context Harness (`rust/champo-daemon/src/context.rs`)**: Assembles each request's history within a token budget (`context_max_tokens`, default 24k; `context_recent_messages` = 12), prunes oversized tool output (`context_tool_output_max_chars` = 1200, head/tail truncation), and rolls older turns into a persisted thread summary once usage passes ~75% of the budget. Summaries are stored per session in SQLite, and the router and provider manager recover from mid-stream failures within the privacy route.

### 🎙️ Native Rust Hands-Free Voice & Local Neural TTS

- **3.5 MB Native Rust Listener (`rust/champo-ear`)**: Zero-ML-runtime pure-Rust 512-point FFT, 26-band Mel filterbank, 13-dim MFCC + silence trimming, banded cosine DTW matcher, and a `300–3400 Hz` adaptive speech-band VAD that ignores laptop fan noise.
- **Personal 3–5 Sample *"Hey Champo"* Enrollment**: Enroll your own voice in the drawer (**Settings `󰒓` → Enroll**) or via `champo-wake --enroll`; `champo-ear` hot-reloads `~/.local/share/champo/wake/enrollments/sample_{1..5}.wav` automatically with echo-guard and enrollment lockout.
- **Seamless Siri-Like Flow**:
  - Rising two-tone PipeWire wake beep on `"Hey Champo"` and `Super+Space`.
  - Live interim dictation streamed directly into the drawer chatbox (`voice.speech_partial`).
  - Polite instant submit cues (*"please"*, *"thanks"*, *"thank you"*) and a **2.5s post-response follow-up listening window** (no wake word needed for follow-ups).
  - Voice prompts speak replies aloud via lazy-loaded **Kokoro-82M** (`am_puck`, auto-unloads after 5m idle to keep RAM low) with optional PipeWire media ducking and recovery after daemon restarts; typed drawer chats stay text-only.
  - Sentence-aware TTS strips Markdown (including heading `#` hashes), expands shortened weekday/month names (`Mon` → `Monday`, `Dec` → `December`), and reads common LaTeX math, units, and clock times naturally; inline and display LaTeX in chat renders as Unicode math without a WebEngine.

### 🖥️ Safe Desktop, Workspace & Gmail Automation (3-Tier Permission Model)

- **Strict Safety Contract**: Pydantic argument validation, `shutil.which` dependency checks, hard safety guardrails blocking catastrophic shell commands (`rm -rf /`, `mkfs`, raw block-device writes, fork bombs), and explicit 1-click confirmation for state-changing actions.
- **Tier 0 (Read-Only — Silent Auto-Execute)**:
  - **Desktop & Local Context**: `get_current_time`, `get_system_summary`, `get_weather` (reads Quickshell's local `hyprdeck-weather` cache in <1ms), `get_calendar_events`, `get_ai_usage`, `list_windows`, `find_files` (`fd`), `search_text` (`rg`), memory & Obsidian vault search.
  - **Workspace & Silent Web Fetch**: `list_directory`, `read_file`, and `fetch_url` (silently fetches public URLs/APIs directly inside Champo without opening Firefox).
  - **Read-Only Gmail IMAP + Zero-Token Notifier**: `gmail_list_messages`, `gmail_search`, and `gmail_read_message` using strict `EXAMINE` (`readonly=True`) + `BODY.PEEK[]` (never marks emails read). Clicking **Emails** runs a direct 0-token IMAP check, and a lightweight background poller pushes native `notify-send` alerts to your Quickshell tray for new unread emails.
- **Tier 1 (Reversible — Auto-Execute + Status Pill)**:
  - **Hyprland Control**: `switch_workspace`, `focus_window`, `close_window` (supports both Hyprland Lua `hl.dsp.*` and legacy dispatchers), plus `launch_app` (`.desktop`-only with optional `workspace=N` targeting).
  - **System, Media & Tether**: `control_volume` (`wpctl`), `control_media` (`playerctl`), `control_brightness` (`brightnessctl`), Wayland clipboard, desktop notifications, and direct Tether Unix socket tools (`tether_add_timer`, `tether_add_task`, `tether_pomodoro`, `tether_status`).
- **Tier 2 (Explicit 1-Click Approve/Deny Card with Plain-English Summary)**:
  - **Workspace Shell & File Creation**: `run_shell_command` (up to 5-minute timeout for `ffmpeg`/builds, clean process-group kill on Stop, expandable terminal output + **Open Folder** action) and `write_file` (atomic writes with auto parent dirs & optional executable bit).
  - **Browser & Media**: `web_search` (Yes/No confirmation before opening Firefox, auto-switches to Firefox's Hyprland workspace), `convert_media`, and external stdio **MCP** tool servers.

### 🗄️ Local-First Memory & Obsidian Vault RAG

- **SQLite (`WAL`, `chmod 600`) + `FTS5`**: Persists conversation sessions, full-text searchable history (`search_memory`), reminders (`add_reminder`, `list_reminders`), and user preferences (`set_preference` / `get_preference`).
- **Automatic Preference Injection**: Saved names, nicknames, and personal preferences are injected into the system prompt on every turn across all sessions and reboots.
- **Local Markdown / Obsidian RAG**: Indexes local notes into `knowledge.db` (`FTS5`) for instant `search_notes` and `read_note` retrieval.
- **Relevant Desktop Context**: Weather, upcoming calendar events, and AI-provider quota summaries are read from local Quickshell caches when a prompt asks about them; explicit read-only tools are also available.

### 🎨 Antigravity & Caelestia Quickshell UI

- **Morphing Drawer & Antigravity-Style Detached Window**: Wallpaper-synced right-edge concave-fillet drawer (`ChampoDrawer.qml`) that detaches into a standalone Hyprland window (`ChampoWindow.qml`, also searchable in Walker via `champo.desktop`) featuring a collapsible `284px` left sidebar with live conversation search, **pin & inline rename**, relative timestamps, a centered `840px` reading column, hybrid theming (follows system theme by default with a dedicated obsidian palette toggle in Settings), and fresh-start sessions on daemon reboot.
- **Smart Composer (Working Folder, Pasted Chips & Vision)**:
  - **Working Folder Bar**: Pick a folder (`zenity`) or copy a folder in your file manager (`Ctrl+C`) and paste (`Ctrl+V`) into Champo (`text/uri-list`) to set the active working directory for shell & file tools.
  - **Claude-Style Pasted Context Chips**: Pasting long text (`>= 400 chars` or `>= 8 lines`) collapses into a compact `PASTED` card with preview, line/char count, and an edit/inspect modal.
  - **1-Image Paste & Vision**: Paste screenshots (`Ctrl+V` via `wl-paste`) or attach via `+` (auto-downscaled with `magick`) to analyze images with Gemini Vision.
- **Rich Structured Output**: Styled Markdown tables (`MarkdownTableCard`), accent-bordered callout blockquotes, hairline dividers, syntax-highlighted `CodeBlockCard`s with one-click copy, inline/display Unicode LaTeX math, expandable tool output cards with **Open Folder**, and a hover **Copy** button on replies.
- **Clean Layout & Mascot Easter Egg**: Time-aware empty-state hero with a minimalist **2×2 Bento Quick-Action Grid** (`Emails`, `Weather`, `Reminders`, `System`), interactive `/commands` menu, and clicking Champo's avatar 3× / 5× for a synthesized **`meow`** or **`purr`**!

---

## Context-Aware Harness & Voice Pipeline

Before calling any LLM provider, CHAMPO runs a zero-latency, deterministic Rust harness across the turn's prompt, recent context, saved preferences, and input modality (typed vs. voice) so replies match what you actually asked—without an extra classifier LLM call.

### 1. Turn-Intent Classification & Verbosity Shaping (`rust/champo-daemon/src/intent.rs`)

Every user turn is classified fresh by `classify_turn()` into a `TurnStylePlan`:

- **`TurnIntent` Tiers**:
  - `YesNo` — polar, confirmation, or either-or questions. Leads sentence 1 with **Yes**, **No**, or **Depends** in 1–3 concise sentences (no headings, tables, or multi-section breakdowns).
  - `QuickLookup` — short factual, syntax, shortcut, or quick how-to questions. Gives the direct answer or single best snippet immediately.
  - `Casual` — greetings, banter, or quick reactions. Keeps the tone brief and natural.
  - `Deep` — multi-part, analytical, comparative, debugging, code-review, or explicitly detailed requests.
- **Voice Mode Overlay (`voice_mode: true`)**: Forces 1–3 plain spoken sentences with zero Markdown tables, headings, lists, or code fences, and lowers reasoning effort for faster TTS time-to-first-audio.
- **Preferences & Explicit Overrides**: Reads the persistent `response_style` preference (`concise` / `balanced` / `detailed`) from SQLite via `ResponseStylePref::from_preferences()`, while letting explicit per-turn cues (e.g., *"in detail"*, *"briefly"*, *"yes or no"*) override it.
- **Dynamic Prompt Injection & Reasoning Effort**:
  - `TurnStylePlan::prompt_directive()` appends a `[Turn Response Guidance]` block directly to the system prompt for that turn.
  - `TurnStylePlan::groq_reasoning_effort()` maps `Deep` → `Medium` and `YesNo` / `QuickLookup` / `Casual` / voice turns → `Low` on Groq `openai/gpt-oss-*` models.

### 2. Context-Aware Routing, Privacy Locks & Sticky Threads (`providers/router.rs`)

- **Coding & Depth Escalation**: Quick lookups route to fast, low-latency models (e.g., `gemini-3.5-flash-lite` with Groq fallback). Deep coding or debugging turns escalate up to stronger coding models even inside a sticky thread, while quick follow-ups keep the current model for conversational continuity.
- **Privacy & Capability Locks**:
  - **Images / Vision**: Auto-routes pasted screenshots and attachments to **Gemini Vision** and never falls back to a non-vision provider.
  - **Gmail**: Strictly locked to **Google Gemini** with zero third-party provider fallback.
- **Token-Budgeted Memory (`context.rs`)**: Combines user preferences, persisted rolling thread summaries, relevant local caches (weather, calendar, AI quotas when asked), recent messages, and head/tail-truncated tool output.

### 3. Shared Audio, Dictation & End-of-Turn Pipeline

- **Shared DSP Crate (`rust/champo-audio`)**: Single source of truth for adaptive FFT VAD (`VadThresholds::DAEMON_PTT` / `EAR_WAKE`) and PipeWire internal-mic resolution (skips monitors and `bluez` sources).
- **STT with Cloud Quota Guard & Local Fallback (`voice/stt.rs`)**: Supports local **`whisper.cpp`** (`whisper-cli` + `ggml-base.bin`) as well as Groq Whisper. When using cloud-only STT, partial transcriptions are throttled (`2.2s` minimum interval, max 4 per capture) and suppressed during `429` cooldowns or low remaining daily quota so long prompts never burn through rate limits and silently drop. `sanitize_transcript()` strips isolated non-Latin glitches and drops heavy non-Latin hallucinations.
- **End-of-Turn Detection (`voice/end_of_turn.rs`)**: `evaluate_pause_transcript()` distinguishes complete questions from mid-thought pauses, while `strip_end_trigger()` supports polite/custom submit cues (*"please"*, *"thanks"*, *"thank you"*).
- **Docked Dictation vs. Hands-Free Auto-Send (`auto_send`)**:
  - `voice.ptt_start` accepts an optional `auto_send` boolean (defaults to `true` in `champo-proto`).
  - **Drawer / Detached Window Open (`auto_send: false`)**: Voice acts like Claude/ChatGPT dictation—live partials and the final transcript populate the composer input box (preserving any existing draft) and wait for manual review/Enter.
  - **Hands-Free / HUD (`auto_send: true`)**: Finalizes on silence or trigger phrases and immediately runs the turn with spoken TTS output.

### 4. Seamless Pipelined TTS (`voice/sentence_buffer.rs`, `tts.rs`, `manager.rs`)

- **Speech Cleaning & Chunking**: `SentenceBuffer` strips fenced code blocks, URLs, Markdown formatting, and coding symbols via `clean_for_speech()`, and splits overly long sentences cleanly on clause boundaries.
- **2-Stage Lookahead Synthesis & Persistent Playback**: Synthesizes upcoming chunks ahead of playback over a single `PersistentPcmPlayer` (`pw-play` stream per turn with lead-buffer pacing), trims leading/trailing silence (`trim_pcm16_silence()`), and inserts natural breath pauses (`pause_after_chunk_ms()` — short for commas, longer for sentence endings).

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
sudo pacman -S rust pipewire wireplumber espeak-ng onnxruntime-cpu fd ripgrep ffmpeg gtk3 wl-clipboard imagemagick zenity libnotify
```

### 2. Build Native Rust Workspace

```bash
git clone https://github.com/vtajaros/champo.git
cd champo

# Build champo-daemon, champo-ear, and champo-ctl (zero Python required)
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

# Optional: Read-only Gmail IMAP & background new-email notifications
CHAMPO_GMAIL_ADDRESS=yourname@gmail.com
CHAMPO_GMAIL_APP_PASSWORD=abcdefghijklmnop
CHAMPO_GMAIL_POLL_INTERVAL_SEC=300
```

Only configure the providers you use. Keys can also be stored in the system keyring; Cloudflare requires both an API token and account ID.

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
| `cargo run --release -p champo-daemon` | `rust/` | Run native Rust backend daemon in foreground |
| `cargo run --release -p champo-ctl -- repl` | `rust/` | Headless interactive IPC CLI REPL |
| `cargo test` | `rust/` | Run full Rust unit & Unix socket integration suite (65 tests) |
| `cargo build --release` | `rust/` | Build optimized native Rust binaries (`champo-daemon`, `champo-ear`, `champo-ctl`) |
| `cargo run --release --example bench_daemon` | `rust/` | Run repeatable cold-start, RSS, IPC, FTS5 & Kokoro TTS benchmarks |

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
    subgraph Daemon [Native Rust tokio — champo-daemon]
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
├── rust/
│   ├── champo-audio/    # Shared zero-dep FFT VAD, adaptive thresholds & internal mic resolver
│   ├── champo-proto/    # Shared zero-async NDJSON v1 protocol, models & error taxonomy
│   ├── champo-daemon/   # Native Rust tokio daemon (intent harness, router, 41 tools, SQLite+FTS5, MCP, Gmail, STT/Kokoro TTS)
│   ├── champo-ear/      # Pure-Rust always-on voiceprint wake + FFT VAD + follow-up listener
│   └── champo-ctl/      # Sub-5ms native CLI client & interactive REPL
├── frontend/ChampoCore/ # Reusable QML components (ChampoChatView, CodeBlockCard, UsageStrip, math renderer)
├── systemd/             # systemd --user socket & service units (champo.socket, champo.service, champo-ear.service)
└── docs/                # ARCHITECTURE.md, SOCKET_CONTRACT.md & RUST_MIGRATION_REPORT.md
```

---

## Footprint & Performance

Measured live on Arch Linux (PipeWire, 47 persisted sessions — see [docs/RUST_MIGRATION_REPORT.md](docs/RUST_MIGRATION_REPORT.md)):

| Component | Idle RAM | Cold Start | Notes |
|---|---|---|---|
| **`champo-daemon` (Rust)** | **~11.1 MB** | **26.7 ms** | Socket-activated (0 MB when asleep); Kokoro ONNX lazy-loads on voice turns & auto-unloads after 5m idle (`malloc_trim`) |
| **`champo-ear` (Rust)** | **~7.9 MB** | — | Pure-Rust FFT VAD + 5-sample MFCC/DTW voiceprint + follow-up + live partials |
| **Release Binaries (all 3)** | **10.5 MB disk** | — | Down from 343.5 MB (`.venv` + Python `backend/`) — **32.9× smaller** |

---

## License

CHAMPO is licensed under the **[MIT License](LICENSE)** (matching `pyproject.toml` and `rust/Cargo.toml`).

- **What the MIT License means**: It is a short, permissive open-source license that lets anyone use, copy, modify, merge, publish, distribute, sublicense, and sell copies of this software, provided the original copyright and license notice in [LICENSE](LICENSE) are kept intact. The software is provided "as is", without warranty.
- **Why MIT**: CHAMPO's own Python, QML, and Rust code is original and builds on a largely permissive ecosystem (`pydantic`, `aiosqlite`, `keyring`, `onnxruntime`, `anyio`, and Rust's `serde`/`libc`/`base64` are MIT or MIT/Apache-2.0; `groq`, `google-genai`, and `sherpa-onnx` are Apache-2.0; `psutil` and `httpx` are BSD-3-Clause). Note that third-party TTS dependencies (`edge-tts` under `LGPL-3.0-only AND MIT`, and `phonemizer` under `GPL-3.0` via `kokoro-onnx`) remain governed by their own upstream licenses.
