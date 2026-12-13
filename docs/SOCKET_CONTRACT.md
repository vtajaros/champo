# CHAMPO — Unix Domain Socket NDJSON Contract (v1)

**Socket Path:** `$XDG_RUNTIME_DIR/champo.sock` (fallback: `/run/user/<uid>/champo.sock`)  
**Permissions:** `0600` (owner read/write only)  
**Framing:** NDJSON — one compact UTF-8 JSON object per line terminated by `\n` (max line length: `1 MiB`; server configures `asyncio.start_unix_server(..., limit=1024 * 1024)` to prevent `LimitOverrunError`). Compatible with Quickshell `Quickshell.Io.Socket` + `SplitParser { splitMarker: "\n" }`, Python `asyncio`, and future Rust `champo-ear` / `champo-ctl`.  
**Concurrency & Backpressure:** Multi-client broadcast hub with **per-client bounded outbound queues** (e.g., max 256 frames per client; slow/dead sockets are dropped without head-of-line blocking healthy clients). Multiple clients (Quickshell, `champo-cli`, future `champo-ctl` / `champo-ear`) may stay connected simultaneously.

---

## 1. Envelope Conventions

### Client -> Server (`op`)
Every request MUST include `"op"` (string) and SHOULD include `"req_id"` (client-scoped correlation string, e.g. `"qs-1"` or `"cli-4"`).

```json
{"op": "<operation>", "req_id": "qs-1", ...}
```

### Server -> Client (`type`)
Every message includes `"type"` (string).
- Direct command acknowledgements use `"type": "response"` echoing `"req_id"`.
- Unsolicited / broadcast state & streaming events use domain-specific `"type"` values.
- Clients MUST ignore unknown `"type"` values and unknown optional fields for forward compatibility (Phases 2–6).

### Connection Handshake
Immediately upon client connect (without waiting for a request), the server pushes a bounded `"snapshot"` event so reconnecting UIs recover exact truth with zero polling. Because events may arrive interleaved with command replies, clients MUST correlate replies by matching `msg.type === "response" && msg.req_id === reqId`.

---

## 2. Client -> Server Operations (`op`)

### 2.0 `client.hello` *(Phase 1 lightweight no-op; Phase 2+ subscription seam)*
```json
{"op": "client.hello", "req_id": "ctl-1", "role": "ui", "subscribe": null}
```
- `role`: `"ui" | "cli" | "ear" | "ctl"` (optional).
- `subscribe`: reserved for Phase 2+ event filtering (e.g., `champo-ear` subscribing only to `state.changed` / `tts.*`).
- Response `data`: `{"protocol_version": 1, "role": "ui"}`.

### 2.1 `ping`
```json
{"op": "ping", "req_id": "qs-1"}
```
Response `data`: `{"pong": true, "server_time_ms": 1797125091000}`

### 2.2 `snapshot.get`
```json
{"op": "snapshot.get", "req_id": "qs-2"}
```
Triggers a `"snapshot"` push to the requesting client plus `"response"` `ok: true`.

### 2.3 `chat.send`
Starts a new user turn. Rejected (`ok: false`, error `"BUSY"`) if another turn is currently active.

```json
{
  "op": "chat.send",
  "req_id": "qs-3",
  "text": "What time is it and how is my system doing?",
  "session_id": null,
  "provider": null,
  "model": null
}
```
- `session_id`: optional; defaults to active session.
- `provider` / `model`: optional per-turn override. If `provider` differs from the active session's provider while `context_transfer_policy != "carry_over"`, the per-turn override executes with **single-turn isolation** (sends only the current turn message, sets `context_isolated: true` on `chat.done`) so history is never silently leaked across providers.
- Response `data`: `{"turn_id": "turn_01", "session_id": "sess_01"}`.

### 2.4 `chat.cancel`
Aborts the currently running turn (cancels in-flight provider stream, denies any pending Tier-2 confirmation, and in Phase 2 interrupts `SPEAKING` / TTS barge-in).

```json
{"op": "chat.cancel", "req_id": "qs-4", "turn_id": "turn_01"}
```
- `turn_id`: optional; if omitted, cancels whichever turn is active.

### 2.5 `chat.reset`
Clears active conversation and starts a fresh session. Rejected (`ok: false`, error `"BUSY"`) while `active_turn_id != null`.

```json
{"op": "chat.reset", "req_id": "qs-5"}
```
Response `data`: `{"session_id": "sess_02"}`, followed by a broadcast `"snapshot"`.

