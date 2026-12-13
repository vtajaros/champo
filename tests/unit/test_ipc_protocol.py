"""Unit tests for CHAMPO NDJSON v1 IPC protocol parsing and event builders."""

from __future__ import annotations

import json

import pytest

from champo.core.errors import ChampoError, ErrorCode
from champo.core.models import (
    AssistantState,
    ContextTransferPolicy,
    Message,
    PermissionTier,
    Role,
    RoutingMode,
    ThinkingLevel,
    Usage,
)
from champo.ipc.protocol import (
    MAX_NDJSON_LINE_BYTES,
    ChatCancelRequest,
    ChatResetRequest,
    ChatSendRequest,
    ClientHelloRequest,
    PingRequest,
    ProtocolError,
    ProviderSetRequest,
    SnapshotGetRequest,
    ToolConfirmRequest,
    encode_ndjson,
    make_chat_chunk,
    make_chat_done,
    make_context_transfer_required,
    make_error,
    make_provider_updated,
    make_response,
    make_state_changed,
    make_tool_confirm_request,
    make_tool_status,
    parse_client_request,
)
from champo.tools.base import ConfirmationRequest, ToolStatusUpdate


def test_max_ndjson_line_bytes_is_one_mib() -> None:
    assert MAX_NDJSON_LINE_BYTES == 1024 * 1024


def test_parse_all_eight_client_operations() -> None:
    hello = parse_client_request(
        json.dumps({"op": "client.hello", "req_id": "c1", "role": "ui", "subscribe": None})
    )
    assert isinstance(hello, ClientHelloRequest)
    assert hello.req_id == "c1"
    assert hello.role == "ui"

    ping = parse_client_request(json.dumps({"op": "ping", "req_id": "c2"}))
    assert isinstance(ping, PingRequest)
    assert ping.req_id == "c2"

    snap = parse_client_request(json.dumps({"op": "snapshot.get", "req_id": "c3"}))
    assert isinstance(snap, SnapshotGetRequest)

    send = parse_client_request(
        json.dumps(
            {
                "op": "chat.send",
                "req_id": "c4",
                "text": "Hello",
                "session_id": "sess_1",
                "provider": "groq",
                "model": "openai/gpt-oss-20b",
            }
        )
    )
    assert isinstance(send, ChatSendRequest)
    assert send.text == "Hello"
    assert send.provider == "groq"

    cancel = parse_client_request(
        json.dumps({"op": "chat.cancel", "req_id": "c5", "turn_id": "turn_1"})
    )
    assert isinstance(cancel, ChatCancelRequest)
    assert cancel.turn_id == "turn_1"

    reset = parse_client_request(json.dumps({"op": "chat.reset", "req_id": "c6"}))
    assert isinstance(reset, ChatResetRequest)

    prov = parse_client_request(
        json.dumps(
            {
                "op": "provider.set",
                "req_id": "c7",
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "routing_mode": "auto",
                "fallback_enabled": False,
                "context_transfer_policy": "isolated",
                "thinking_level": "minimal",
                "transfer_decision": "carry_over",
            }
        )
    )
    assert isinstance(prov, ProviderSetRequest)
    assert prov.routing_mode is RoutingMode.AUTO
    assert prov.context_transfer_policy is ContextTransferPolicy.ISOLATED
    assert prov.thinking_level is ThinkingLevel.MINIMAL
    assert prov.transfer_decision == "carry_over"

    confirm = parse_client_request(
        json.dumps(
            {"op": "tool.confirm", "req_id": "c8", "confirm_id": "cf_1", "approved": True}
        )
    )
    assert isinstance(confirm, ToolConfirmRequest)
    assert confirm.confirm_id == "cf_1"
    assert confirm.approved is True


