# CHAMPO — System Architecture & Phase 1 Blueprint

**Status:** Stage 0 Frozen Specification  
**Target Platform:** Arch Linux + Hyprland + Quickshell (`0.3.2`+, QML) — portable to Omarchy & future Linux DEs  
**Resource Targets (Idle):** ~200–300 MB RAM, ~400–700 MB disk footprint (excluding optional local LLMs), minimal idle CPU

---

## 1. Design Principles & Non-Negotiables

1. **Strict Frontend / Backend Separation**
   - **Frontend (Quickshell / QML):** Pure view + input + Wayland layer-shell presentation. Never stores API keys, never calls LLM APIs directly, never guesses assistant state.
   - **Backend (Python `asyncio` daemon under `systemd --user`):** Single source of truth for finite state machine (`AssistantState`), conversation state, AI provider orchestration, tool execution, and future memory/voice coordination.
2. **Transport & Protocol Stability**
   - Local Unix Domain Socket at `$XDG_RUNTIME_DIR/champo.sock` (`chmod 0600`) speaking **NDJSON v1** (see [`SOCKET_CONTRACT.md`](SOCKET_CONTRACT.md)).
   - Multi-client broadcast hub: Quickshell UI, Python `champo-cli`, and future native Rust sidecars (`champo-ear`, `champo-ctl`) all speak the same NDJSON v1 contract.
3. **Provider-Agnostic AI Layer (Groq + Google Gemini in Phase 1)**
   - Isolated provider adapters behind a shared `BaseAIProvider` interface.
   - Normalized internal `Message`, `ToolCall`, `ToolResult`, `StreamEvent`, and `ProviderError` models.
   - **Privacy & Context Isolation:** Never silently transfer conversation history between providers without explicit user policy/awareness.
4. **Defense-in-Depth Tool Safety**
   - Zero arbitrary shell execution. Every tool lives in `tools/` with strict Pydantic argument validation, `shutil.which` binary checks, and a 3-tier permission model (`Tier 0` read-only, `Tier 1` reversible + toast, `Tier 2` destructive/admin -> pause & explicit IPC Approve/Deny with 60s fail-closed timeout).
5. **Security & Secrets**
   - Keyring-first (`Secret Service` via `keyring`, called inside `asyncio.to_thread` with a 2.0s non-blocking timeout so `champo.service` never hangs waiting on an unlocked KWallet/keyring dialog at Hyprland boot).
   - Safe fallback chain:
     1. Secret Service keyring (`service="champo"`, `username="groq_api_key"` / `"gemini_api_key"`).
     2. Process environment variables (`CHAMPO_GROQ_API_KEY`, `CHAMPO_GEMINI_API_KEY`).
     3. Optional `chmod 600 ~/.config/champo/secrets.env` loaded by `systemd` (`EnvironmentFile=-%h/.config/champo/secrets.env`).
   - API keys are never persisted in SQLite, config files, logs, or IPC messages; QML only ever receives `has_key: bool`.

---

## 2. Repository Structure & Quickshell Integration

### 2.1 Dual-Ready Layout (`~/Shared/Projects/champo/`)

