"""High-level VoiceController coordinating capture, STT, streaming TTS, and ducking."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import struct
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from champo.voice.base import (
    AudioCaptureBackend,
    AudioDucker,
    BaseTTSEngine,
    STTMode,
    TranscriptResult,
)
from champo.voice.sentence_buffer import SentenceBuffer
from champo.voice.stt import STTManager

logger = logging.getLogger(__name__)

SpeakingCallback = Callable[[bool, str], Awaitable[None]]
LevelCallback = Callable[[float], Awaitable[None]]

_TTS_LEVEL_FRAME_MS = 40
_KOKORO_SAMPLE_RATE = 24000


def compute_pcm_envelope(
    pcm: bytes,
    *,
    sample_rate: int = _KOKORO_SAMPLE_RATE,
    frame_ms: int = _TTS_LEVEL_FRAME_MS,
) -> list[float]:
    """Compute normalized perceptual speech levels [0.0..1.0] per ``frame_ms`` slice."""
    frame_samples = max(1, int(sample_rate * frame_ms / 1000))
    frame_bytes = frame_samples * 2
    if len(pcm) < 2:
        return []
    levels: list[float] = []
    for offset in range(0, len(pcm), frame_bytes):
        chunk = pcm[offset : offset + frame_bytes]
        count = len(chunk) // 2
        if count <= 0:
            continue
        samples = struct.unpack(f"<{count}h", chunk[: count * 2])
        mean_sq = sum(s * s for s in samples) / count
        rms = math.sqrt(mean_sq) / 32768.0
        if rms < 0.012:
            levels.append(0.0)
        else:
            norm = min(1.0, ((rms - 0.012) / 0.16) ** 0.7)
            levels.append(round(norm, 3))
    return levels


class VoiceController:
    """Coordinates microphone capture, STT, sentence-streamed TTS, and PipeWire ducking."""

    def __init__(
        self,
        *,
        recorder: AudioCaptureBackend,
        stt_manager: STTManager,
        tts_engine: BaseTTSEngine,
        ducker: AudioDucker,
        tts_enabled: bool = True,
        ducking_enabled: bool = True,
        duck_factor: float = 0.25,
        on_speaking_changed: SpeakingCallback | None = None,
        on_tts_level: LevelCallback | None = None,
        coalesce_max_chars: int = 0,
        coalesce_window_sec: float = 0.15,
    ) -> None:
        self._recorder = recorder
        self._stt_manager = stt_manager
        self._tts_engine = tts_engine
        self._ducker = ducker
        self.tts_enabled = tts_enabled
        self.ducking_enabled = ducking_enabled
        self._duck_factor = duck_factor
        self._on_speaking_changed = on_speaking_changed
        self._on_tts_level = on_tts_level
        self._coalesce_max_chars = max(0, coalesce_max_chars)
        self._coalesce_window_sec = max(0.0, coalesce_window_sec)

        self._listening: bool = False
        self._speaking: bool = False
        self._sentence_buffer = SentenceBuffer()
        self._speech_queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._speaker_task: asyncio.Task[None] | None = None
        self._duck_task: asyncio.Task[None] | None = None

    async def recover_ducking(self) -> None:
        """Restore any stale ducked streams left behind by a prior daemon crash/restart."""
        await self._ducker.restore()

    @property
    def stt_manager(self) -> STTManager:
        """Return the underlying STTManager for direct WAV transcription."""
        return self._stt_manager

    @property
    def stt_mode(self) -> STTMode:
        """Return active STT routing mode."""
        return self._stt_manager.mode

    @stt_mode.setter
    def stt_mode(self, mode: STTMode) -> None:
        self._stt_manager.mode = mode

    @property
    def listening(self) -> bool:
        """Return True while microphone capture is active."""
        return self._listening

    @property
    def speaking(self) -> bool:
        """Return True while TTS playback is active."""
        return self._speaking

    @property
    def tts_available(self) -> bool:
        """Return True if the configured TTS engine and player are available."""
        return self._tts_engine.is_available()

    @property
    def is_speaking_or_queued(self) -> bool:
        """Return True if TTS playback is active or queued in the background speaker task."""
        return self._speaking or (
            self._speaker_task is not None and not self._speaker_task.done()
        )

    def set_on_speaking_changed(self, callback: SpeakingCallback | None) -> None:
        """Attach or replace the async callback invoked when TTS starts/stops speaking."""
        self._on_speaking_changed = callback

    def set_on_tts_level(self, callback: LevelCallback | None) -> None:
        """Attach or replace the async callback invoked with live TTS audio level [0..1]."""
        self._on_tts_level = callback

    def snapshot_wav(self) -> bytes | None:
        """Return a non-destructive WAV snapshot of audio captured so far."""
        if not self._listening:
            return None
        return self._recorder.snapshot_wav()

    def recent_rms(self, window_ms: int = 200) -> float | None:
        """Return normalized RMS of the most recent audio captured while listening."""
        if not self._listening:
            return None
        return self._recorder.recent_rms(window_ms=window_ms)

    async def start_listening(self) -> None:
        """Start push-to-talk capture, stopping any active TTS first (barge-in)."""
        if self._speaking or self._speaker_task is not None:
            await self.stop_speaking()
        await self._recorder.start()
        self._listening = True

    async def stop_listening(self, *, language: str | None = None) -> TranscriptResult:
        """Stop capture and transcribe the recorded audio via ``STTManager``."""
        try:
            wav_bytes = await self._recorder.stop()
        finally:
            self._listening = False
        return await self._stt_manager.transcribe(wav_bytes, language=language)

    async def abort_listening(self) -> None:
        """Abort capture immediately and discard audio."""
        try:
            await self._recorder.abort()
        finally:
            self._listening = False

    def enqueue_delta(self, delta: str) -> None:
        """Feed a streamed LLM text delta into the non-blocking TTS sentence queue."""
        if not self.tts_enabled or not self._tts_engine.is_available():
            return
        sentences = self._sentence_buffer.push(delta)
        if not sentences:
            return
        for sentence in sentences:
            self._speech_queue.put_nowait(sentence)
        self._ensure_speaker_task()

    def flush_speech(self) -> None:
        """Flush remaining buffered text at end of turn and signal speaker completion."""
        if not self.tts_enabled or not self._tts_engine.is_available():
            self._sentence_buffer.reset()
            return
        sentences = self._sentence_buffer.flush()
        for sentence in sentences:
            self._speech_queue.put_nowait(sentence)
        if sentences or self._speaker_task is not None:
            self._speech_queue.put_nowait(None)
            self._ensure_speaker_task()

    async def wait_until_spoken(self) -> None:
        """Await completion of the active background TTS speaker task, if any."""
        task = self._speaker_task
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def stop_speaking(self) -> None:
        """Immediately halt TTS playback, drain queued sentences, and restore ducking."""
        self._sentence_buffer.reset()
        self._drain_queue()

        task = self._speaker_task
        self._speaker_task = None

        await self._tts_engine.stop()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        duck_task = self._duck_task
        self._duck_task = None
        if duck_task is not None and not duck_task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await duck_task

        # Ensure ducking is restored even if the speaker task had not yet entered finally.
        await self._ducker.restore()
        await self._emit_tts_level(0.0)
        if self._speaking:
            self._speaking = False
            await self._emit_speaking_changed(False, "")

    async def status_dict(self) -> dict[str, Any]:
        """Return voice status payload matching ``SOCKET_CONTRACT.md`` §4.2 ``voice.updated``."""
        return {
            "tts_enabled": self.tts_enabled,
            "stt_mode": self._stt_manager.mode.value,
            "ducking_enabled": self.ducking_enabled,
            "listening": self._listening,
            "speaking": self._speaking,
            "stt_engines": await self._stt_manager.engine_availability(),
            "tts_available": self._tts_engine.is_available(),
        }

    def _ensure_speaker_task(self) -> None:
        if self._speaker_task is None or self._speaker_task.done():
            self._speaker_task = asyncio.create_task(self._speaker_loop())

    def _drain_queue(self) -> None:
        while True:
            try:
                self._speech_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _emit_speaking_changed(self, speaking: bool, sentence: str) -> None:
        if self._on_speaking_changed is None:
            return
        try:
            await self._on_speaking_changed(speaking, sentence)
        except Exception as exc:
            logger.warning("on_speaking_changed callback raised: %s", exc)

    async def _emit_tts_level(self, level: float) -> None:
        if self._on_tts_level is None:
            return
        try:
            await self._on_tts_level(max(0.0, min(1.0, float(level))))
        except Exception as exc:
            logger.debug("on_tts_level callback raised: %s", exc)

    async def _coalesce_queued(self, first: str, *, wait_window: bool = True) -> tuple[str, bool]:
        """Coalesce queued sentences into one smooth chunk to avoid TTS gaps across periods."""
        if self._coalesce_max_chars <= 0:
            return first, False

        parts = [first]
        total = len(first)
        saw_sentinel = False

        # Wait briefly on follow-up chunks, or on ultra-short first fragments (e.g. "Answer"
        # or "Best song?") so Kokoro doesn't clip 1-2 word headings and stall on chunk 2.
        should_wait = (
            (wait_window and total < 140)
            or (not wait_window and total < 35)
        )
        if should_wait and self._coalesce_window_sec > 0 and self._speech_queue.empty():
            await asyncio.sleep(self._coalesce_window_sec)

        while total < self._coalesce_max_chars:
            try:
                nxt = self._speech_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if nxt is None:
                saw_sentinel = True
                break
            parts.append(nxt)
            total += len(nxt) + 1

        joined: list[str] = []
        for idx, part in enumerate(parts):
            p = part.strip()
            if not p:
                continue
            if idx < len(parts) - 1 and p[-1] not in ".!?,:;":
                p = f"{p}."
            joined.append(p)
        return " ".join(joined), saw_sentinel

    def _resolve_pipelined_kokoro(self) -> Any | None:
        """Return KokoroTTSEngine if active primary supports pipelined PCM streaming."""
        eng: Any = self._tts_engine
        if hasattr(eng, "primary"):
            eng = eng.primary
        if (
            hasattr(eng, "synthesize_pcm")
            and hasattr(eng, "open_stream_player")
            and hasattr(eng, "close_stream_player")
            and eng.is_available()
        ):
            return eng
        return None

    async def _speaker_loop(self) -> None:
        ducked = False
        duck_task: asyncio.Task[None] | None = None
        kokoro = self._resolve_pipelined_kokoro()
        try:
            if kokoro is not None:
                await self._speaker_loop_pipelined(kokoro)
                return

            first_chunk = True
            while True:
                item = await self._speech_queue.get()
                if item is None:
                    break
                chunk, saw_sentinel = await self._coalesce_queued(
                    item,
                    wait_window=not first_chunk,
                )
                first_chunk = False
                if not self._speaking:
                    self._speaking = True
                    if self.ducking_enabled:
                        duck_task = asyncio.create_task(self._ducker.duck(self._duck_factor))
                        self._duck_task = duck_task
                        ducked = True
                await self._emit_speaking_changed(True, chunk)
                await self._tts_engine.speak_sentence(chunk)
                if saw_sentinel:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("TTS speaker loop error: %s", exc)
        finally:
            if duck_task is not None and not duck_task.done():
                with contextlib.suppress(Exception):
                    await duck_task
            if self._duck_task is duck_task:
                self._duck_task = None
            if ducked:
                await self._ducker.restore()
            if self._speaking:
                self._speaking = False
                await self._emit_speaking_changed(False, "")
            if self._speaker_task is asyncio.current_task():
                self._speaker_task = None

    async def _speaker_loop_pipelined(self, kokoro: Any) -> None:
        """Pipelined single-stream playback: synthesize sentence N+1 while sentence N plays."""
        ducked = False
        duck_task: asyncio.Task[None] | None = None
        pcm_queue: asyncio.Queue[tuple[str, bytes] | None] = asyncio.Queue(maxsize=4)
        player_proc: Any | None = None
        level_frames: deque[float] = deque()
        level_event = asyncio.Event()
        level_done = False

        async def _level_emitter() -> None:
            if self._on_tts_level is None:
                return
            frame_sec = _TTS_LEVEL_FRAME_MS / 1000.0
            last_emitted = -1.0
            playback_start: float | None = None
            frame_idx = 0
            while True:
                if not level_frames:
                    if last_emitted != 0.0:
                        await self._emit_tts_level(0.0)
                        last_emitted = 0.0
                    if level_done:
                        return
                    playback_start = None
                    frame_idx = 0
                    level_event.clear()
                    await level_event.wait()
                    continue
                if playback_start is None:
                    playback_start = time.monotonic()
                    frame_idx = 0
                lvl = level_frames.popleft()
                if lvl != last_emitted:
                    await self._emit_tts_level(lvl)
                    last_emitted = lvl
                frame_idx += 1
                delay = (playback_start + frame_idx * frame_sec) - time.monotonic()
                if delay > 0.002:
                    await asyncio.sleep(delay)

        async def _producer() -> None:
            try:
                first_chunk = True
                while True:
                    item = await self._speech_queue.get()
                    if item is None:
                        break
                    chunk, saw_sentinel = await self._coalesce_queued(
                        item,
                        wait_window=not first_chunk,
                    )
                    first_chunk = False
                    pcm = await kokoro.synthesize_pcm(chunk)
                    if pcm:
                        await pcm_queue.put((chunk, pcm))
                    if saw_sentinel:
                        break
            finally:
                await pcm_queue.put(None)

        producer_task = asyncio.create_task(_producer())
        level_task = (
            asyncio.create_task(_level_emitter()) if self._on_tts_level is not None else None
        )
        try:
            while True:
                entry = await pcm_queue.get()
                if entry is None:
                    break
                sentence, pcm = entry
                if not self._speaking:
                    self._speaking = True
                    if self.ducking_enabled:
                        duck_task = asyncio.create_task(self._ducker.duck(self._duck_factor))
                        self._duck_task = duck_task
                        ducked = True
                if player_proc is None:
                    player_proc = await kokoro.open_stream_player()
                await self._emit_speaking_changed(True, sentence)
                if self._on_tts_level is not None and pcm:
                    env = compute_pcm_envelope(pcm)
                    if env:
                        level_frames.extend(env)
                        level_event.set()
                if player_proc.stdin is not None:
                    player_proc.stdin.write(pcm)
                    await player_proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            level_done = True
            level_event.set()
            if not producer_task.done():
                producer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await producer_task
            if player_proc is not None:
                with contextlib.suppress(Exception):
                    await kokoro.close_stream_player(player_proc)
            if level_task is not None and not level_task.done():
                level_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await level_task
            await self._emit_tts_level(0.0)
            if duck_task is not None and not duck_task.done():
                with contextlib.suppress(Exception):
                    await duck_task
            if self._duck_task is duck_task:
                self._duck_task = None
            if ducked:
                await self._ducker.restore()
            if self._speaking:
                self._speaking = False
                await self._emit_speaking_changed(False, "")
            if self._speaker_task is asyncio.current_task():
                self._speaker_task = None
