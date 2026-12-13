"""3-sample 'Hey Google'-style personal wake-word enrollment using MFCC + DTW."""

from __future__ import annotations

import io
import logging
import math
import wave
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
DEFAULT_ENROLL_DIR = Path.home() / ".local" / "share" / "champo" / "wake" / "enrollments"
REQUIRED_ENROLLMENT_SAMPLES = 3
MAX_ENROLLMENT_SAMPLES = 5


def _hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: float) -> float:
    return float(700.0 * (10.0 ** (mel / 2595.0) - 1.0))


def _build_mel_filterbank(
    n_fft: int = 512,
    n_mels: int = 26,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    low_mel = _hz_to_mel(80.0)
    high_mel = _hz_to_mel(sample_rate / 2.0)
    mel_points = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_points = np.array([_mel_to_hz(float(m)) for m in mel_points])
    bins = np.floor((n_fft + 1) * hz_points / sample_rate).astype(int)

    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = int(bins[m - 1]), int(bins[m]), int(bins[m + 1])
        if center > left:
            fb[m - 1, left:center] = np.linspace(0.0, 1.0, center - left, endpoint=False)
        if right > center:
            fb[m - 1, center:right] = np.linspace(1.0, 0.0, right - center, endpoint=False)
    return fb


def _build_dct_matrix(n_mfcc: int = 13, n_mels: int = 26) -> np.ndarray:
    n = np.arange(n_mels, dtype=np.float32)
    k = np.arange(n_mfcc, dtype=np.float32)[:, None]
    return np.cos(math.pi * k * (2.0 * n + 1.0) / (2.0 * n_mels)).astype(np.float32)


_MEL_FB = _build_mel_filterbank()
_DCT_MAT = _build_dct_matrix()


def wav_to_pcm16(wav_bytes: bytes) -> bytes:
    """Extract raw s16le PCM frames from a WAV container."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return wf.readframes(wf.getnframes())


def trim_silence(pcm_bytes: bytes, *, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Trim leading/trailing silence so 2.2s enrolled clips match live VAD speech bursts."""
    aligned = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if aligned < 1024:
        return pcm_bytes[:aligned]
    samples = np.frombuffer(pcm_bytes[:aligned], dtype="<i2").astype(np.float32) / 32768.0
    win = max(1, int(0.020 * sample_rate))  # 20ms windows
    n_wins = len(samples) // win
    if n_wins < 4:
        return pcm_bytes[:aligned]
    framed = samples[: n_wins * win].reshape(n_wins, win)
    rms = np.sqrt(np.mean(framed * framed, axis=1))
    peak = float(np.max(rms))
    if peak < 1e-4:
        return pcm_bytes[:aligned]
    # Adaptive threshold: 18% of peak RMS (keeps consonants/onset while dropping room noise)
    thresh = max(0.008, peak * 0.18)
    active = np.flatnonzero(rms >= thresh)
    if active.size == 0:
        return pcm_bytes[:aligned]
    start_w = max(0, int(active[0]) - 3)  # 60ms pre-speech pad
    end_w = min(n_wins, int(active[-1]) + 4)  # 80ms post-speech pad
    return pcm_bytes[start_w * win * 2 : end_w * win * 2]


def extract_mfcc(pcm_bytes: bytes, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Compute normalized 13-dim MFCC sequence (T, 13) from 16kHz mono s16le PCM."""
    pcm_bytes = trim_silence(pcm_bytes, sample_rate=sample_rate)
    aligned = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if aligned < 1024:
        return np.zeros((0, 13), dtype=np.float32)

    samples = np.frombuffer(pcm_bytes[:aligned], dtype="<i2").astype(np.float32) / 32768.0
    # Pre-emphasis
    emphasized = np.append(samples[0], samples[1:] - 0.97 * samples[:-1])

    frame_len = int(0.025 * sample_rate)  # 400
    hop_len = int(0.010 * sample_rate)    # 160
    n_fft = 512
    if len(emphasized) < frame_len:
        return np.zeros((0, 13), dtype=np.float32)

    n_frames = 1 + (len(emphasized) - frame_len) // hop_len
    idx = np.arange(frame_len)[None, :] + np.arange(n_frames)[:, None] * hop_len
    frames = emphasized[idx] * np.hanning(frame_len).astype(np.float32)

    mag = np.abs(np.fft.rfft(frames, n=n_fft)) ** 2
    mel_energy = np.maximum(mag @ _MEL_FB.T, 1e-10)
    log_mel = np.log(mel_energy)
    mfcc = log_mel @ _DCT_MAT.T

    # Cepstral mean-variance normalization per utterance for speaker/room robustness
    mean = np.mean(mfcc, axis=0, keepdims=True)
    std = np.std(mfcc, axis=0, keepdims=True) + 1e-6
    normalized = (mfcc - mean) / std
    # Unit-normalize each frame vector for cosine DTW
    norms = np.linalg.norm(normalized, axis=1, keepdims=True) + 1e-6
    return np.asarray(normalized / norms, dtype=np.float32)


def dtw_cosine_distance(seq_a: np.ndarray, seq_b: np.ndarray) -> float:
    """Compute length-normalized cosine DTW distance [0.0..2.0] between two MFCC sequences."""
    n, m = seq_a.shape[0], seq_b.shape[0]
    if n == 0 or m == 0:
        return 2.0
    # Reject wildly different utterance lengths (>2.2x ratio)
    if max(n, m) / max(1, min(n, m)) > 2.2:
        return 2.0

    # Pairwise cosine distance matrix: 1 - dot(a, b)
    cost = 1.0 - (seq_a @ seq_b.T)
    dp = np.full((n + 1, m + 1), np.inf, dtype=np.float32)
    dp[0, 0] = 0.0
    band = max(12, abs(n - m) + max(n, m) // 3)
    for i in range(1, n + 1):
        j_start = max(1, i - band)
        j_end = min(m, i + band)
        for j in range(j_start, j_end + 1):
            dp[i, j] = cost[i - 1, j - 1] + min(dp[i - 1, j], dp[i, j - 1], dp[i - 1, j - 1])
    return float(dp[n, m] / (n + m))


class VoiceprintMatcher:
    """Matches incoming speech segments against 3 enrolled personal wake-word samples."""

    def __init__(
        self,
        *,
        enroll_dir: Path = DEFAULT_ENROLL_DIR,
        base_threshold: float = 0.34,
    ) -> None:
        self._enroll_dir = enroll_dir
        self._base_threshold = base_threshold
        self._templates: list[np.ndarray] = []
        self._threshold: float = base_threshold
        self._last_mtime_sig: tuple[tuple[str, int], ...] = ()

    @property
    def enroll_dir(self) -> Path:
        return self._enroll_dir

    def status(self) -> dict[str, Any]:
        indices: list[int] = []
        for idx in range(1, MAX_ENROLLMENT_SAMPLES + 1):
            if (self._enroll_dir / f"sample_{idx}.wav").is_file():
                indices.append(idx)
        return {
            "enrolled_count": len(indices),
            "required": REQUIRED_ENROLLMENT_SAMPLES,
            "max_samples": MAX_ENROLLMENT_SAMPLES,
            "ready": len(indices) >= REQUIRED_ENROLLMENT_SAMPLES,
            "indices": indices,
        }

    def save_sample(self, index: int, wav_bytes: bytes) -> dict[str, Any]:
        if index < 1 or index > MAX_ENROLLMENT_SAMPLES:
            raise ValueError(f"sample_index must be 1..{MAX_ENROLLMENT_SAMPLES}")
        self._enroll_dir.mkdir(parents=True, exist_ok=True)
        path = self._enroll_dir / f"sample_{index}.wav"
        path.write_bytes(wav_bytes)
        self._last_mtime_sig = ()
        self.reload_if_changed()
        return self.status()

    def clear_samples(self) -> dict[str, Any]:
        for idx in range(1, MAX_ENROLLMENT_SAMPLES + 1):
            p = self._enroll_dir / f"sample_{idx}.wav"
            if p.is_file():
                p.unlink()
        self._templates = []
        self._last_mtime_sig = ()
        return self.status()

    def reload_if_changed(self) -> bool:
        if not self._enroll_dir.is_dir():
            self._templates = []
            return False
        files = sorted(self._enroll_dir.glob("sample_*.wav"))
        sig = tuple((f.name, f.stat().st_mtime_ns) for f in files)
        if sig == self._last_mtime_sig:
            return len(self._templates) >= REQUIRED_ENROLLMENT_SAMPLES
        self._last_mtime_sig = sig
        templates: list[np.ndarray] = []
        for f in files:
            try:
                pcm = wav_to_pcm16(f.read_bytes())
                mfcc = extract_mfcc(pcm)
                if mfcc.shape[0] >= 12:
                    templates.append(mfcc)
            except Exception as exc:
                logger.warning("Failed loading voiceprint '%s': %s", f, exc)
        self._templates = templates
        if len(templates) >= 2:
            dists = [
                dtw_cosine_distance(templates[i], templates[j])
                for i in range(len(templates))
                for j in range(i + 1, len(templates))
            ]
            # Adaptive threshold: allow slight natural variation around user's own 3 samples
            avg_self = sum(dists) / len(dists)
            self._threshold = max(0.24, min(0.42, avg_self * 1.38 + 0.04))
            logger.info(
                "Loaded %d voiceprint templates (self_dist=%.3f, threshold=%.3f)",
                len(templates),
                avg_self,
                self._threshold,
            )
        return len(self._templates) >= REQUIRED_ENROLLMENT_SAMPLES

    def is_ready(self) -> bool:
        return self.reload_if_changed()

    def match(self, pcm_bytes: bytes) -> tuple[bool, float]:
        """Compare candidate speech PCM against enrolled templates. Returns (matched, score)."""
        if not self.reload_if_changed():
            return False, 0.0
        candidate = extract_mfcc(pcm_bytes)
        if candidate.shape[0] < 12:
            return False, 0.0
        dists = [dtw_cosine_distance(candidate, tpl) for tpl in self._templates]
        best_dist = min(dists)
        avg_top2 = sum(sorted(dists)[:2]) / min(2, len(dists))
        matched = best_dist <= self._threshold and avg_top2 <= (self._threshold + 0.04)
        confidence = max(0.0, min(1.0, 1.0 - (best_dist / 0.8)))
        return matched, confidence