```text
champo/
├── .python-version                 # 3.12 (managed by uv; insulates from Arch rolling Python 3.14)
├── pyproject.toml                  # Hatchling + uv workspace config, deps, pytest/ruff/mypy
├── uv.lock
├── README.md
├── docs/
│   ├── ARCHITECTURE.md             # This document
│   └── SOCKET_CONTRACT.md          # Authoritative NDJSON v1 protocol
├── backend/
│   └── src/
│       └── champo/
│           ├── __init__.py
│           ├── __main__.py         # `python -m champo` daemon entrypoint
│           ├── config.py           # Pydantic settings (~/.config/champo/config.toml + env)
│           ├── core/
│           │   ├── errors.py       # Normalized ProviderError & ChampoError taxonomy
│           │   ├── fsm.py          # AssistantState FSM & validated transitions
│           │   ├── models.py       # Message, ToolCall, ToolResult, StreamEvent, enums
│           │   └── orchestrator.py # Turn lifecycle, bounded tool loop, cancellation
│           ├── ipc/
│           │   ├── protocol.py     # Pydantic NDJSON request/event envelopes
│           │   └── server.py       # asyncio Unix socket server (multi-client hub)
│           ├── providers/
│           │   ├── base.py         # BaseAIProvider ABC, ModelSpec, ProviderCapabilities
│           │   ├── router.py       # Pluggable RoutingMode ('manual' | 'auto') heuristics
│           │   ├── manager.py      # ProviderManager (routing, fallback, context policy, usage)
│           │   ├── groq_provider.py    # `groq` AsyncGroq adapter
│           │   └── gemini_provider.py  # `google-genai` aio adapter + schema sanitizer
│           ├── security/
│           │   └── secrets.py      # Keyring-first (non-blocking) + env fallback
│           ├── storage/
│           │   └── session.py      # SessionStore Protocol + InMemorySessionStore (Phase 4 seam)
│           ├── tools/
│           │   ├── base.py         # BaseTool ABC, PermissionTier
│           │   ├── registry.py     # Validation, which() checks, 3-tier ConfirmationGate
│           │   └── builtin/
│           │       ├── time_tool.py        # Tier 0: get_current_time
│           │       ├── system_tool.py      # Tier 0: get_system_summary
│           │       └── dev_confirm_tool.py # Tier 2 (dev flag only): dry_run_admin_action
│           └── cli/
│               └── client.py       # Headless `champo-cli` NDJSON REPL & smoke tool
├── frontend/                       # Reusable QML core + standalone dev harness
│   ├── shell.qml                   # Standalone harness: `quickshell -p frontend/shell.qml`
│   └── ChampoCore/                 # Shared QML module (symlinked into ~/.config/quickshell)
│       ├── qmldir
│       ├── ChampoClient.qml        # Pure Socket + SplitParser + NDJSON state client
│       ├── ChampoThemeDefaults.qml # Fallback theme tokens when outside personal shell
│       ├── ChatMessageList.qml     # Streaming message list + tool status badges
│       ├── ProviderBar.qml         # Provider/model switcher, routing toggle, key dots
│       ├── Tier2ConfirmCard.qml    # Approve/Deny prompt with live 60s countdown
│       └── ContextTransferBanner.qml # Carry-over vs Start-fresh prompt on mid-thread switch
├── rust/                           # RESERVED SEAM (Phase 2+): Cargo workspace for native sidecars
│   └── README.md                   # Documents champo-ear & champo-ctl contracts (no Cargo code yet)
├── systemd/
│   ├── champo.service              # `systemd --user` unit
│   └── install-dev.sh              # Symlinks unit + ChampoCore into ~/.config/quickshell
└── tests/
    ├── conftest.py                 # FakeAIProvider, ephemeral Unix socket fixtures
    ├── unit/
    └── integration/
```

### 2.2 Thin Native Adapter in `~/.config/quickshell/` (Stage 3)
Mirrors the existing `TetherService.qml` + `TetherDrawer.qml` architecture:
- `~/.config/quickshell/ChampoCore` -> symlink to `~/Shared/Projects/champo/frontend/ChampoCore`.
- `~/.config/quickshell/services/ChampoService.qml` -> Singleton wrapping `ChampoClient` with `Popups` / `Hyprland` drawer coordination (auto-closes on workspace switch or other popups; auto-opens on `tool.confirm_request`).
- `~/.config/quickshell/windows/ChampoDrawer.qml` -> Pure **Caelestia side-drawer** (`PanelWindow` fused to screen edge with concave fillets matching `TetherDrawer` / `NotificationDrawer`, themed via `Colors`, `Metrics`, `ShellConfig`).
- Minimal wiring in `~/.config/quickshell/shell.qml` (`Loader` + prewarm + `IpcHandler { target: "champo" }`) and `windows/Bar.qml` (status pill).

### 2.3 Hyprland Toggle Hotkey Audit
Checked `~/.config/hypr/hyprland.lua`:
- `Super+A` is **taken** (line 279: `hl.dsp.window.fullscreen({ mode = "maximized" })`).
- `Super+Shift+A` is **taken** (line 253: `quickshell ipc call popups toggle agents`).
- **Selected Phase 1 chord** for Stage 3 (`quickshell ipc call champo toggle`): **`Super+Shift+C`** *(free — mirrors `Super+C` screenshots / `Super+Shift+A` agents; alternatives `Super+Space` and `Super+G` also remain free).*

---

## 3. Multi-Provider AI Abstraction (Late-2026 Models & Contracts)

### 3.1 Supported Providers & Phase 1 Model Catalog