def test_provider_set_distinguishes_explicit_null_thinking_level_from_omitted() -> None:
    omitted = parse_client_request(json.dumps({"op": "provider.set", "provider": "gemini"}))
    assert isinstance(omitted, ProviderSetRequest)
    assert omitted.thinking_level is None
    assert "thinking_level" not in omitted.model_fields_set
    assert omitted.clear_thinking_level is False

    explicit_null = parse_client_request(
        json.dumps({"op": "provider.set", "provider": "gemini", "thinking_level": None})
    )
    assert isinstance(explicit_null, ProviderSetRequest)
    assert explicit_null.thinking_level is None
    assert "thinking_level" in explicit_null.model_fields_set
    assert explicit_null.clear_thinking_level is True

    explicit_value = parse_client_request(
        json.dumps({"op": "provider.set", "thinking_level": "low"})
    )
    assert isinstance(explicit_value, ProviderSetRequest)
    assert explicit_value.thinking_level is ThinkingLevel.LOW
    assert explicit_value.clear_thinking_level is False


@pytest.mark.parametrize(
    ("raw_line", "expected_req_id"),
    [
        ("{not-json", None),
        ("[]", None),
        ('"just a string"', None),
        (json.dumps({"req_id": "r1"}), "r1"),
        (json.dumps({"op": "unknown.op", "req_id": "r2"}), "r2"),
        (json.dumps({"op": "chat.send", "req_id": "r3"}), "r3"),
        (json.dumps({"op": "tool.confirm", "req_id": "r4", "confirm_id": "cf_1"}), "r4"),
        (json.dumps({"op": "provider.set", "req_id": "r5", "thinking_level": "ultra"}), "r5"),
    ],
)
def test_parse_invalid_requests_raise_invalid_request_and_preserve_req_id(
    raw_line: str,
    expected_req_id: str | None,
) -> None:
    with pytest.raises(ChampoError) as exc_info:
        parse_client_request(raw_line)
    err = exc_info.value
    assert err.code is ErrorCode.INVALID_REQUEST
    assert isinstance(err, ProtocolError)
    assert err.req_id == expected_req_id


def test_encode_ndjson_is_compact_single_line_utf8() -> None:
    payload = {"type": "chat.chunk", "delta": "Line 1\nLine 2 — café", "seq": 1}
    encoded = encode_ndjson(payload)
    assert encoded.endswith(b"\n")
    body = encoded[:-1]
    assert b"\n" not in body
    assert b"\r" not in body
    assert b": " not in body
    assert b", " not in body
    decoded = json.loads(body.decode("utf-8"))
    assert decoded == payload


