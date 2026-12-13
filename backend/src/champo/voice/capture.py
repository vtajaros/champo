"""PipeWire audio capture backend and WAV encoding helpers."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import math
import shutil
import struct
import wave
from collections.abc import Awaitable, Callable
from typing import Any

from champo.core.errors import ChampoError, ErrorCode
from champo.voice.base import AudioCaptureBackend

logger = logging.getLogger(__name__)

ProcessFactory = Callable[..., Awaitable[Any]]

_DEFAULT_SAMPLE_RATE = 16000
_DEFAULT_CHANNELS = 1
_SAMPLE_WIDTH_BYTES = 2
_READ_CHUNK_BYTES = 4096


async def resolve_internal_mic_source() -> str | None:
    """Discover the laptop's internal microphone PipeWire/PulseAudio source node name."""
    pactl = shutil.which("pactl")
    if pactl is None:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            pactl,
            "list",
            "sources",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
        if proc.returncode != 0:
            return None
    except Exception:
        return None

    current_name: str | None = None
    current_desc: str = ""
    candidates: list[tuple[str, str]] = []
    for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if line.startswith("Name:"):
            if current_name is not None:
                candidates.append((current_name, current_desc))
            current_name = line.split(":", 1)[1].strip()
            current_desc = ""
        elif line.startswith("Description:"):
            current_desc = line.split(":", 1)[1].strip()
    if current_name is not None:
        candidates.append((current_name, current_desc))

    # Prefer explicit "Internal Microphone" / "Digital Microphone" (never .monitor or Headset)
    for name, desc in candidates:
        if name.endswith(".monitor"):
            continue
        low_desc = desc.lower()
        if "internal" in low_desc or "built-in" in low_desc or "digital microphone" in low_desc:
            return name
    # Fallback: prefer alsa_input Mic1 over headset Mic2
    for name, _desc in candidates:
        if name.endswith(".monitor"):
            continue
        if "alsa_input." in name and "mic1" in name.lower():
            return name
    return None


def pcm16_to_wav(
    pcm_bytes: bytes,
    *,
    sample_rate: int = _DEFAULT_SAMPLE_RATE,
    channels: int = _DEFAULT_CHANNELS,
) -> bytes:
    """Wrap raw little-endian 16-bit PCM bytes in a RIFF/WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(_SAMPLE_WIDTH_BYTES)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class PipeWireRecorder(AudioCaptureBackend):
    """Captures 16kHz mono s16le microphone audio via ``pw-record``."""

    def __init__(
        self,
        *,
        binary: str = "pw-record",
        sample_rate: int = _DEFAULT_SAMPLE_RATE,
        channels: int = _DEFAULT_CHANNELS,
        max_duration_sec: float = 60.0,
        target: str | None = None,
        process_factory: ProcessFactory | None = None,
    ) -> None:
        self._binary = binary
        self._sample_rate = sample_rate
        self._channels = channels
        self._target = target
        self._max_bytes = max(
            _SAMPLE_WIDTH_BYTES * channels,
            int(sample_rate * channels * _SAMPLE_WIDTH_BYTES * max_duration_sec),
        )
        self._process_factory = process_factory
        self._proc: Any | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._buffer = bytearray()

    def is_available(self) -> bool:
        """Return True if ``pw-record`` (or an injected factory) is available."""
        if self._process_factory is not None:
            return True
        return shutil.which(self._binary) is not None

    async def start(self) -> None:
        """Spawn ``pw-record`` and begin accumulating PCM chunks."""
        if self._proc is not None:
            raise ChampoError(ErrorCode.BUSY, "Audio capture is already active.")
        if not self.is_available():
            raise ChampoError(
                ErrorCode.NOT_FOUND,
                f"PipeWire capture binary '{self._binary}' was not found.",
            )

        factory: ProcessFactory = (
            self._process_factory
            if self._process_factory is not None
            else asyncio.create_subprocess_exec
        )
        resolved_target: str | None = None
        if self._target == "auto_internal":
            resolved_target = await resolve_internal_mic_source()
            if resolved_target:
                logger.info("Using internal microphone target: %s", resolved_target)
        elif self._target and self._target != "default":
            resolved_target = self._target

        cmd_list: list[str] = [self._binary]
        if resolved_target:
            cmd_list.extend(["--target", resolved_target])
        cmd_list.extend(
            [
                "--raw",
                "--format",
                "s16",
                "--rate",
                str(self._sample_rate),
                "--channels",
                str(self._channels),
                "-",
            ]
        )
        cmd = tuple(cmd_list)
        self._buffer = bytearray()
        self._proc = await factory(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._reader_task = asyncio.create_task(self._read_loop())

    async def stop(self) -> bytes:
        """Terminate ``pw-record``, drain remaining PCM, and return WAV bytes."""
        if self._proc is None:
            raise ChampoError(ErrorCode.INVALID_REQUEST, "Audio capture is not active.")

        proc = self._proc
        reader_task = self._reader_task
        self._proc = None
        self._reader_task = None

        await self._terminate_process(proc)
        if reader_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await reader_task

        pcm_bytes = bytes(self._buffer)
        self._buffer = bytearray()
        return pcm16_to_wav(
            pcm_bytes,
            sample_rate=self._sample_rate,
            channels=self._channels,
        )

    async def abort(self) -> None:
        """Immediately terminate ``pw-record`` and discard buffered audio."""
        proc = self._proc
        reader_task = self._reader_task
        self._proc = None
        self._reader_task = None

        if proc is not None:
            await self._terminate_process(proc)
        if reader_task is not None:
            reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader_task
        self._buffer = bytearray()

    def snapshot_wav(self) -> bytes | None:
        """Return a non-destructive WAV snapshot of PCM recorded so far."""
        if self._proc is None or not self._buffer:
            return None
        return pcm16_to_wav(
            bytes(self._buffer),
            sample_rate=self._sample_rate,
            channels=self._channels,
        )

    def recent_rms(self, window_ms: int = 200) -> float | None:
        """Return normalized RMS [0.0..1.0] of the most recent ``window_ms`` of PCM."""
        tail = self.recent_pcm(window_ms=window_ms)
        if tail is None:
            return None
        count = len(tail) // 2
        if count <= 0:
            return 0.0
        samples = struct.unpack(f"<{count}h", tail)
        return math.sqrt(sum(s * s for s in samples) / count) / 32768.0

    def recent_pcm(self, window_ms: int = 200) -> bytes | None:
        """Return the most recent ``window_ms`` of raw s16le PCM bytes."""
        if self._proc is None or not self._buffer:
            return None
        n_bytes = int(self._sample_rate * self._channels * _SAMPLE_WIDTH_BYTES * (window_ms / 1000))
        n_bytes = max(2, n_bytes - (n_bytes % 2))
        return bytes(self._buffer[-n_bytes:])

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        while True:
            chunk: bytes = await proc.stdout.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            remaining = self._max_bytes - len(self._buffer)
            if remaining <= 0:
                await self._terminate_process(proc)
                break
            if len(chunk) >= remaining:
                self._buffer.extend(chunk[:remaining])
                await self._terminate_process(proc)
                break
            self._buffer.extend(chunk)

    @staticmethod
    async def _terminate_process(proc: Any) -> None:
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