### 2.6 `provider.set`
Updates active provider, model, routing mode, fallback flag, or context transfer policy. Rejected (`ok: false`, error `"BUSY"`) while `active_turn_id != null` so active tool loops cannot mutate provider/session state mid-flight. All fields except `"op"` are optional patch fields.

```json
{
  "op": "provider.set",
  "req_id": "qs-6",
  "provider": "gemini",
  "model": "gemini-3.5-flash-lite",
  "routing_mode": "manual",
  "fallback_enabled": true,
  "context_transfer_policy": "ask",
  "thinking_level": "minimal",
  "transfer_decision": null
}
```
- `provider`: `"groq" | "gemini"`
- `model`: must exist in the selected provider's catalog.
  - Groq catalog: `["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]` (default: `"openai/gpt-oss-20b"`)
  - Gemini catalog: `["gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.8-flash"]` (default: `"gemini-3.5-flash-lite"`)
- `thinking_level`: `"minimal" | "low" | "medium" | "high" | null` (`"minimal"` is valid only on `gemini-3.5-flash-lite`; server returns `ok: false`, error `"INVALID_REQUEST"` if invalid for target model).
- `transfer_decision`: `"carry_over" | "isolated" | null`. If switching providers mid-thread while `context_transfer_policy == "ask"` and `transfer_decision` is `null`, the server does NOT switch yet; it returns `ok: true, data: {"pending_transfer": true}` and unicasts `"context.transfer_required"` (with `req_id` and `session_id`) to the requesting client.
- When `provider.set` succeeds (and does not reset the session), the server broadcasts a lightweight `"provider.updated"` event instead of rebroadcasting full message history. (If `transfer_decision == "isolated"` creates a new session, the server broadcasts `"snapshot"`.)

### 2.7 `tool.confirm`
Resolves a pending Tier-2 confirmation request. Idempotent: the first valid resolution wins; subsequent calls for the same `confirm_id` return `ok: false, error: "NOT_FOUND"`.

```json
{
  "op": "tool.confirm",
  "req_id": "qs-7",
  "confirm_id": "cf_01",
  "approved": true
}
```

---

## 3. Server -> Client Events (`type`)

### 3.1 `snapshot`
Pushed immediately on connect, on `snapshot.get`, and after session resets. `messages` is bounded to the most recent `50` messages (`has_more_messages` + `oldest_seq` reserve clean Phase 4 pagination).

```json
{
  "type": "snapshot",
  "protocol_version": 1,
  "server_time_ms": 1797125091000,
  "state": "IDLE",
  "session_id": "sess_01",
  "active_turn_id": null,
  "active_turn": null,
  "active_provider": "groq",
  "active_model": "openai/gpt-oss-20b",
  "routing_mode": "manual",
  "fallback_enabled": true,
  "context_transfer_policy": "ask",
  "thinking_level": null,
  "providers": [
    {
      "id": "groq",
      "label": "Groq",
      "has_key": true,
      "default_model": "openai/gpt-oss-20b",
      "models": [
        {"id": "openai/gpt-oss-20b", "supported_thinking_levels": []},
        {"id": "openai/gpt-oss-120b", "supported_thinking_levels": []},
        {"id": "qwen/qwen3.8-27b", "supported_thinking_levels": []}
      ]
    },
    {
      "id": "gemini",
      "label": "Google Gemini",
      "has_key": true,
      "default_model": "gemini-3.5-flash-lite",
      "models": [
        {"id": "gemini-3.5-flash-lite", "supported_thinking_levels": ["minimal", "low", "medium", "high"]},
        {"id": "gemini-4-hydrogen", "supported_thinking_levels": ["low", "medium", "high"]},
        {"id": "gemini-3.8-flash", "supported_thinking_levels": ["low", "medium", "high"]}
      ]
    }
  ],
  "messages": [
    {
      "id": "msg_01",
      "seq": 1,
      "role": "user",
      "content": "Hello Champo",
      "provider": null,
      "model": null,
      "created_at_ms": 1797125080000
    }
  ],
  "has_more_messages": false,
  "oldest_seq": 1,
  "pending_confirmations": [],
  "usage_session": {
    "requests": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "by_provider": {
      "groq": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
      "gemini": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0}
    }
  }
}
```
- **Mid-turn reconnect (`active_turn`):** If a client connects mid-stream, `active_turn` is `{"turn_id": "turn_01", "provider": "groq", "model": "openai/gpt-oss-20b", "partial_text": "...", "last_seq": 12}` so the UI renders already-emitted text seamlessly and appends subsequent `chat.chunk` events with `seq > last_seq`.
- **`pending_confirmations[*]`:** Each entry uses the exact `tool.confirm_request` object schema minus `"type"`, plus `"remaining_ms"` (computed from `max(0, expires_at_ms - server_time_ms)`) so reconnected clients display accurate countdowns without local clock skew.
- *Security invariant: `providers[*]` exposes `has_key: bool` ONLY — never raw keys, prefixes, or key material. `provider_metadata` (such as Gemini `thought_signature`) is internal to the backend and omitted from IPC `messages`.*