def test_server_event_builders_match_socket_contract_shapes() -> None:
    resp = make_response("qs-1", ok=True, data={"pong": True})
    assert resp == {
        "type": "response",
        "req_id": "qs-1",
        "ok": True,
        "data": {"pong": True},
        "error": None,
        "error_code": None,
    }

    err_resp = make_response("qs-2", ok=False, error="Busy", error_code=ErrorCode.BUSY)
    assert err_resp == {
        "type": "response",
        "req_id": "qs-2",
        "ok": False,
        "data": None,
        "error": "Busy",
        "error_code": "BUSY",
    }

    state_evt = make_state_changed(
        state=AssistantState.PROCESSING,
        prev_state=AssistantState.IDLE,
        turn_id="turn_1",
        reason="streaming_response",
    )
    assert state_evt == {
        "type": "state.changed",
        "state": "PROCESSING",
        "prev_state": "IDLE",
        "turn_id": "turn_1",
        "reason": "streaming_response",
    }

    chunk_evt = make_chat_chunk(
        turn_id="turn_1",
        seq=3,
        delta="Hi",
        provider="groq",
        model="openai/gpt-oss-20b",
    )
    assert chunk_evt == {
        "type": "chat.chunk",
        "turn_id": "turn_1",
        "seq": 3,
        "delta": "Hi",
        "provider": "groq",
        "model": "openai/gpt-oss-20b",
    }

    msg = Message(
        id="msg_1",
        session_id="sess_1",
        seq=2,
        role=Role.ASSISTANT,
        content="Hello",
        provider="groq",
        model="openai/gpt-oss-20b",
        created_at_ms=1000,
        provider_metadata={"gemini": {"thought_signature": "secret"}},
    )
    done_evt = make_chat_done(
        turn_id="turn_1",
        session_id="sess_1",
        cancelled=False,
        message=msg,
        provider="groq",
        model="openai/gpt-oss-20b",
        fallback_used=False,
        context_isolated=True,
        usage=Usage(prompt_tokens=10, completion_tokens=5),
    )
    assert done_evt["type"] == "chat.done"
    assert done_evt["message"] == msg.to_public_dict()
    assert "provider_metadata" not in done_evt["message"]
    assert done_evt["usage"] == {"prompt_tokens": 10, "completion_tokens": 5}
    assert done_evt["context_isolated"] is True

    transfer_evt = make_context_transfer_required(
        req_id="qs-6",
        session_id="sess_1",
        from_provider="groq",
        to_provider="gemini",
        to_model="gemini-3.5-flash-lite",
        message_count=4,
    )
    assert transfer_evt == {
        "type": "context.transfer_required",
        "req_id": "qs-6",
        "session_id": "sess_1",
        "from_provider": "groq",
        "to_provider": "gemini",
        "to_model": "gemini-3.5-flash-lite",
        "message_count": 4,
    }

    prov_evt = make_provider_updated(
        active_provider="gemini",
        active_model="gemini-3.5-flash-lite",
        routing_mode="manual",
        fallback_enabled=True,
        context_transfer_policy="ask",
        thinking_level="minimal",
        providers=[],
    )
    assert prov_evt == {
        "type": "provider.updated",
        "active_provider": "gemini",
        "active_model": "gemini-3.5-flash-lite",
        "routing_mode": "manual",
        "fallback_enabled": True,
        "context_transfer_policy": "ask",
        "thinking_level": "minimal",
        "providers": [],
    }

    status_evt = make_tool_status(
        turn_id="turn_1",
        update=ToolStatusUpdate(
            call_id="call_1",
            tool_name="get_current_time",
            tier=PermissionTier.READ_ONLY,
            status="succeeded",
            summary="12:00",
            toast=False,
        ),
    )
    assert status_evt == {
        "type": "tool.status",
        "turn_id": "turn_1",
        "call_id": "call_1",
        "tool_name": "get_current_time",
        "tier": 0,
        "status": "succeeded",
        "summary": "12:00",
        "toast": False,
    }

    confirm_evt = make_tool_confirm_request(
        turn_id="turn_1",
        request=ConfirmationRequest(
            confirm_id="cf_1",
            call_id="call_2",
            tool_name="dry_run_admin_action",
            tier=PermissionTier.DESTRUCTIVE,
            description="Test",
            arguments={"target": "cache"},
            expires_at_ms=2000,
            remaining_ms=1000,
            auto_open=True,
        ),
    )
    assert confirm_evt == {
        "type": "tool.confirm_request",
        "confirm_id": "cf_1",
        "turn_id": "turn_1",
        "call_id": "call_2",
        "tool_name": "dry_run_admin_action",
        "tier": 2,
        "description": "Test",
        "arguments": {"target": "cache"},
        "expires_at_ms": 2000,
        "remaining_ms": 1000,
        "auto_open": True,
    }

    error_evt = make_error(
        code=ErrorCode.RATE_LIMIT,
        message="Rate limited",
        recoverable=True,
        provider="groq",
        turn_id="turn_1",
    )
    assert error_evt == {
        "type": "error",
        "code": "RATE_LIMIT",
        "message": "Rate limited",
        "recoverable": True,
        "provider": "groq",
        "turn_id": "turn_1",
        "req_id": None,
    }


