"""NDJSON v1 request models, parser, and server event builders for CHAMPO IPC."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from champo.core.errors import ChampoError, ErrorCode
from champo.core.models import (
    AssistantState,
    ContextTransferPolicy,
    Message,
    RoutingMode,
    ThinkingLevel,
    Usage,
)
from champo.tools.base import ConfirmationRequest, ToolStatusUpdate
from champo.voice.base import STTMode, TranscriptResult

PROTOCOL_VERSION: int = 1
MAX_NDJSON_LINE_BYTES: int = 1024 * 1024

ClientRole = Literal["ui", "cli", "ear", "ctl"]
TransferDecision = Literal["carry_over", "isolated"]


class ProtocolError(ChampoError):
    """Protocol parse/validation error preserving any extracted client req_id."""

    def __init__(
        self,
        message: str,
        *,
        req_id: str | None = None,
        code: ErrorCode = ErrorCode.INVALID_REQUEST,
    ) -> None:
        super().__init__(code=code, message=message, recoverable=True)
        self.req_id = req_id


class _BaseClientRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    req_id: str | None = None


class ClientHelloRequest(_BaseClientRequest):
    """Optional client capability identification (Phase 1 no-op; Phase 2+ seam)."""

    op: Literal["client.hello"]
    role: ClientRole | None = None
    subscribe: list[str] | None = None


class PingRequest(_BaseClientRequest):
    """Health/liveness ping request."""

    op: Literal["ping"]


class SnapshotGetRequest(_BaseClientRequest):
    """Request an immediate authoritative state snapshot."""

    op: Literal["snapshot.get"]


class PastedTextAttachment(BaseModel):
    """Long pasted text block grouped as a chip in the composer."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["pasted_text"] = "pasted_text"
    id: str = ""
    title: str = "Pasted text"
    content: str
    char_count: int = 0
    line_count: int = 0


