"""Offline unit tests for CHAMPO Phase 2A voice pipeline."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from champo.core.errors import ChampoError, ErrorCode
from champo.security.secrets import SecretStore
from champo.voice.base import (
    AudioCaptureBackend,
    AudioDucker,
    BaseSTTEngine,
    BaseTTSEngine,
    STTMode,
    TranscriptResult,
)
from champo.voice.capture import PipeWireRecorder, pcm16_to_wav
from champo.voice.ducking import PipeWireDucker
from champo.voice.manager import VoiceController
from champo.voice.stt import GroqWhisperSTTEngine, STTManager, WhisperCppSTTEngine
from champo.voice.tts import PiperTTSEngine

# ---------------------------------------------------------------------------
# Fakes for offline testing (zero audio hardware required)
# ---------------------------------------------------------------------------


class _FakeStreamReader:
    def __init__(self, chunks: list[bytes], *, hold_open: bool = False) -> None:
        self._chunks = list(chunks)
        self._hold_open = hold_open
        self._closed = asyncio.Event()

    def close(self) -> None:
        self._closed.set()

    async def read(self, _n: int = -1) -> bytes:
        if self._chunks:
            await asyncio.sleep(0)
            return self._chunks.pop(0)
        if self._hold_open and not self._closed.is_set():
            await self._closed.wait()
        return b""


class _FakeStreamWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


class _FakeProcess:
    def __init__(
        self,
        *,
        stdout_chunks: list[bytes] | None = None,
        hold_open: bool = False,
        returncode: int = 0,
        wait_delay: float = 0.0,
    ) -> None:
        self.stdin = _FakeStreamWriter()
        self.stdout = _FakeStreamReader(stdout_chunks or [], hold_open=hold_open)
        self.returncode: int | None = None
        self._final_rc = returncode
        self._wait_delay = wait_delay
        self.terminated = False
        self.killed = False
        self._done = asyncio.Event()
        if not hold_open and wait_delay == 0.0:
            self._done.set()

    def terminate(self) -> None:
        self.terminated = True
        self.stdout.close()
        self.returncode = self._final_rc
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.stdout.close()
        self.returncode = -9
        self._done.set()

    async def wait(self) -> int:
        if self._wait_delay > 0 and not self._done.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._done.wait(), timeout=self._wait_delay)
        else:
            await self._done.wait()
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode


class _FakeSTTEngine(BaseSTTEngine):
    def __init__(
        self,
        engine_id: str,
        *,
        available: bool = True,
        text: str = "hello champo",
        fail_with: Exception | None = None,
    ) -> None:
        self.engine_id = engine_id
        self.available = available
        self.text = text
        self.fail_with = fail_with
        self.calls: list[bytes] = []

    async def is_available(self) -> bool:
        return self.available

    async def transcribe(
        self, wav_bytes: bytes, *, language: str | None = None
    ) -> TranscriptResult:
        self.calls.append(wav_bytes)
        if self.fail_with is not None:
            raise self.fail_with
        return TranscriptResult(
            text=self.text,
            engine=self.engine_id,
            language=language or "en",
            duration_ms=120,
        )


class _FakeTTSEngine(BaseTTSEngine):
    def __init__(self, *, available: bool = True, speak_delay: float = 0.0) -> None:
        self.available = available
        self.speak_delay = speak_delay
        self.spoken: list[str] = []
        self.stop_calls: int = 0
        self._cancel_event = asyncio.Event()
        self.started_speaking = asyncio.Event()

    def is_available(self) -> bool:
        return self.available

    async def speak_sentence(self, text: str) -> None:
        self._cancel_event.clear()
        self.spoken.append(text)
        self.started_speaking.set()
        if self.speak_delay > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._cancel_event.wait(), timeout=self.speak_delay)

    async def stop(self) -> None:
        self.stop_calls += 1
        self._cancel_event.set()


class _FakeRecorder(AudioCaptureBackend):
    def __init__(self, wav_bytes: bytes | None = None) -> None:
        self._wav = wav_bytes if wav_bytes is not None else pcm16_to_wav(b"\x00\x01" * 160)
        self.started = False
        self.aborted = False

    def is_available(self) -> bool:
        return True

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> bytes:
        self.started = False
        return self._wav

    async def abort(self) -> None:
        self.started = False
        self.aborted = True


class _FakeDucker(AudioDucker):
    def __init__(self) -> None:
        self.events: list[str] = []

    async def duck(self, factor: float = 0.25) -> None:
        self.events.append(f"duck:{factor}")

    async def restore(self) -> None:
        self.events.append("restore")


# ---------------------------------------------------------------------------
# 1. Capture tests
# ---------------------------------------------------------------------------


def test_pcm16_to_wav_produces_valid_16khz_mono_riff_wav() -> None:
    pcm = b"\x01\x02" * 320
    wav_bytes = pcm16_to_wav(pcm, sample_rate=16000, channels=1)

    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.readframes(wf.getnframes()) == pcm


async def test_pipewire_recorder_start_stop_returns_wav() -> None:
    spawned_cmds: list[tuple[str, ...]] = []
    proc = _FakeProcess(stdout_chunks=[b"\x10\x00" * 100, b"\x20\x00" * 100], hold_open=True)

    async def factory(*cmd: str, **_kwargs: Any) -> _FakeProcess:
        spawned_cmds.append(cmd)
        return proc

    recorder = PipeWireRecorder(process_factory=factory)
    assert recorder.is_available() is True

    await recorder.start()
    await asyncio.sleep(0.01)
    wav_bytes = await recorder.stop()

    assert proc.terminated is True
    assert spawned_cmds[0][:8] == (
        "pw-record",
        "--raw",
        "--format",
        "s16",
        "--rate",
        "16000",
        "--channels",
        "1",
    )
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getframerate() == 16000
        assert wf.readframes(wf.getnframes()) == (b"\x10\x00" * 100 + b"\x20\x00" * 100)


async def test_pipewire_recorder_caps_max_duration_and_aborts_cleanly() -> None:
    # 0.01s at 16kHz mono s16le = 320 bytes max
    big_chunk = b"\x01\x02" * 1000
    proc = _FakeProcess(stdout_chunks=[big_chunk], hold_open=True)

    async def factory(*_cmd: str, **_kwargs: Any) -> _FakeProcess:
        return proc

    recorder = PipeWireRecorder(max_duration_sec=0.01, process_factory=factory)
    await recorder.start()
    await asyncio.sleep(0.02)
    wav_bytes = await recorder.stop()

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
        assert len(frames) <= 320

    # Abort path when active and when idle
    proc2 = _FakeProcess(stdout_chunks=[b"\x01\x02" * 10], hold_open=True)

    async def factory2(*_cmd: str, **_kwargs: Any) -> _FakeProcess:
        return proc2

    recorder2 = PipeWireRecorder(process_factory=factory2)
    await recorder2.start()
    await recorder2.abort()
    assert proc2.terminated or proc2.killed
    # Idempotent abort when idle
    await recorder2.abort()


# ---------------------------------------------------------------------------
# 2. Ducking tests
# ---------------------------------------------------------------------------


_SAMPLE_PACTL_OUTPUT = """\
Sink Input #41
\tDriver: PipeWire
\tVolume: front-left: 52428 /  80% / -5.81 dB,   front-right: 52428 /  80% / -5.81 dB
\tProperties:
\t\tapplication.name = "Spotify"
\t\tapplication.process.binary = "spotify"

