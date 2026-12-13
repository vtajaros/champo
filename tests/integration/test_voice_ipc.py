"""End-to-end voice & TTS integration tests over real ephemeral Unix domain sockets."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

from champo.__main__ import build_runtime
from champo.config import ChampoConfig
from champo.core.fsm import AssistantFSM
from champo.core.models import Usage
from champo.core.orchestrator import Orchestrator
from champo.ipc.protocol import MAX_NDJSON_LINE_BYTES, encode_ndjson
from champo.ipc.server import ChampoIPCServer
from champo.providers.manager import ProviderManager
from champo.security.secrets import SecretStore
from champo.storage.session import InMemorySessionStore
from champo.tools.builtin import register_builtin_tools
from champo.tools.registry import ConfirmationGate, ToolRegistry
from champo.voice.base import (
    AudioCaptureBackend,
    AudioDucker,
    BaseSTTEngine,
    BaseTTSEngine,
    STTMode,
    TranscriptResult,
)
from champo.voice.capture import pcm16_to_wav
from champo.voice.manager import VoiceController
from champo.voice.stt import STTManager
from tests.conftest import FakeAIProvider, ScriptedResponse


class _RawClient:
    """Minimal Unix socket NDJSON helper for voice IPC tests."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, socket_path: Path) -> _RawClient:
        reader, writer = await asyncio.open_unix_connection(
            str(socket_path),
            limit=MAX_NDJSON_LINE_BYTES,
        )
        return cls(reader, writer)

    async def send(self, payload: dict[str, Any]) -> None:
        self.writer.write(encode_ndjson(payload))
        await self.writer.drain()

    async def recv(self, timeout_sec: float = 2.0) -> dict[str, Any]:
        line = await asyncio.wait_for(self.reader.readline(), timeout=timeout_sec)
        assert line, "Unexpected EOF from IPC server"
        parsed: dict[str, Any] = json.loads(line.decode("utf-8"))
        return parsed

    async def recv_until(
        self,
        predicate: Any,
        *,
        timeout_sec: float = 3.0,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            assert remaining > 0, f"Timed out waiting for event; received={events}"
            evt = await self.recv(timeout_sec=remaining)
            events.append(evt)
            if predicate(evt):
                return events

    async def close(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()


class _FakeRecorder(AudioCaptureBackend):
    def __init__(self) -> None:
        self.active = False
        self.aborted = False

    def is_available(self) -> bool:
        return True

    async def start(self) -> None:
        self.active = True
        self.aborted = False

    async def stop(self) -> bytes:
        self.active = False
        return pcm16_to_wav(b"\x00\x01" * 160)

    async def abort(self) -> None:
        self.active = False
        self.aborted = True


class _FakeSTTEngine(BaseSTTEngine):
    def __init__(
        self,
        engine_id: str,
        *,
        available: bool = True,
        text: str = "What time is it?",
        language: str | None = "en",
        duration_ms: int = 120,
    ) -> None:
        self.engine_id = engine_id
        self._available = available
        self.text = text
        self.language = language
        self.duration_ms = duration_ms

    async def is_available(self) -> bool:
        return self._available

    async def transcribe(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
    ) -> TranscriptResult:
        assert wav_bytes.startswith(b"RIFF")
        return TranscriptResult(
            text=self.text,
            engine=self.engine_id,
            language=language or self.language,
            duration_ms=self.duration_ms,
        )


class _FakeTTSEngine(BaseTTSEngine):
    def __init__(
        self,
        *,
        available: bool = True,
        block_event: asyncio.Event | None = None,
    ) -> None:
        self._available = available
        self._block_event = block_event
        self.spoken: list[str] = []
        self.stop_calls: int = 0
        self.started_event = asyncio.Event()

    def is_available(self) -> bool:
        return self._available

    async def speak_sentence(self, text: str) -> None:
        self.spoken.append(text)
        self.started_event.set()
        if self._block_event is not None:
            await self._block_event.wait()
        else:
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        self.stop_calls += 1
        if self._block_event is not None:
            self._block_event.set()


class _FakeDucker(AudioDucker):
    def __init__(self) -> None:
        self.duck_calls: list[float] = []
        self.restore_calls: int = 0

    async def duck(self, factor: float = 0.25) -> None:
        self.duck_calls.append(factor)

    async def restore(self) -> None:
        self.restore_calls += 1


def _make_voice_stack(
    socket_path: Path,
    secret_store: SecretStore,
    *,
    groq_responses: list[ScriptedResponse] | None = None,
    transcript_text: str = "What time is it?",
    tts_block_event: asyncio.Event | None = None,
    with_voice: bool = True,
) -> tuple[
    Orchestrator,
    ChampoIPCServer,
    _FakeRecorder,
    _FakeTTSEngine,
    _FakeDucker,
]:
    config = ChampoConfig(socket_path=socket_path)
    groq = FakeAIProvider("groq", responses=groq_responses or [])
    gemini = FakeAIProvider("gemini", responses=[])
    manager = ProviderManager(
        providers={"groq": groq, "gemini": gemini},
        secret_store=secret_store,
        active_provider="groq",
    )
    registry = ToolRegistry()
    register_builtin_tools(registry)

    recorder = _FakeRecorder()
    stt = STTManager(
        local=_FakeSTTEngine("whisper.cpp", available=False),
        groq=_FakeSTTEngine("groq", available=True, text=transcript_text),
        mode=STTMode.AUTO,
    )
    tts = _FakeTTSEngine(available=True, block_event=tts_block_event)
    ducker = _FakeDucker()
    voice_controller: VoiceController | None = (
        VoiceController(
            recorder=recorder,
            stt_manager=stt,
            tts_engine=tts,
            ducker=ducker,
            tts_enabled=True,
            ducking_enabled=True,
        )
        if with_voice
        else None
    )

    orchestrator = Orchestrator(
        config=config,
        fsm=AssistantFSM(),
        provider_manager=manager,
        tool_registry=registry,
        session_store=InMemorySessionStore(),
        confirmation_gate=ConfirmationGate(),
        voice_controller=voice_controller,
    )
    server = ChampoIPCServer(orchestrator=orchestrator, socket_path=socket_path)
    orchestrator.set_event_sink(server)
    return orchestrator, server, recorder, tts, ducker


async def test_voice_ptt_full_flow_transcript_chunks_tts_and_done(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, tts, ducker = _make_voice_stack(
        sock,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(
                text_chunks=["Good morning, sir. ", "It is 09:36."],
                usage=Usage(prompt_tokens=20, completion_tokens=8),
            )
        ],
        transcript_text="What time is it?",
    )
    await server.start()
    try:
        client = await _RawClient.connect(sock)
        try:
            snap = await client.recv()
            assert snap["type"] == "snapshot"
            assert snap["voice"] == {
                "tts_enabled": True,
                "stt_mode": "auto",
                "ducking_enabled": True,
                "listening": False,
                "speaking": False,
                "stt_engines": {"local": False, "groq": True},
                "tts_available": True,
            }

            # Start PTT -> LISTENING
            await client.send({"op": "voice.ptt_start", "req_id": "v1"})
            start_events = await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "v1"
            )
            resp1 = start_events[-1]
            assert resp1["ok"] is True
            assert resp1["data"] == {"listening": True}
            assert any(
                e["type"] == "state.changed"
                and e["prev_state"] == "IDLE"
                and e["state"] == "LISTENING"
                for e in start_events
            )
            assert any(
                e["type"] == "voice.updated" and e["listening"] is True for e in start_events
            )

            # Stop PTT -> transcript -> streaming chunks -> TTS speaking -> chat.done -> IDLE
            await client.send({"op": "voice.ptt_stop", "req_id": "v2"})
            all_events: list[dict[str, Any]] = []
            seen_done = False
            seen_tts_end = False
            seen_final_idle = False
            deadline = asyncio.get_running_loop().time() + 3.0
            while not (seen_done and seen_tts_end and seen_final_idle):
                remaining = deadline - asyncio.get_running_loop().time()
                assert remaining > 0, f"Timed out waiting for voice turn; events={all_events}"
                evt = await client.recv(timeout_sec=remaining)
                all_events.append(evt)
                if evt["type"] == "chat.done":
                    seen_done = True
                if evt["type"] == "tts.speaking" and evt["speaking"] is False:
                    seen_tts_end = True
                if (
                    evt["type"] == "state.changed"
                    and evt["prev_state"] == "SPEAKING"
                    and evt["state"] == "IDLE"
                ):
                    seen_final_idle = True

            resp2 = next(
                e for e in all_events if e["type"] == "response" and e.get("req_id") == "v2"
            )
            assert resp2["ok"] is True
            assert resp2["data"]["text"] == "What time is it?"
            assert resp2["data"]["engine"] == "groq"
            turn_id = resp2["data"]["turn_id"]
            assert isinstance(turn_id, str)
            assert isinstance(resp2["data"]["session_id"], str)

            transcript_evts = [e for e in all_events if e["type"] == "voice.transcript"]
            assert len(transcript_evts) == 1
            assert transcript_evts[0]["text"] == "What time is it?"
            assert transcript_evts[0]["engine"] == "groq"

            chunks = [e["delta"] for e in all_events if e["type"] == "chat.chunk"]
            assert "".join(chunks) == "Good morning, sir. It is 09:36."

            speaking_true = [
                e for e in all_events if e["type"] == "tts.speaking" and e["speaking"] is True
            ]
            assert len(speaking_true) >= 1
            assert all(e["turn_id"] == turn_id for e in speaking_true)
            assert tts.spoken == ["Good morning, sir.", "It is 9 36 AM."]
            assert len(ducker.duck_calls) == 1
            assert ducker.restore_calls >= 1
        finally:
            await client.close()
    finally:
        await server.stop()


async def test_voice_ptt_empty_transcript_returns_idle_without_turn(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, _, _ = _make_voice_stack(
        sock,
        fake_secret_store,
        transcript_text="   ",
    )
    await server.start()
    try:
        client = await _RawClient.connect(sock)
        try:
            assert (await client.recv())["type"] == "snapshot"
            await client.send({"op": "voice.ptt_start", "req_id": "e1"})
            await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "e1"
            )

            await client.send({"op": "voice.ptt_stop", "req_id": "e2"})
            stop_events = await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "e2"
            )
            resp = stop_events[-1]
            assert resp["ok"] is True
            assert resp["data"] == {
                "text": "",
                "engine": "groq",
                "turn_id": None,
                "session_id": None,
            }
            assert not any(e["type"] == "voice.transcript" for e in stop_events)
            assert any(
                e["type"] == "state.changed"
                and e["prev_state"] == "LISTENING"
                and e["state"] == "IDLE"
                for e in stop_events
            )
        finally:
            await client.close()
    finally:
        await server.stop()


