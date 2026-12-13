"""CHAMPO voice pipeline package: capture, STT, TTS, ducking, and orchestration."""

from __future__ import annotations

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
from champo.voice.sentence_buffer import SentenceBuffer, strip_markdown_for_speech
from champo.voice.sfx import SoundEffectsPlayer
from champo.voice.stt import GroqWhisperSTTEngine, STTManager, WhisperCppSTTEngine
from champo.voice.tts import (
    DEFAULT_EDGE_TTS_VOICE,
    DEFAULT_KOKORO_VOICE,
    EdgeTTSEngine,
    FallbackTTSEngine,
    KokoroTTSEngine,
    PiperTTSEngine,
)

__all__ = [
    "AudioCaptureBackend",
    "AudioDucker",
    "BaseSTTEngine",
    "BaseTTSEngine",
    "GroqWhisperSTTEngine",
    "DEFAULT_EDGE_TTS_VOICE",
    "DEFAULT_KOKORO_VOICE",
    "EdgeTTSEngine",
    "FallbackTTSEngine",
    "KokoroTTSEngine",
    "PipeWireDucker",
    "PipeWireRecorder",
    "PiperTTSEngine",
    "STTManager",
    "STTMode",
    "SentenceBuffer",
    "SoundEffectsPlayer",
    "TranscriptResult",
    "VoiceController",
    "WhisperCppSTTEngine",
    "pcm16_to_wav",
    "strip_markdown_for_speech",
]