Sink Input #42
\tDriver: PipeWire
\tVolume: front-left: 65536 / 100% / 0.00 dB
\tProperties:
\t\tapplication.name = "pw-play"
\t\tapplication.process.binary = "pw-play"

Sink Input #43
\tDriver: PipeWire
\tVolume: front-left: 39321 /  60% / -13.31 dB
\tProperties:
\t\tapplication.name = "CHAMPO Assistant"
\t\tapplication.process.binary = "piper"

Sink Input #44
\tDriver: PipeWire
\tVolume: front-left: 6553 /  10% / -60.00 dB
\tProperties:
\t\tapplication.name = "Firefox"
\t\tapplication.process.binary = "firefox"
"""


async def test_pipewire_ducker_ducks_media_skips_champo_and_restores() -> None:
    commands: list[list[str]] = []

    async def runner(cmd: Sequence[str]) -> tuple[int, str, str]:
        cmd_list = list(cmd)
        commands.append(cmd_list)
        if cmd_list[:3] == ["pactl", "list", "sink-inputs"]:
            return (0, _SAMPLE_PACTL_OUTPUT, "")
        # Simulate sink-input #44 exiting before restore
        if cmd_list == ["pactl", "set-sink-input-volume", "44", "10%"]:
            return (1, "", "No such entity")
        return (0, "", "")

    ducker = PipeWireDucker(runner=runner)
    await ducker.duck(factor=0.25)
    # Idempotent second duck should not re-query or re-duck
    await ducker.duck(factor=0.25)

    set_cmds = [c for c in commands if c[:2] == ["pactl", "set-sink-input-volume"]]
    # Spotify (#41): 80% * 0.25 = 20%; Firefox (#44): max(5, int(10 * 0.25)) = 5%
    # pw-play (#42) and piper/CHAMPO (#43) MUST be skipped.
    assert ["pactl", "set-sink-input-volume", "41", "20%"] in set_cmds
    assert ["pactl", "set-sink-input-volume", "44", "5%"] in set_cmds
    assert all(c[2] not in ("42", "43") for c in set_cmds)

    await ducker.restore()
    # Second restore should be a safe no-op
    before_second = len(commands)
    await ducker.restore()
    assert len(commands) == before_second

    restore_cmds = [c for c in commands if c[:2] == ["pactl", "set-sink-input-volume"]]
    assert ["pactl", "set-sink-input-volume", "41", "80%"] in restore_cmds
    assert ["pactl", "set-sink-input-volume", "44", "10%"] in restore_cmds


async def test_pipewire_ducker_restores_recreated_firefox_stream_and_persists(
    tmp_path: Path,
) -> None:
    initial_list = """Sink Input #44