async def test_tts_stop_and_barge_in_while_speaking(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    # Part 1: tts.stop interrupts SPEAKING -> IDLE
    sock1 = tmp_path / "champo1.sock"
    block1 = asyncio.Event()
    _, server1, _, tts1, ducker1 = _make_voice_stack(
        sock1,
        fake_secret_store,
        groq_responses=[ScriptedResponse(text_chunks=["This is a long spoken reply."])],
        transcript_text="Tell me a story",
        tts_block_event=block1,
    )
    await server1.start()
    try:
        client = await _RawClient.connect(sock1)
        try:
            assert (await client.recv())["type"] == "snapshot"
            await client.send({"op": "voice.ptt_start", "req_id": "s1"})
            await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "s1"
            )
            await client.send({"op": "voice.ptt_stop", "req_id": "s2"})
            await client.recv_until(
                lambda e: e.get("type") == "tts.speaking" and e.get("speaking") is True
            )

            await client.send({"op": "tts.stop", "req_id": "s3"})
            stop_events = await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "s3"
            )
            assert stop_events[-1]["ok"] is True
            assert stop_events[-1]["data"] == {"stopped": True}
            assert tts1.stop_calls >= 1
            assert ducker1.restore_calls >= 1
            assert any(
                e["type"] == "state.changed" and e["state"] == "IDLE" for e in stop_events
            )
        finally:
            await client.close()
    finally:
        await server1.stop()

    # Part 2: voice.ptt_start barge-in transitions SPEAKING -> LISTENING directly
    sock2 = tmp_path / "champo2.sock"
    block2 = asyncio.Event()
    _, server2, recorder2, tts2, ducker2 = _make_voice_stack(
        sock2,
        fake_secret_store,
        groq_responses=[ScriptedResponse(text_chunks=["Speaking sentence one."])],
        transcript_text="Start speaking",
        tts_block_event=block2,
    )
    await server2.start()
    try:
        client = await _RawClient.connect(sock2)
        try:
            assert (await client.recv())["type"] == "snapshot"
            await client.send({"op": "voice.ptt_start", "req_id": "b1"})
            await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "b1"
            )
            await client.send({"op": "voice.ptt_stop", "req_id": "b2"})
            await client.recv_until(
                lambda e: e.get("type") == "state.changed" and e.get("state") == "SPEAKING"
            )
            await asyncio.wait_for(tts2.started_event.wait(), timeout=2.0)

            # Barge-in!
            await client.send({"op": "voice.ptt_start", "req_id": "b3"})
            barge_events = await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "b3"
            )
            assert barge_events[-1]["ok"] is True
            assert barge_events[-1]["data"] == {"listening": True}
            assert tts2.stop_calls >= 1
            assert ducker2.restore_calls >= 1
            assert any(
                e["type"] == "state.changed"
                and e["prev_state"] == "SPEAKING"
                and e["state"] == "LISTENING"
                for e in barge_events
            )

            # Cancel while LISTENING aborts capture and returns to IDLE.
            await client.send({"op": "chat.cancel", "req_id": "b4"})
            cancel_events = await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "b4"
            )
            assert cancel_events[-1]["ok"] is True
            assert cancel_events[-1]["data"] == {"cancelled": True}
            assert recorder2.aborted is True
            assert any(
                e["type"] == "state.changed"
                and e["prev_state"] == "LISTENING"
                and e["state"] == "IDLE"
                for e in cancel_events
            )
        finally:
            await client.close()
    finally:
        await server2.stop()