class ImageAttachment(BaseModel):
    """Local image file attached to a user turn for vision analysis."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["image"] = "image"
    id: str = ""
    path: str
    mime_type: str = "image/png"
    name: str = "image.png"
    width: int = 0
    height: int = 0


ChatAttachment = Annotated[
    PastedTextAttachment | ImageAttachment,
    Field(discriminator="type"),
]


class ChatSendRequest(_BaseClientRequest):
    """Start a new assistant turn."""

    op: Literal["chat.send"]
    text: str
    session_id: str | None = None
    provider: str | None = None
    model: str | None = None
    speak_reply: bool = False
    attachments: list[ChatAttachment] = Field(default_factory=list)
    working_dir: str | None = None


class ChatCancelRequest(_BaseClientRequest):
    """Cancel the currently active turn."""

    op: Literal["chat.cancel"]
    turn_id: str | None = None


class ChatResetRequest(_BaseClientRequest):
    """Reset conversation history to a fresh active session."""

    op: Literal["chat.reset"]


class ProviderSetRequest(_BaseClientRequest):
    """Patch active provider, model, routing, fallback, or context transfer settings."""

    op: Literal["provider.set"]
    provider: str | None = None
    model: str | None = None
    routing_mode: RoutingMode | None = None
    fallback_enabled: bool | None = None
    context_transfer_policy: ContextTransferPolicy | None = None
    thinking_level: ThinkingLevel | None = None
    transfer_decision: TransferDecision | None = None

    @property
    def clear_thinking_level(self) -> bool:
        """True only when client explicitly sent 'thinking_level': null."""
        return "thinking_level" in self.model_fields_set and self.thinking_level is None


class ToolConfirmRequest(_BaseClientRequest):
    """Approve or deny a pending Tier-2 tool confirmation request."""

    op: Literal["tool.confirm"]
    confirm_id: str
    approved: bool


class VoicePttStartRequest(_BaseClientRequest):
    """Start push-to-talk microphone capture (with barge-in if speaking)."""

    op: Literal["voice.ptt_start"]


class VoicePttStopRequest(_BaseClientRequest):
    """Stop push-to-talk capture, transcribe, and start a spoken turn."""

    op: Literal["voice.ptt_stop"]


class VoiceWakeRequest(_BaseClientRequest):
    """Wake-word detection signal from champo-ear."""

    op: Literal["voice.wake"]
    wake_word: str = "hey_champo"
    confidence: float = 1.0


class VoiceSpeechEndRequest(_BaseClientRequest):
    """End-of-speech audio payload from champo-ear after VAD."""

    op: Literal["voice.speech_end"]
    audio_wav_b64: str
    duration_ms: int = 0


class VoiceSetRequest(_BaseClientRequest):
    """Patch voice settings (TTS enabled, STT mode, ducking enabled)."""

    op: Literal["voice.set"]
    tts_enabled: bool | None = None
    stt_mode: STTMode | None = None
    ducking_enabled: bool | None = None


class TtsStopRequest(_BaseClientRequest):
    """Immediately stop active TTS playback and restore PipeWire volume."""

    op: Literal["tts.stop"]


class SessionListRequest(_BaseClientRequest):
    """List persisted conversation sessions ordered by most recently updated."""

    op: Literal["session.list"]
    limit: int = Field(default=20, ge=1, le=200)


class SessionLoadRequest(_BaseClientRequest):
    """Switch the active conversation session to an existing persisted session."""

    op: Literal["session.load"]
    session_id: str


class SessionDeleteRequest(_BaseClientRequest):
    """Delete a persisted conversation session and its messages."""

    op: Literal["session.delete"]
    session_id: str


class SessionRenameRequest(_BaseClientRequest):
    """Rename a persisted conversation session."""

    op: Literal["session.rename"]
    session_id: str
    title: str


class SessionPinRequest(_BaseClientRequest):
    """Pin or unpin a persisted conversation session."""

    op: Literal["session.pin"]
    session_id: str
    pinned: bool


class VoiceSpeechPartialRequest(_BaseClientRequest):
    """Interim base64-encoded WAV snapshot from wake listener for live dictation."""

    op: Literal["voice.speech_partial"]
    audio_wav_b64: str


class VoiceEnrollSampleRequest(_BaseClientRequest):
    """Record 1 of 5 personal 'Hey Champo' wake-word voiceprint samples."""

    op: Literal["voice.enroll_sample"]
    sample_index: int = Field(ge=1, le=5)


class SfxPlayRequest(_BaseClientRequest):
    """Play a named synthesized sound effect (e.g. 'meow', 'purr')."""

    op: Literal["sfx.play"]
    name: Literal["listen", "confirm", "error", "meow", "purr"]


class VoiceEnrollClearRequest(_BaseClientRequest):
    """Clear saved personal wake-word enrollment samples."""

    op: Literal["voice.enroll_clear"]


ClientRequest = Annotated[
    ClientHelloRequest
    | PingRequest
    | SnapshotGetRequest
    | ChatSendRequest
    | ChatCancelRequest
    | ChatResetRequest
    | ProviderSetRequest
    | ToolConfirmRequest
    | VoicePttStartRequest
    | VoicePttStopRequest
    | VoiceWakeRequest
    | VoiceSpeechEndRequest
    | VoiceSpeechPartialRequest
    | VoiceSetRequest
    | TtsStopRequest
    | VoiceEnrollSampleRequest
    | VoiceEnrollClearRequest
    | SfxPlayRequest
    | SessionListRequest
    | SessionLoadRequest
    | SessionDeleteRequest
    | SessionRenameRequest
    | SessionPinRequest,
    Field(discriminator="op"),
]

_CLIENT_REQUEST_ADAPTER: TypeAdapter[ClientRequest] = TypeAdapter(ClientRequest)


def parse_client_request(raw_line: str) -> ClientRequest:
    """Parse and validate a single NDJSON request line from a client."""
    try:
        parsed: Any = json.loads(raw_line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"Malformed JSON request: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise ProtocolError("Request payload must be a JSON object.")

    raw_req_id = parsed.get("req_id")
    req_id: str | None = raw_req_id if isinstance(raw_req_id, str) else None

    if "op" not in parsed or not isinstance(parsed.get("op"), str):
        raise ProtocolError("Request must include a string 'op' field.", req_id=req_id)

    try:
        return _CLIENT_REQUEST_ADAPTER.validate_python(parsed)
    except ValidationError as exc:
        first_err = exc.errors()[0]
        loc = ".".join(str(part) for part in first_err.get("loc", ()))
        msg = first_err.get("msg", "Invalid request payload.")
        detail = f"{loc}: {msg}" if loc else msg
        raise ProtocolError(f"Invalid request: {detail}", req_id=req_id) from exc


def encode_ndjson(payload: dict[str, Any]) -> bytes:
    """Encode a dict as a single-line compact UTF-8 NDJSON frame."""
    return (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def make_response(
    req_id: str | None,
    *,
    ok: bool,
    data: dict[str, Any] | None = None,
    error: str | None = None,
    error_code: ErrorCode | str | None = None,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.2 'response' frame."""
    code_str = error_code.value if isinstance(error_code, ErrorCode) else error_code
    return {
        "type": "response",
        "req_id": req_id,
        "ok": ok,
        "data": data,
        "error": error,
        "error_code": code_str,
    }