\tDriver: PipeWire
\tVolume: front-left: 65536 / 100% / 0.00 dB
\tProperties:
\t\tapplication.name = "Firefox"
\t\tapplication.process.binary = "firefox"
"""
    # Firefox destroyed #44 and created #99 inheriting PipeWire's ducked 25% volume
    recreated_list = """Sink Input #99
\tDriver: PipeWire
\tVolume: front-left: 16384 /  25% / -36.00 dB
\tProperties:
\t\tapplication.name = "Firefox"
\t\tapplication.process.binary = "firefox"
"""
    state_file = tmp_path / "champo_duck_state.json"
    commands: list[list[str]] = []
    phase = {"step": "initial"}

    async def runner(cmd: Sequence[str]) -> tuple[int, str, str]:
        cmd_list = list(cmd)
        commands.append(cmd_list)
        if cmd_list[:3] == ["pactl", "list", "sink-inputs"]:
            return (0, initial_list if phase["step"] == "initial" else recreated_list, "")
        if cmd_list == ["pactl", "set-sink-input-volume", "44", "100%"]:
            return (1, "", "No such entity")
        return (0, "", "")

    ducker = PipeWireDucker(runner=runner, state_path=state_file)
    await ducker.duck(factor=0.25)
    assert state_file.is_file()

    # Simulate daemon restart with a fresh ducker instance & recreated Firefox stream #99
    phase["step"] = "recreated"
    restarted_ducker = PipeWireDucker(runner=runner, state_path=state_file)
    await restarted_ducker.restore()

    assert not state_file.exists()
    assert ["pactl", "set-sink-input-volume", "99", "100%"] in commands


# ---------------------------------------------------------------------------
# 3. STT tests
# ---------------------------------------------------------------------------


async def test_whisper_cpp_engine_runs_cli_and_cleans_temp_file(tmp_path: Path) -> None:
    model_file = tmp_path / "ggml-base.bin"
    model_file.write_bytes(b"fake-model")
    captured_tmp_paths: list[Path] = []

    async def runner(cmd: Sequence[str]) -> tuple[int, str, str]:
        f_idx = list(cmd).index("-f")
        wav_path = Path(cmd[f_idx + 1])
        captured_tmp_paths.append(wav_path)
        assert await asyncio.to_thread(wav_path.is_file)
        return (0, "  Kumusta Champo  \n", "")

    engine = WhisperCppSTTEngine(
        model_path=model_file,
        binary="whisper-cli",
        runner=runner,
    )
    assert await engine.is_available() is True

    result = await engine.transcribe(pcm16_to_wav(b"\x00\x00" * 160))
    assert result.text == "Kumusta Champo"
    assert result.engine == "whisper.cpp"
    assert len(captured_tmp_paths) == 1
    assert not captured_tmp_paths[0].exists()


async def test_groq_whisper_engine_calls_sdk_with_secret_store() -> None:
    seen_calls: list[dict[str, Any]] = []

    class _FakeTranscriptions:
        async def create(self, **kwargs: Any) -> Any:
            seen_calls.append(kwargs)
            return type("Resp", (), {"text": "What time is it?", "language": "en"})()

    class _FakeAudio:
        transcriptions = _FakeTranscriptions()

    class _FakeClient:
        audio = _FakeAudio()

    secrets = SecretStore(
        keyring_get=lambda _s, _u: None,
        env={"CHAMPO_GROQ_API_KEY": "gsk_test_123"},
    )
    engine = GroqWhisperSTTEngine(
        secret_store=secrets,
        client_factory=lambda _key: _FakeClient(),
    )
    assert await engine.is_available() is True

    wav = pcm16_to_wav(b"\x00\x00" * 80)
    result = await engine.transcribe(wav)
    assert result.text == "What time is it?"
    assert result.engine == "groq"
    assert result.language == "en"
    assert seen_calls[0]["model"] == "whisper-large-v3-turbo"
    assert seen_calls[0]["file"] == ("speech.wav", wav, "audio/wav")


async def test_stt_manager_auto_local_groq_and_fallback() -> None:
    wav = pcm16_to_wav(b"\x00\x00" * 80)

    # AUTO prefers local when available
    local = _FakeSTTEngine("whisper.cpp", available=True, text="local transcript")
    groq = _FakeSTTEngine("groq", available=True, text="groq transcript")
    mgr = STTManager(local=local, groq=groq, mode=STTMode.AUTO)

    assert await mgr.engine_availability() == {"local": True, "groq": True}
    res = await mgr.transcribe(wav)
    assert res.engine == "whisper.cpp"
    assert res.text == "local transcript"

    # AUTO falls back to groq when local fails
    local_fail = _FakeSTTEngine(
        "whisper.cpp",
        available=True,
        fail_with=ChampoError(ErrorCode.UNKNOWN, "whisper crashed"),
    )
    mgr_fb = STTManager(local=local_fail, groq=groq, mode=STTMode.AUTO)
    res_fb = await mgr_fb.transcribe(wav)
    assert res_fb.engine == "groq"
    assert res_fb.text == "groq transcript"

    # LOCAL mode raises NOT_FOUND if local unavailable
    local_off = _FakeSTTEngine("whisper.cpp", available=False)
    mgr_local = STTManager(local=local_off, groq=groq, mode=STTMode.LOCAL)
    with pytest.raises(ChampoError) as exc_local:
        await mgr_local.transcribe(wav)
    assert exc_local.value.code == ErrorCode.NOT_FOUND

    # GROQ mode raises AUTH if groq unavailable
    groq_off = _FakeSTTEngine("groq", available=False)
    mgr_groq = STTManager(local=local, groq=groq_off, mode=STTMode.GROQ)
    with pytest.raises(ChampoError) as exc_groq:
        await mgr_groq.transcribe(wav)
    assert exc_groq.value.code == ErrorCode.AUTH

    # AUTO raises error if neither available
    mgr_none = STTManager(local=local_off, groq=groq_off, mode=STTMode.AUTO)
    with pytest.raises(ChampoError):
        await mgr_none.transcribe(wav)


# ---------------------------------------------------------------------------
# 4. Piper TTS tests
# ---------------------------------------------------------------------------


async def test_piper_tts_engine_pipes_raw_pcm_and_supports_barge_in_stop(tmp_path: Path) -> None:
    model_path = tmp_path / "en_US-lessac-medium.onnx"
    model_path.write_bytes(b"fake-onnx")
    config_path = tmp_path / "en_US-lessac-medium.onnx.json"
    config_path.write_text(json.dumps({"audio": {"sample_rate": 16000}}), encoding="utf-8")

    spawned: list[tuple[str, ...]] = []
    piper_proc = _FakeProcess(stdout_chunks=[b"\x01\x02" * 64])
    play_proc = _FakeProcess()

    async def factory(*cmd: str, **_kwargs: Any) -> _FakeProcess:
        spawned.append(cmd)
        if "piper" in cmd[0]:
            return piper_proc
        return play_proc

    tts = PiperTTSEngine(
        model_path=model_path,
        piper_binary="piper",
        player_binary="pw-play",
        process_factory=factory,
    )
    assert tts.is_available() is True

    await tts.speak_sentence("Good morning, sir.")

    assert spawned[0] == ("piper", "--model", str(model_path), "--output-raw")
    assert spawned[1] == (
        "pw-play",
        "--raw",
        "--rate",
        "16000",
        "--channels",
        "1",
        "--format",
        "s16",
        "-",
    )
    assert b"Good morning, sir." in bytes(piper_proc.stdin.buffer)
    assert bytes(play_proc.stdin.buffer) == b"\x01\x02" * 64

    # Barge-in stop() immediately kills active processes
    slow_piper = _FakeProcess(stdout_chunks=[], hold_open=True)
    slow_play = _FakeProcess(hold_open=True)

    async def slow_factory(*cmd: str, **_kwargs: Any) -> _FakeProcess:
        return slow_piper if "piper" in cmd[0] else slow_play

    tts_slow = PiperTTSEngine(
        model_path=model_path,
        piper_binary="piper",
        player_binary="pw-play",
        process_factory=slow_factory,
    )
    speak_task = asyncio.create_task(tts_slow.speak_sentence("Long sentence..."))
    await asyncio.sleep(0.02)
    await tts_slow.stop()
    await asyncio.wait_for(speak_task, timeout=1.0)
    assert slow_piper.killed or slow_piper.terminated
    assert slow_play.killed or slow_play.terminated


# ---------------------------------------------------------------------------
# 5. VoiceController tests
# ---------------------------------------------------------------------------


async def test_voice_controller_streams_sentences_ducks_and_reports_status() -> None:
    recorder = _FakeRecorder()
    stt = STTManager(
        local=_FakeSTTEngine("whisper.cpp", available=False),
        groq=_FakeSTTEngine("groq", available=True, text="Hello"),
        mode=STTMode.AUTO,
    )
    tts = _FakeTTSEngine(available=True)
    ducker = _FakeDucker()
    speaking_events: list[tuple[bool, str]] = []

    async def on_speaking(speaking: bool, sentence: str) -> None:
        speaking_events.append((speaking, sentence))

    ctrl = VoiceController(
        recorder=recorder,
        stt_manager=stt,
        tts_engine=tts,
        ducker=ducker,
        on_speaking_changed=on_speaking,
    )

    status = await ctrl.status_dict()
    assert status == {
        "tts_enabled": True,
        "stt_mode": "auto",
        "ducking_enabled": True,
        "listening": False,
        "speaking": False,
        "stt_engines": {"local": False, "groq": True},
        "tts_available": True,
    }

    ctrl.enqueue_delta("Good morning, ")
    ctrl.enqueue_delta("sir. How are ")
    ctrl.enqueue_delta("you?")
    ctrl.flush_speech()
    await ctrl.wait_until_spoken()

    assert tts.spoken == ["Good morning, sir.", "How are you?"]
    assert ducker.events == ["duck:0.25", "restore"]
    assert speaking_events == [
        (True, "Good morning, sir."),
        (True, "How are you?"),
        (False, ""),
    ]
    assert ctrl.speaking is False


async def test_voice_controller_barge_in_restores_ducking_and_stops_tts() -> None:
    recorder = _FakeRecorder()
    stt = STTManager(
        local=_FakeSTTEngine("whisper.cpp", available=False),
        groq=_FakeSTTEngine("groq", available=True, text="Interrupt"),
    )
    tts = _FakeTTSEngine(available=True, speak_delay=5.0)
    ducker = _FakeDucker()
    speaking_events: list[tuple[bool, str]] = []

    async def on_speaking(speaking: bool, sentence: str) -> None:
        speaking_events.append((speaking, sentence))

    ctrl = VoiceController(
        recorder=recorder,
        stt_manager=stt,
        tts_engine=tts,
        ducker=ducker,
        on_speaking_changed=on_speaking,
    )

    ctrl.enqueue_delta("This is a very long sentence. ")
    await asyncio.wait_for(tts.started_speaking.wait(), timeout=1.0)
    assert ctrl.speaking is True

    # Starting listening while speaking triggers barge-in
    await ctrl.start_listening()
    assert ctrl.speaking is False
    assert ctrl.listening is True
    assert tts.stop_calls >= 1
    assert ducker.events[-1] == "restore"
    assert speaking_events[-1] == (False, "")

    transcript = await ctrl.stop_listening()
    assert ctrl.listening is False
    assert transcript.text == "Interrupt"


def test_compute_pcm_envelope_silence_and_speech() -> None:
    import struct
    from champo.voice.manager import compute_pcm_envelope

    # 1 frame (40ms @ 24kHz = 960 samples) of silence, then 1 frame of audible tone
    silent_frame = b"\x00\x00" * 960
    loud_frame = struct.pack("<960h", *([8000] * 960))
    levels = compute_pcm_envelope(silent_frame + loud_frame, sample_rate=24000, frame_ms=40)

    assert len(levels) == 2
    assert levels[0] == 0.0
    assert 0.5 < levels[1] <= 1.0