async def test_voice_set_broadcasts_voice_updated_and_updates_snapshot(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo.sock"
    _, server, _, _, _ = _make_voice_stack(sock, fake_secret_store)
    await server.start()
    try:
        c1 = await _RawClient.connect(sock)
        c2 = await _RawClient.connect(sock)
        try:
            assert (await c1.recv())["type"] == "snapshot"
            assert (await c2.recv())["type"] == "snapshot"

            await c1.send(
                {
                    "op": "voice.set",
                    "req_id": "vs1",
                    "tts_enabled": False,
                    "stt_mode": "groq",
                    "ducking_enabled": False,
                }
            )
            c1_evts, c2_evts = await asyncio.gather(
                c1.recv_until(
                    lambda e: e.get("type") == "response" and e.get("req_id") == "vs1"
                ),
                c2.recv_until(lambda e: e.get("type") == "voice.updated"),
            )
            resp = c1_evts[-1]
            assert resp["ok"] is True
            assert resp["data"]["tts_enabled"] is False
            assert resp["data"]["stt_mode"] == "groq"
            assert resp["data"]["ducking_enabled"] is False

            updated = c2_evts[-1]
            assert updated == {
                "type": "voice.updated",
                "tts_enabled": False,
                "stt_mode": "groq",
                "ducking_enabled": False,
                "listening": False,
                "speaking": False,
                "stt_engines": {"local": False, "groq": True},
                "tts_available": True,
            }

            await c1.send({"op": "snapshot.get", "req_id": "vs2"})
            snap_evts = await c1.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "vs2"
            )
            snap = next(e for e in snap_evts if e["type"] == "snapshot")
            assert snap["voice"]["tts_enabled"] is False
            assert snap["voice"]["stt_mode"] == "groq"
            assert snap["voice"]["ducking_enabled"] is False
        finally:
            await c1.close()
            await c2.close()
    finally:
        await server.stop()


