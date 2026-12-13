"""Lightweight synthesized butler sound effects played non-blockingly via PipeWire."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import shutil
import struct
from collections.abc import Awaitable, Callable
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


# Pre-synthesized tiny PCM chimes (generated once, <15 KB total in RAM)
CHIME_LISTEN_PCM: bytes = synthesize_tone_pcm([(523.25, 0.055), (659.25, 0.075)], volume=0.13)
CHIME_CONFIRM_PCM: bytes = synthesize_tone_pcm([(880.0, 0.09), (1174.66, 0.13)], volume=0.15)
CHIME_ERROR_PCM: bytes = synthesize_tone_pcm([(329.63, 0.08), (261.63, 0.11)], volume=0.12)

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

    async def play(self, name: str) -> None:
        """Play a named chime via ``pw-play``."""
        if not self.enabled:
            return
        pcm = _CHIMES.get(name)
        player_bin = self._resolve_player()
        if pcm is None or player_bin is None:
            return
        factory: ProcessFactory = (
            self._process_factory
            if self._process_factory is not None
            else asyncio.create_subprocess_exec
        )
        try:
            proc = await factory(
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