### 3.1b `provider.updated`
Lightweight broadcast emitted on non-resetting `provider.set` mutations (avoids rebroadcasting full chat history).
```json
{
  "type": "provider.updated",
  "active_provider": "gemini",
  "active_model": "gemini-3.5-flash-lite",
  "routing_mode": "manual",
  "fallback_enabled": true,
  "context_transfer_policy": "ask",
  "thinking_level": "minimal",
  "providers": []
}
```

### 3.2 `response`
```json
{
  "type": "response",
  "req_id": "qs-3",
  "ok": true,
  "data": {"turn_id": "turn_01", "session_id": "sess_01"},
  "error": null,
  "error_code": null
}
```
When `ok` is `false`, `error_code` uses the unified `UPPER_SNAKE_CASE` taxonomy from §3.9 (`BUSY`, `INVALID_REQUEST`, `NOT_FOUND`, etc.) and `error` carries a human-readable message.

### 3.3 `state.changed`
Broadcast whenever the backend FSM transitions.

```json
{
  "type": "state.changed",
  "state": "PROCESSING",
  "prev_state": "IDLE",
  "turn_id": "turn_01",
  "reason": "streaming_response"
}
```
Allowed `state` values: `"IDLE" | "LISTENING" | "PROCESSING" | "SPEAKING" | "EXECUTING" | "ERROR"`.

### 3.4 `chat.chunk`
Streamed assistant text token delta. Clients should accumulate deltas into a dedicated live stream buffer and commit to message history on `chat.done`.

```json
{
  "type": "chat.chunk",
  "turn_id": "turn_01",
  "seq": 1,
  "delta": "Good morning, sir. ",
  "provider": "groq",
  "model": "openai/gpt-oss-20b"
}
```

### 3.5 `chat.done`
Signals completion (or cancellation) of a turn. `message` is `null` if cancelled or failed before any assistant text was committed.

```json
{
  "type": "chat.done",
  "turn_id": "turn_01",
  "session_id": "sess_01",
  "cancelled": false,
  "message": {
    "id": "msg_02",
    "seq": 2,
    "role": "assistant",
    "content": "Good morning, sir. It is 09:36.",
    "provider": "groq",
    "model": "openai/gpt-oss-20b",
    "created_at_ms": 1797125092400
  },
  "provider": "groq",
  "model": "openai/gpt-oss-20b",
  "fallback_used": false,
  "context_isolated": false,
  "usage": {"prompt_tokens": 112, "completion_tokens": 14}
}
```

### 3.6 `context.transfer_required`
Unicast to the requesting client when switching providers mid-conversation under `context_transfer_policy == "ask"`.

```json
{
  "type": "context.transfer_required",
  "req_id": "qs-6",
  "session_id": "sess_01",
  "from_provider": "groq",
  "to_provider": "gemini",
  "to_model": "gemini-3.5-flash-lite",
  "message_count": 4
}
```

### 3.7 `tool.status`
Lifecycle event for Tier 0, Tier 1, and Tier 2 tool invocations.

```json
{
  "type": "tool.status",
  "turn_id": "turn_01",
  "call_id": "call_01",
  "tool_name": "get_current_time",
  "tier": 0,
  "status": "succeeded",
  "summary": "2026-12-13 09:36:20 +08:00",
  "toast": false
}
```
- `status`: `"running" | "awaiting_confirm" | "succeeded" | "denied" | "failed" | "timed_out"`
- `toast`: `true` for Tier 1 reversible actions (and Tier 2 final outcomes); `false` for Tier 0 silent read-only tools.

### 3.8 `tool.confirm_request`
Emitted when a Tier-2 tool pauses awaiting explicit user approval.