async def test_voice_ops_return_not_found_when_voice_disabled_and_busy_while_processing(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    # 1) No VoiceController configured -> NOT_FOUND & safe default voice snapshot
    sock_no_voice = tmp_path / "no_voice.sock"
    _, server_nv, _, _, _ = _make_voice_stack(sock_no_voice, fake_secret_store, with_voice=False)
    await server_nv.start()
    try:
        client = await _RawClient.connect(sock_no_voice)
        try:
            snap = await client.recv()
            assert snap["voice"] == {
                "tts_enabled": False,
                "stt_mode": "auto",
                "ducking_enabled": False,
                "listening": False,
                "speaking": False,
                "stt_engines": {"local": False, "groq": False},
                "tts_available": False,
            }
            voice_ops = ("voice.ptt_start", "voice.ptt_stop", "voice.set", "tts.stop")
            for idx, op in enumerate(voice_ops):
                req_id = f"nv{idx}"
                await client.send({"op": op, "req_id": req_id})
                evts = await client.recv_until(
                    lambda e, rid=req_id: e.get("type") == "response" and e.get("req_id") == rid
                )
                assert evts[-1]["ok"] is False
                assert evts[-1]["error_code"] == "NOT_FOUND"
        finally:
            await client.close()
    finally:
        await server_nv.stop()

    # 2) BUSY when PTT requested during PROCESSING
    sock_busy = tmp_path / "busy.sock"
    _, server_busy, _, _, _ = _make_voice_stack(
        sock_busy,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(
                text_chunks=["Wait...", " still thinking."],
                chunk_delay_sec=0.15,
            )
        ],
    )
    await server_busy.start()
    try:
        client = await _RawClient.connect(sock_busy)
        try:
            assert (await client.recv())["type"] == "snapshot"
            await client.send({"op": "chat.send", "req_id": "m1", "text": "Hold"})
            await client.recv_until(lambda e: e.get("type") == "chat.chunk")

            await client.send({"op": "voice.ptt_start", "req_id": "m2"})
            busy_evts = await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "m2"
            )
            assert busy_evts[-1]["ok"] is False
            assert busy_evts[-1]["error_code"] == "BUSY"

            await client.recv_until(lambda e: e.get("type") == "chat.done")
        finally:
            await client.close()
    finally:
        await server_busy.stop()