def test_parse_phase2_voice_requests_and_build_voice_events() -> None:
    from champo.ipc.protocol import (
        TtsStopRequest,
        VoicePttStartRequest,
        VoicePttStopRequest,
        VoiceSetRequest,
        make_tts_speaking,
        make_voice_transcript,
        make_voice_updated,
    )
    from champo.voice.base import STTMode, TranscriptResult

    ptt_start = parse_client_request(json.dumps({"op": "voice.ptt_start", "req_id": "v1"}))
    assert isinstance(ptt_start, VoicePttStartRequest)
    assert ptt_start.req_id == "v1"

    ptt_stop = parse_client_request(json.dumps({"op": "voice.ptt_stop", "req_id": "v2"}))
    assert isinstance(ptt_stop, VoicePttStopRequest)
    assert ptt_stop.req_id == "v2"

    vset = parse_client_request(
        json.dumps(
            {
                "op": "voice.set",
                "req_id": "v3",
                "tts_enabled": False,
                "stt_mode": "groq",
                "ducking_enabled": True,
            }
        )
    )
    assert isinstance(vset, VoiceSetRequest)
    assert vset.tts_enabled is False
    assert vset.stt_mode is STTMode.GROQ
    assert vset.ducking_enabled is True

    tts_stop = parse_client_request(json.dumps({"op": "tts.stop", "req_id": "v4"}))
    assert isinstance(tts_stop, TtsStopRequest)
    assert tts_stop.req_id == "v4"

    with pytest.raises(ProtocolError) as exc_info:
        parse_client_request(json.dumps({"op": "voice.set", "req_id": "v5", "stt_mode": "invalid"}))
    assert exc_info.value.code is ErrorCode.INVALID_REQUEST
    assert exc_info.value.req_id == "v5"

    transcript_evt = make_voice_transcript(
        TranscriptResult(
            text="What time is it?",
            engine="groq",
            language="en",
            duration_ms=1420,
        )
    )
    assert transcript_evt == {
        "type": "voice.transcript",
        "text": "What time is it?",
        "engine": "groq",
        "language": "en",
        "duration_ms": 1420,
    }

    speaking_evt = make_tts_speaking(
        turn_id="turn_01",
        speaking=True,
        sentence="Good morning, sir.",
    )
    assert speaking_evt == {
        "type": "tts.speaking",
        "turn_id": "turn_01",
        "speaking": True,
        "sentence": "Good morning, sir.",
    }

    updated_evt = make_voice_updated(
        {
            "tts_enabled": True,
            "stt_mode": "auto",
            "ducking_enabled": True,
            "listening": False,
            "speaking": False,
            "stt_engines": {"local": False, "groq": True},
            "tts_available": True,
        }
    )
    assert updated_evt == {
        "type": "voice.updated",
        "tts_enabled": True,
        "stt_mode": "auto",
        "ducking_enabled": True,
        "listening": False,
        "speaking": False,
        "stt_engines": {"local": False, "groq": True},
        "tts_available": True,
    }


def test_parse_phase2b_voice_wake_speech_end_and_build_wake_event() -> None:
    from champo.ipc.protocol import (
        VoiceSpeechEndRequest,
        VoiceWakeRequest,
        make_voice_wake,
    )

    wake_default = parse_client_request(json.dumps({"op": "voice.wake", "req_id": "ear-1"}))
    assert isinstance(wake_default, VoiceWakeRequest)
    assert wake_default.req_id == "ear-1"
    assert wake_default.wake_word == "hey_champo"
    assert wake_default.confidence == 1.0

    wake_custom = parse_client_request(
        json.dumps(
            {
                "op": "voice.wake",
                "req_id": "ear-2",
                "wake_word": "hey_champo",
                "confidence": 0.92,
            }
        )
    )
    assert isinstance(wake_custom, VoiceWakeRequest)
    assert wake_custom.confidence == 0.92

    speech_end = parse_client_request(
        json.dumps(
            {
                "op": "voice.speech_end",
                "req_id": "ear-3",
                "audio_wav_b64": "UklGRg==",
                "duration_ms": 2100,
            }
        )
    )
    assert isinstance(speech_end, VoiceSpeechEndRequest)
    assert speech_end.req_id == "ear-3"
    assert speech_end.audio_wav_b64 == "UklGRg=="
    assert speech_end.duration_ms == 2100

    speech_end_default_dur = parse_client_request(
        json.dumps({"op": "voice.speech_end", "audio_wav_b64": "UklGRg=="})
    )
    assert isinstance(speech_end_default_dur, VoiceSpeechEndRequest)
    assert speech_end_default_dur.duration_ms == 0

    with pytest.raises(ProtocolError) as exc_info:
        parse_client_request(json.dumps({"op": "voice.speech_end", "req_id": "ear-4"}))
    assert exc_info.value.code is ErrorCode.INVALID_REQUEST
    assert exc_info.value.req_id == "ear-4"

    wake_evt = make_voice_wake("hey_champo", 0.92)
    assert wake_evt == {
        "type": "voice.wake",
        "wake_word": "hey_champo",
        "confidence": 0.92,
    }
