"""Voice pipeline abstractions and data models for CHAMPO."""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum

from pydantic import BaseModel


class STTMode(StrEnum):
    """Speech-to-text routing mode."""

    AUTO = "auto"
    LOCAL = "local"
    GROQ = "groq"


class TranscriptResult(BaseModel):
    """Normalized transcription result returned by STT engines."""

    text: str
    engine: str
    language: str | None = None
    duration_ms: int = 0


class BaseSTTEngine(ABC):
    """Abstract speech-to-text backend."""

    engine_id: str

    @abstractmethod
    async def is_available(self) -> bool:
        """Return True if this STT engine is configured and ready to use."""

    @abstractmethod
    async def transcribe(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
    ) -> TranscriptResult:
        """Transcribe 16kHz mono WAV audio bytes into text."""


class BaseTTSEngine(ABC):
    """Abstract text-to-speech backend."""

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if this TTS engine and playback backend are available."""

    @abstractmethod
    async def speak_sentence(self, text: str) -> None:
        """Synthesize and play a single sentence."""

    @abstractmethod
    async def stop(self) -> None:
        """Immediately halt any active synthesis/playback (barge-in)."""


class AudioCaptureBackend(ABC):
    """Abstract microphone capture backend producing RIFF/WAV bytes."""

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if the capture backend is available on this system."""

    @abstractmethod
    async def start(self) -> None:
        """Start capturing microphone audio."""

    @abstractmethod
    async def stop(self) -> bytes:
        """Stop capturing and return valid RIFF/WAV 16kHz mono s16le bytes."""

    @abstractmethod
    async def abort(self) -> None:
        """Abort capture immediately and discard any buffered audio."""

    def snapshot_wav(self) -> bytes | None:
        """Optionally return a non-destructive WAV snapshot of audio captured so far."""
        return None

    def recent_rms(self, window_ms: int = 200) -> float | None:
        """Optionally return normalized RMS [0.0..1.0] of the most recent captured audio."""
        return None


class AudioDucker(ABC):
    """Abstract desktop audio ducker for lowering media volume during speech."""

    @abstractmethod
    async def duck(self, factor: float = 0.25) -> None:
        """Lower active media streams by ``factor``."""

    @abstractmethod
    async def restore(self) -> None:
        """Restore previously ducked media streams to their original volumes."""