def test_build_runtime_wires_voice_controller_from_config(tmp_path: Path) -> None:
    cfg = ChampoConfig(
        socket_path=tmp_path / "runtime.sock",
        tts_enabled=False,
        stt_mode=STTMode.LOCAL,
        ducking_enabled=False,
    )
    orchestrator, _, _ = build_runtime(cfg)
    assert orchestrator.voice_controller is not None
    assert orchestrator.voice_controller.tts_enabled is False
    assert orchestrator.voice_controller.stt_mode is STTMode.LOCAL
    assert orchestrator.voice_controller.ducking_enabled is False


async def test_voice_wake_from_idle_and_barge_in_broadcasts_voice_wake(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo_wake.sock"
    block = asyncio.Event()
    _, server, _, tts, ducker = _make_voice_stack(
        sock,
        fake_secret_store,
        groq_responses=[ScriptedResponse(text_chunks=["Long spoken response."])],
        transcript_text="Speak now",
        tts_block_event=block,
    )
    await server.start()
    try:
        ear = await _RawClient.connect(sock)
        ui = await _RawClient.connect(sock)
        try:
            assert (await ear.recv())["type"] == "snapshot"
            assert (await ui.recv())["type"] == "snapshot"

            # 1) voice.wake from IDLE -> LISTENING + broadcast voice.wake to UI
            await ear.send(
                {
                    "op": "voice.wake",
                    "req_id": "w1",
                    "wake_word": "hey_champo",
                    "confidence": 0.92,
                }
            )
            ear_evts, ui_evts = await asyncio.gather(
                ear.recv_until(lambda e: e.get("type") == "response" and e.get("req_id") == "w1"),
                ui.recv_until(lambda e: e.get("type") == "voice.wake"),
            )
            resp = ear_evts[-1]
            assert resp["ok"] is True
            assert resp["data"] == {
                "listening": True,
                "wake_word": "hey_champo",
                "confidence": 0.92,
            }
            assert ui_evts[-1] == {
                "type": "voice.wake",
                "wake_word": "hey_champo",
                "confidence": 0.92,
            }
            assert any(
                e["type"] == "state.changed"
                and e["prev_state"] == "IDLE"
                and e["state"] == "LISTENING"
                for e in ui_evts
            )

            # 2) Enter SPEAKING via voice.speech_end, then barge-in with voice.wake
            wav_b64 = base64.b64encode(pcm16_to_wav(b"\x00\x01" * 160)).decode("ascii")
            await ear.send(
                {
                    "op": "voice.speech_end",
                    "req_id": "w2",
                    "audio_wav_b64": wav_b64,
                    "duration_ms": 900,
                }
            )
            await asyncio.wait_for(tts.started_event.wait(), timeout=2.0)
            await ui.recv_until(
                lambda e: e.get("type") == "state.changed" and e.get("state") == "SPEAKING"
            )

            await ear.send(
                {
                    "op": "voice.wake",
                    "req_id": "w3",
                    "wake_word": "hey_champo",
                    "confidence": 0.97,
                }
            )
            barge_ear, barge_ui = await asyncio.gather(
                ear.recv_until(lambda e: e.get("type") == "response" and e.get("req_id") == "w3"),
                ui.recv_until(
                    lambda e: e.get("type") == "voice.wake" and e.get("confidence") == 0.97
                ),
            )
            assert barge_ear[-1]["ok"] is True
            assert tts.stop_calls >= 1
            assert ducker.restore_calls >= 1
            assert any(
                e["type"] == "state.changed"
                and e["prev_state"] == "SPEAKING"
                and e["state"] == "LISTENING"
                for e in barge_ui
            )
        finally:
            await ear.close()
            await ui.close()
    finally:
        await server.stop()


async def test_voice_speech_end_valid_wav_and_invalid_base64(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo_speech_end.sock"
    _, server, _, tts, _ = _make_voice_stack(
        sock,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(
                text_chunks=["Good evening, sir. ", "All systems nominal."],
                usage=Usage(prompt_tokens=15, completion_tokens=7),
            )
        ],
        transcript_text="System status?",
    )
    await server.start()
    try:
        client = await _RawClient.connect(sock)
        try:
            assert (await client.recv())["type"] == "snapshot"

            # Invalid base64 -> INVALID_REQUEST
            await client.send(
                {
                    "op": "voice.speech_end",
                    "req_id": "se-bad",
                    "audio_wav_b64": "not valid base64!!!",
                    "duration_ms": 500,
                }
            )
            bad_evts = await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "se-bad"
            )
            assert bad_evts[-1]["ok"] is False
            assert bad_evts[-1]["error_code"] == "INVALID_REQUEST"

            # Valid wake + speech_end -> voice.transcript -> spoken turn + chat.done
            await client.send({"op": "voice.wake", "req_id": "se-wake"})
            await client.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "se-wake"
            )

            wav_b64 = base64.b64encode(pcm16_to_wav(b"\x00\x01" * 160)).decode("ascii")
            await client.send(
                {
                    "op": "voice.speech_end",
                    "req_id": "se-ok",
                    "audio_wav_b64": wav_b64,
                    "duration_ms": 1400,
                }
            )
            all_events: list[dict[str, Any]] = []
            seen_done = False
            seen_resp = False
            seen_final_idle = False
            deadline = asyncio.get_running_loop().time() + 3.0
            while not (seen_done and seen_resp and seen_final_idle):
                remaining = deadline - asyncio.get_running_loop().time()
                assert remaining > 0, f"Timed out; received={all_events}"
                evt = await client.recv(timeout_sec=remaining)
                all_events.append(evt)
                if evt["type"] == "chat.done":
                    seen_done = True
                if evt["type"] == "response" and evt.get("req_id") == "se-ok":
                    seen_resp = True
                if (
                    evt["type"] == "state.changed"
                    and evt["prev_state"] == "SPEAKING"
                    and evt["state"] == "IDLE"
                ):
                    seen_final_idle = True

            resp = next(
                e for e in all_events if e["type"] == "response" and e.get("req_id") == "se-ok"
            )
            assert resp["ok"] is True
            assert resp["data"]["text"] == "System status?"
            assert resp["data"]["engine"] == "groq"
            assert isinstance(resp["data"]["turn_id"], str)
            assert any(
                e["type"] == "voice.transcript" and e["text"] == "System status?"
                for e in all_events
            )
            assert tts.spoken == ["Good evening, sir.", "All systems nominal."]
        finally:
            await client.close()
    finally:
        await server.stop()


