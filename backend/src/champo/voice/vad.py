"""Lightweight neural Silero VAD wrapper via sherpa-onnx for Siri-like end-of-speech detection."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_SILERO_VAD_PATH = Path.home() / ".local" / "share" / "champo" / "wake" / "silero_vad.onnx"
VAD_SAMPLE_RATE = 16000
VAD_WINDOW_SAMPLES = 512  # 32ms @ 16kHz


class SileroVAD:
    """Wraps ``sherpa_onnx.VoiceActivityDetector`` for 16kHz mono s16le PCM frames."""

    def __init__(
        self,
        *,
        model_path: Path = DEFAULT_SILERO_VAD_PATH,
        threshold: float = 0.5,
        min_silence_sec: float = 1.0,
        min_speech_sec: float = 0.2,
    ) -> None:
        self._model_path = model_path
        self._threshold = threshold
        self._min_silence_sec = min_silence_sec
        self._min_speech_sec = min_speech_sec
        self._vad: Any | None = None

    def is_available(self) -> bool:
        if not self._model_path.is_file():
            return False
        try:
            import sherpa_onnx as _so  # type: ignore[import-untyped]  # noqa: F401
        except ImportError:
            return False
        return True

    def _ensure_loaded(self) -> Any:
        if self._vad is not None:
            return self._vad
        import sherpa_onnx

        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = str(self._model_path)
        cfg.silero_vad.threshold = self._threshold
        cfg.silero_vad.min_silence_duration = self._min_silence_sec
        cfg.silero_vad.min_speech_duration = self._min_speech_sec
        cfg.sample_rate = VAD_SAMPLE_RATE
        self._vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)
        return self._vad

    def reset(self) -> None:
        if self._vad is not None:
            self._vad.reset()

    def is_speech(self, pcm_bytes: bytes) -> bool:
        """Feed one or more 16kHz s16le PCM bytes and return True if human speech is active."""
        import numpy as np

        vad = self._ensure_loaded()
        aligned_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
        if aligned_len <= 0:
            return False
        samples = np.frombuffer(pcm_bytes[:aligned_len], dtype="<i2").astype(np.float32) / 32768.0
        vad.accept_waveform(samples)
        # Drain any queued completed segments so internal buffer never grows unbounded
        while not vad.empty():
            vad.pop()
        return bool(vad.is_speech_detected())
