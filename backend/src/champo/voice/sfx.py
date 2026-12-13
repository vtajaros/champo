"""Lightweight synthesized butler sound effects played non-blockingly via PipeWire."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import shutil
import struct
import wave
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ProcessFactory = Callable[..., Awaitable[Any]]
_SAMPLE_RATE = 24000


def synthesize_tone_pcm(
    notes: list[tuple[float, float]],
    *,
    volume: float = 0.14,
    sample_rate: int = _SAMPLE_RATE,
) -> bytes:
    """Generate smooth attack/decay sine-wave 16-bit mono PCM for a sequence of (freq_hz, sec)."""
    frames = bytearray()
    for freq_hz, duration_sec in notes:
        total_samples = max(1, int(sample_rate * duration_sec))
        attack = max(1, int(sample_rate * 0.008))
        for i in range(total_samples):
            t = i / sample_rate
            if i < attack:
                env = i / attack
            else:
                decay_progress = (i - attack) / max(1, total_samples - attack)
                env = math.exp(-4.2 * decay_progress)
            sample = (
                0.78 * math.sin(2.0 * math.pi * freq_hz * t)
                + 0.22 * math.sin(2.0 * math.pi * (freq_hz * 2.0) * t)
            ) * env * volume
            clamped = max(-1.0, min(1.0, sample))
            frames.extend(struct.pack("<h", int(clamped * 32767)))
    return bytes(frames)


def _silence_pcm(duration_sec: float, *, sample_rate: int = _SAMPLE_RATE) -> bytes:
    return b"\x00\x00" * max(0, int(sample_rate * duration_sec))


# Pre-synthesized chimes with leading/trailing silence so PipeWire sinks wake & drain cleanly
CHIME_LISTEN_PCM: bytes = (
    _silence_pcm(0.08)
    + synthesize_tone_pcm([(659.25, 0.085), (880.0, 0.13)], volume=0.52)
    + _silence_pcm(0.14)
)
CHIME_CONFIRM_PCM: bytes = (
    _silence_pcm(0.06)
    + synthesize_tone_pcm([(880.0, 0.09), (1174.66, 0.14)], volume=0.45)
    + _silence_pcm(0.12)
)
CHIME_ERROR_PCM: bytes = (
    _silence_pcm(0.06)
    + synthesize_tone_pcm([(329.63, 0.09), (261.63, 0.13)], volume=0.40)
    + _silence_pcm(0.12)
)

_CHIMES: dict[str, bytes] = {
    "listen": CHIME_LISTEN_PCM,
    "confirm": CHIME_CONFIRM_PCM,
    "error": CHIME_ERROR_PCM,
}


class SoundEffectsPlayer:
    """Non-blocking PipeWire chime player for subtle butler audio cues."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        player_binary: str | None = None,
        process_factory: ProcessFactory | None = None,
    ) -> None:
        self.enabled = enabled
        self._player_binary = player_binary
        self._process_factory = process_factory

    def _resolve_player(self) -> str | None:
        if self._player_binary is not None:
            if self._process_factory is not None:
                return self._player_binary
            return shutil.which(self._player_binary)
        return shutil.which("pw-play")

    def is_available(self) -> bool:
        return self._resolve_player() is not None

    def play_async(self, name: str) -> None:
        """Fire-and-forget chime playback (never blocks the caller)."""
        if not self.enabled or name not in _CHIMES or not self.is_available():
            return
        with contextlib.suppress(RuntimeError):
            asyncio.create_task(self.play(name))

    def _ensure_wav_file(self, name: str, pcm: bytes) -> Path:
        runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")
        wav_path = runtime_dir / f"champo_sfx_{name}.wav"
        if not wav_path.is_file() or wav_path.stat().st_size != len(pcm) + 44:
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(_SAMPLE_RATE)
                wf.writeframes(pcm)
        return wav_path

    async def play(self, name: str) -> None:
        """Play a named chime via ``pw-play``."""
        if not self.enabled:
            return
        pcm = _CHIMES.get(name)
        player_bin = self._resolve_player()
        if pcm is None or player_bin is None:
            return
        try:
            if self._process_factory is None:
                wav_path = self._ensure_wav_file(name, pcm)
                proc = await asyncio.create_subprocess_exec(
                    player_bin,
                    str(wav_path),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=2.5)
                return

            proc = await self._process_factory(
                player_bin,
                "--raw",
                "--rate",
                str(_SAMPLE_RATE),
                "--channels",
                "1",
                "--format",
                "s16",
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if proc.stdin is not None:
                proc.stdin.write(pcm)
                await proc.stdin.drain()
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception as exc:
            logger.debug("SFX chime '%s' skipped: %s", name, exc)