async def test_client_hello_subscription_filtering(
    tmp_path: Path,
    fake_secret_store: SecretStore,
) -> None:
    sock = tmp_path / "champo_sub.sock"
    _, server, _, _, _ = _make_voice_stack(
        sock,
        fake_secret_store,
        groq_responses=[
            ScriptedResponse(text_chunks=["Delta one. ", "Delta two."]),
            ScriptedResponse(text_chunks=["Unfiltered reply."]),
        ],
    )
    await server.start()
    try:
        ear = await _RawClient.connect(sock)
        ui = await _RawClient.connect(sock)
        try:
            assert (await ear.recv())["type"] == "snapshot"
            assert (await ui.recv())["type"] == "snapshot"

            # Subscribe ear only to state.changed and tts.speaking
            await ear.send(
                {
                    "op": "client.hello",
                    "req_id": "h1",
                    "role": "ear",
                    "subscribe": ["state.changed", "tts.speaking"],
                }
            )
            hello_evts = await ear.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "h1"
            )
            assert hello_evts[-1]["ok"] is True
            assert hello_evts[-1]["data"] == {"protocol_version": 1, "role": "ear"}

            # Trigger a multi-chunk chat turn from UI
            await ui.send({"op": "chat.send", "req_id": "c1", "text": "Hello"})
            ui_evts = await ui.recv_until(lambda e: e.get("type") == "chat.done")
            assert any(e["type"] == "chat.chunk" for e in ui_evts)

            # Send ping on ear to act as a fence so all preceding broadcasts are flushed
            await ear.send({"op": "ping", "req_id": "p1"})
            ear_evts = await ear.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "p1"
            )
            assert ear_evts[-1]["ok"] is True
            assert ear_evts[-1]["data"]["pong"] is True
            assert any(e["type"] == "state.changed" for e in ear_evts)
            assert not any(e["type"] == "chat.chunk" for e in ear_evts)
            assert not any(e["type"] == "chat.done" for e in ear_evts)

            # Clear subscription filter with subscribe: null -> now receives chat.chunk
            await ear.send(
                {
                    "op": "client.hello",
                    "req_id": "h2",
                    "role": "ear",
                    "subscribe": None,
                }
            )
            await ear.recv_until(
                lambda e: e.get("type") == "response" and e.get("req_id") == "h2"
            )

            await ui.send({"op": "chat.send", "req_id": "c2", "text": "Second"})
            ear_evts2 = await ear.recv_until(lambda e: e.get("type") == "chat.done")
            assert any(e["type"] == "chat.chunk" for e in ear_evts2)
        finally:
            await ear.close()
            await ui.close()
    finally:
        await server.stop()