| Provider ID | SDK | Default Model | Model Picker Catalog | Notes |
|---|---|---|---|---|
| `groq` | `groq` (`AsyncGroq`) | `openai/gpt-oss-20b` | `["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]` | Fast everyday responses & tool execution |
| `gemini` | `google-genai` (`client.aio`) | `gemini-3.5-flash-lite` | `["gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.8-flash"]` | Long context, complex reasoning, future vision |

*Deprecated models (`llama-3.3-70b-versatile`, `llama-3.1-8b-instant`, `gemini-2.5-flash`, `gemini-2.5-pro`) are intentionally excluded.*

### 3.2 Gemini 3.5+ / 4 API Contract Requirements
1. **Optional Sampling Parameters (`temperature: float | None = None`):**
   - `BaseAIProvider.stream_turn()` accepts `temperature: float | None = None`.
   - `GeminiProvider` **omits** `temperature`, `top_p`, and `top_k` from `GenerateContentConfig` when calling Gemini 3.5+/4 models (relying on model defaults as required by Gemini 3+/4).
2. **`thinking_level` instead of `thinking_budget`:**
   - Optional `thinking_level: Literal["minimal", "low", "medium", "high"] | None = None` on `GenerationOptions` / provider config.
   - Enforced per-model via `ModelSpec.supported_thinking_levels`:
     - `gemini-3.5-flash-lite`: `("minimal", "low", "medium", "high")`
     - `gemini-4-hydrogen`: `("low", "medium", "high")` *(rejects `"minimal"` or coerces with explicit validation)*
     - `gemini-3.8-flash`: `("low", "medium", "high")` *(rejects `"minimal"`)*
3. **Opaque `provider_metadata` & Monotonic Ordering for `thought_signature` Preservation:**
   - Both `Message` and `ToolCall` carry `provider_metadata: dict[str, Any] = Field(default_factory=dict)` (JSON-safe values only).
   - Every `Message` also carries `session_id: str` and a monotonic per-session integer `seq: int` (in addition to `created_at_ms`), preventing 1 ms timestamp collisions across multi-tool turns so Gemini's strict `tool_call(thought_signature) -> tool_result` replay order is guaranteed both in-memory and in Phase 4 SQLite.
   - `GeminiProvider` stores opaque per-part/per-call `thought_signature` bytes (base64-encoded string inside `provider_metadata["gemini"]["thought_signature"]`) when streaming tool calls and replays them verbatim on subsequent multi-turn function call exchanges, without leaking Gemini-specific fields into core domain models or Groq payloads. Foreign `provider_metadata` is stripped on read/projection, never by mutating stored append-only rows.
4. **JSON Schema Sanitization:**
   - Tools define argument schemas once via Pydantic v2 `BaseModel`.
   - `GeminiProvider` runs `sanitize_schema_for_gemini()` to inline `$defs`, flatten nullable `anyOf` (`[T, null]` -> `T` + `nullable: true` / optional omission), and strip unsupported JSON Schema keywords (`additionalProperties`, `title`, `default`).

### 3.3 Routing, Fallback & Cross-Provider Context Policy
- **`RoutingMode`:**
  - `manual` *(default)*: uses active provider/model chosen by user.
  - `auto`: deterministic local heuristics (zero extra LLM calls) — routes short everyday/tool-heavy prompts to Groq (`openai/gpt-oss-20b`), and long prompts / deep analysis / future multimodal attachments to Gemini (`gemini-3.5-flash-lite` or `gemini-4-hydrogen`).
- **`ContextTransferPolicy`:**
  - `ask` *(default)*: switching providers mid-thread with non-empty history emits `context.transfer_required`; UI prompts **Carry Over** vs **Start Fresh**, then resends `provider.set` with `transfer_decision`.
  - `isolated`: switching providers always resets to a fresh provider-scoped thread.
  - `carry_over`: normalized messages (stripped of foreign `provider_metadata`) transfer automatically with a UI notice.
- **Automatic `429` / Retryable Error Fallback:**
  - Only triggers **before** the first `TextDeltaEvent` has been streamed to clients (prevents mid-sentence provider splicing).
  - Unless `context_transfer_policy == "carry_over"`, fallback executes with **single-turn isolation** (forwards only the current user message, not prior thread history) and sets `fallback_used: true, context_isolated: true` on `chat.done`.

---

## 4. Core Interfaces & Extension Seams (Phases 2–6)