def make_state_changed(
    *,
    state: AssistantState,
    prev_state: AssistantState,
    turn_id: str | None,
    reason: str,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.3 'state.changed' frame."""
    return {
        "type": "state.changed",
        "state": state.value,
        "prev_state": prev_state.value,
        "turn_id": turn_id,
        "reason": reason,
    }


def make_chat_chunk(
    *,
    turn_id: str,
    seq: int,
    delta: str,
    provider: str,
    model: str,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.4 'chat.chunk' frame."""
    return {
        "type": "chat.chunk",
        "turn_id": turn_id,
        "seq": seq,
        "delta": delta,
        "provider": provider,
        "model": model,
    }


def make_chat_done(
    *,
    turn_id: str,
    session_id: str,
    cancelled: bool,
    message: Message | None,
    provider: str,
    model: str,
    fallback_used: bool,
    context_isolated: bool,
    usage: Usage,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.5 'chat.done' frame."""
    return {
        "type": "chat.done",
        "turn_id": turn_id,
        "session_id": session_id,
        "cancelled": cancelled,
        "message": message.to_public_dict() if message is not None else None,
        "provider": provider,
        "model": model,
        "fallback_used": fallback_used,
        "context_isolated": context_isolated,
        "usage": {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
        },
    }


def make_context_transfer_required(
    *,
    req_id: str | None,
    session_id: str,
    from_provider: str,
    to_provider: str,
    to_model: str,
    message_count: int,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.6 'context.transfer_required' frame."""
    return {
        "type": "context.transfer_required",
        "req_id": req_id,
        "session_id": session_id,
        "from_provider": from_provider,
        "to_provider": to_provider,
        "to_model": to_model,
        "message_count": message_count,
    }


def make_provider_updated(
    *,
    active_provider: str,
    active_model: str,
    routing_mode: str,
    fallback_enabled: bool,
    context_transfer_policy: str,
    thinking_level: str | None,
    providers: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.1b 'provider.updated' frame."""
    return {
        "type": "provider.updated",
        "active_provider": active_provider,
        "active_model": active_model,
        "routing_mode": routing_mode,
        "fallback_enabled": fallback_enabled,
        "context_transfer_policy": context_transfer_policy,
        "thinking_level": thinking_level,
        "providers": providers,
    }


def make_tool_status(*, turn_id: str, update: ToolStatusUpdate) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.7 'tool.status' frame."""
    payload: dict[str, Any] = {
        "type": "tool.status",
        "turn_id": turn_id,
        "call_id": update.call_id,
        "tool_name": update.tool_name,
        "tier": int(update.tier),
        "status": update.status,
        "summary": update.summary,
        "toast": update.toast,
    }
    if update.detail:
        payload["detail"] = update.detail
    if update.output_dir:
        payload["output_dir"] = update.output_dir
    return payload


def make_tool_confirm_request(
    *,
    turn_id: str,
    request: ConfirmationRequest,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.8 'tool.confirm_request' frame."""
    return {
        "type": "tool.confirm_request",
        "confirm_id": request.confirm_id,
        "turn_id": turn_id,
        "call_id": request.call_id,
        "tool_name": request.tool_name,
        "tier": int(request.tier),
        "description": request.description,
        "arguments": request.arguments,
        "expires_at_ms": request.expires_at_ms,
        "remaining_ms": request.remaining_ms,
        "auto_open": request.auto_open,
    }


def make_error(
    *,
    code: ErrorCode,
    message: str,
    recoverable: bool,
    provider: str | None = None,
    turn_id: str | None = None,
    req_id: str | None = None,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §3.9 'error' frame."""
    return {
        "type": "error",
        "code": code.value,
        "message": message,
        "recoverable": recoverable,
        "provider": provider,
        "turn_id": turn_id,
        "req_id": req_id,
    }


def make_voice_wake(wake_word: str, confidence: float) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §4.2 'voice.wake' frame."""
    return {
        "type": "voice.wake",
        "wake_word": wake_word,
        "confidence": confidence,
    }


def make_voice_partial(text: str, engine: str) -> dict[str, Any]:
    """Build a 'voice.partial' live dictation preview frame."""
    return {
        "type": "voice.partial",
        "text": text,
        "engine": engine,
    }


def make_voice_transcript(result: TranscriptResult) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §4.2 'voice.transcript' frame."""
    return {
        "type": "voice.transcript",
        "text": result.text,
        "engine": result.engine,
        "language": result.language,
        "duration_ms": result.duration_ms,
    }


def make_tts_speaking(
    *,
    turn_id: str | None,
    speaking: bool,
    sentence: str,
) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §4.2 'tts.speaking' frame."""
    return {
        "type": "tts.speaking",
        "turn_id": turn_id,
        "speaking": speaking,
        "sentence": sentence,
    }


def make_tts_level(level: float) -> dict[str, Any]:
    """Build a lightweight 'tts.level' frame carrying live playback amplitude [0.0..1.0]."""
    clamped = max(0.0, min(1.0, float(level)))
    return {
        "type": "tts.level",
        "level": round(clamped, 3),
    }


def make_voice_updated(voice_status: dict[str, Any]) -> dict[str, Any]:
    """Build a SOCKET_CONTRACT.md §4.2 'voice.updated' frame."""
    return {
        "type": "voice.updated",
        "tts_enabled": bool(voice_status["tts_enabled"]),
        "stt_mode": str(voice_status["stt_mode"]),
        "ducking_enabled": bool(voice_status["ducking_enabled"]),
        "listening": bool(voice_status["listening"]),
        "speaking": bool(voice_status["speaking"]),
        "stt_engines": dict(voice_status["stt_engines"]),
        "tts_available": bool(voice_status["tts_available"]),
    }