```json
{
  "type": "tool.confirm_request",
  "confirm_id": "cf_01",
  "turn_id": "turn_01",
  "call_id": "call_02",
  "tool_name": "dry_run_admin_action",
  "tier": 2,
  "description": "Dev-only dry-run tool to verify Tier-2 approval flow.",
  "arguments": {"target": "cache"},
  "expires_at_ms": 1797125151000,
  "remaining_ms": 60000,
  "auto_open": true
}
```
If no `tool.confirm` arrives before `expires_at_ms` (default 60 seconds), the backend fails closed (`status: "timed_out"`), returns a denied `ToolResult` to the model, and resumes/completes the turn cleanly.

### 3.9 `error`
Normalized recoverable or fatal error broadcast.

```json
{
  "type": "error",
  "code": "RATE_LIMIT",
  "message": "Groq rate limit reached; fell back to Gemini (current turn isolated).",
  "recoverable": true,
  "provider": "groq",
  "turn_id": "turn_01",
  "req_id": null
}
```
Standard `code` values: `AUTH`, `RATE_LIMIT`, `CONTEXT_LENGTH`, `BAD_REQUEST`, `TOOL_SCHEMA`, `NETWORK`, `TIMEOUT`, `INVALID_REQUEST`, `NOT_FOUND`, `BUSY`, `UNKNOWN`.

---

## 4. Phase 2 Voice & TTS Operations / Events (Active in Phase 2A)

### 4.1 Client -> Server (`op`)
- `voice.ptt_start`: `{"op": "voice.ptt_start", "req_id": "qs-8"}` — begins PipeWire mic capture (`LISTENING`); if currently `SPEAKING`, immediately stops TTS (barge-in) and transitions `SPEAKING -> LISTENING`.
- `voice.ptt_stop`: `{"op": "voice.ptt_stop", "req_id": "qs-9"}` — stops capture, transcribes via `STTManager` (`whisper.cpp` primary / Groq `whisper-large-v3-turbo` fallback), emits `voice.transcript`, and starts a spoken chat turn if non-empty.
- `voice.wake`: `{"op": "voice.wake", "req_id": "ear-1", "wake_word": "hey_champo", "confidence": 0.92}` — emitted by `champo-ear` on wake-word detection; stops active TTS if `SPEAKING` (barge-in), transitions FSM to `LISTENING`, and broadcasts `voice.wake` so the UI opens.
- `voice.speech_end`: `{"op": "voice.speech_end", "req_id": "ear-2", "audio_wav_b64": "<base64-wav>", "duration_ms": 2100}` — emitted by `champo-ear` after VAD end-of-speech; decodes WAV, runs `STTManager.transcribe(...)`, broadcasts `voice.transcript`, and starts a spoken turn (`speak_reply=true`).
- `voice.set`: `{"op": "voice.set", "req_id": "qs-10", "tts_enabled": true, "stt_mode": "auto", "ducking_enabled": true}` — patches voice settings (`stt_mode`: `"auto" | "local" | "groq"`). Broadcasts `voice.updated`.
- `tts.stop`: `{"op": "tts.stop", "req_id": "qs-11"}` — immediately interrupts active Piper TTS playback, restores PipeWire volume, and transitions `SPEAKING -> IDLE`.

### 4.2 Server -> Client (`type`)
- `voice.wake`: `{"type": "voice.wake", "wake_word": "hey_champo", "confidence": 0.92}`
- `voice.transcript`: `{"type": "voice.transcript", "text": "What time is it?", "engine": "groq", "language": "en", "duration_ms": 1420}`
- `tts.speaking`: `{"type": "tts.speaking", "turn_id": "turn_01", "speaking": true, "sentence": "Good morning, sir."}`
- `voice.updated`: `{"type": "voice.updated", "tts_enabled": true, "stt_mode": "auto", "ducking_enabled": true, "listening": false, "speaking": false, "stt_engines": {"local": false, "groq": true}, "tts_available": true}`

`snapshot` also includes `"voice": { ... }` matching the `voice.updated` payload shape (minus `"type"`).

### 4.3 `client.hello` Event Subscription Filtering (Active in Phase 2B)
When a client sends `client.hello` with a non-null `"subscribe": ["state.changed", "tts.speaking"]` list, the server filters future broadcast events to only those `"type"` values (always delivering `"response"` replies to the requesting client) so 24/7 sidecars like `champo-ear` are never woken by high-rate `chat.chunk` streams.

### 4.4 Reserved Phase 4–6 Namespaces
- `session.*` (`session.list`, `session.load`, `session.delete`) — Phase 4 SQLite + FTS5