```text
Clients (Quickshell / champo-cli / future champo-ear & champo-ctl)
                     │  $XDG_RUNTIME_DIR/champo.sock (NDJSON v1)
                     ▼
              [ IPC Server ] ──── broadcasts FSM & turn events
                     │
                     ▼
              [ Orchestrator ] ◄──► [ AssistantState FSM ]
              /      │       \
             ▼       ▼        ▼
  [ProviderManager] [ToolRegistry] [SessionStore Protocol]
     /        \      (Tier 0/1/2)    (Phase 1: InMemory;
[Groq]      [Gemini]  + 60s Gate      Phase 4: SQLite+FTS5)
```

### Key Extension Seams (Zero-Rewrite Guarantees)
- **Phase 2 (Voice & Rust `champo-ear`):**
  - `AssistantState` already includes `LISTENING` and `SPEAKING`; Phase 1 `fsm.py` pre-allows `SPEAKING -> LISTENING` and `SPEAKING -> IDLE` so voice barge-in (`chat.cancel` interrupting TTS) drops in without FSM edits.
  - IPC server uses **per-client bounded outbound queues** (`asyncio.Queue`) so one slow/stalled socket never head-of-line blocks broadcasts, accepts `client.hello` as a Phase 1 no-op (preparing future subscription filters so `champo-ear` isn't flooded with `chat.chunk` deltas), and lets `champo-ear` connect over `champo.sock` without touching Python's core orchestrator.
  - `Orchestrator` yields complete sentences / text deltas cleanly so sentence-streamed Piper TTS can subscribe directly to `TextDeltaEvent` in Phase 2.
- **Phase 3 (Desktop Automation):**
  - New tools drop into `tools/builtin/` (or `tools/plugins/`) implementing `BaseTool` with `PermissionTier` and `required_binaries` (`hyprctl`, `firefox`, `fd`, `rg`, `ffmpeg`). Zero orchestrator changes.
- **Phase 4 (Memory — SQLite + FTS5):**
  - `SessionStore` is an async `Protocol` with explicit `Session` metadata (`id`, `provider_scope`, `created_at_ms`, `updated_at_ms`) and session-scoped methods (`get_or_create_active`, `create_session`, `get_session`, `list_messages(session_id, limit, before_seq)`, `append_message(session_id, message)`, `reset_session`). Phase 4 swaps `InMemorySessionStore` for `SqliteSessionStore` (`aiosqlite` + integer-rowid FTS5 indexing only `user`/`assistant` `content`, excluding `provider_metadata` JSON) with zero IPC or orchestrator rewrites.
- **Phase 5 (Mascot Personality & Polish):**
  - `state.changed` + `tool.status` drive Siamese cat butler animations directly in QML; optional `mood` metadata fits inside existing `state.changed` envelopes.
- **Phase 6 (Local Ollama, RAG, MCP):**
  - Ollama implements `BaseAIProvider`; MCP tools wrap cleanly as dynamic `BaseTool` entries in `ToolRegistry` (defaulting to `Tier 2` unless explicitly allowlisted).

---

## 5. Future Rust Sidecar Seam (`rust/` — Do Not Build in Phase 1)

Reserved top-level `rust/` Cargo workspace for two low-overhead native binaries speaking the exact same `$XDG_RUNTIME_DIR/champo.sock` NDJSON v1 contract:
1. **`champo-ear` (Phase 2):** Always-on Rust audio daemon (PipeWire mic capture + `oww-rs` OpenWakeWord "Hey Champo" + `silero-vad-rust` / `ort` Silero VAD) keeping 24/7 idle RAM minimal (~15–30 MB) and waking the Python backend only when speech is detected.
2. **`champo-ctl` (Optional Phase 1/2):** Sub-5ms native Rust CLI binary for Hyprland keybinds/scripts alongside Python `champo-cli`.

---

## 6. Verification & Testing Strategy

- **Fast Offline Suite (<2s):** `FakeAIProvider` in `tests/conftest.py` simulates token streaming, multi-round tool calls, Gemini `thought_signature` round-trips, and injected `429` errors over both unit tests and real ephemeral Unix sockets.
- **Live Parity Tests (`pytest -m live`):** Opt-in tests running identical `get_current_time` & `get_system_summary` tool-calling turns against both Groq (`openai/gpt-oss-20b`) and Gemini (`gemini-3.5-flash-lite`).
- **Python Environment:** Pinned to Python `3.12` via `.python-version` and `uv` to guarantee binary wheels for `pydantic-core` and future Phase 2 ONNX/audio dependencies independently of Arch's system Python (`3.14`).
