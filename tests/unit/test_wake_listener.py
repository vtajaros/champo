"""Offline unit tests for sherpa-onnx wake-word tokenization and VAD utterance capture."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from champo.voice.wake_listener import (
    FRAME_SAMPLES,
    WakeUtteranceCapture,
    ensure_keywords_file,
    frame_rms,
    tokenize_keyword_phrase,
)


def _tone_frame(amplitude: int) -> bytes:
    return struct.pack(f"<{FRAME_SAMPLES}h", *([amplitude] * FRAME_SAMPLES))


def test_tokenize_keyword_phrase_and_keywords_file(tmp_path: Path) -> None:
    vocab = {"\u2581HE", "Y", "\u2581CHA", "M", "PO"}
    assert tokenize_keyword_phrase("Hey Champo", vocab) == "\u2581HE Y \u2581CHA M PO"

    tokens_txt = tmp_path / "tokens.txt"
    tokens_txt.write_text("\n".join(f"{tok} {i}" for i, tok in enumerate(sorted(vocab))) + "\n")
    out = ensure_keywords_file(tmp_path, ["Hey Champo"], tmp_path / "kw.txt")
    content = out.read_text(encoding="utf-8").strip()
    assert content == "\u2581HE Y \u2581CHA M PO :1.5 #0.25 @HEY_CHAMPO"

    with pytest.raises(ValueError, match="Cannot tokenize"):
        tokenize_keyword_phrase("ZEBRA", vocab)


def test_wake_utterance_capture_segments_speech_then_silence() -> None:
    cap = WakeUtteranceCapture(
        speech_threshold=0.02,
        ignore_initial_ms=64,
        silence_end_ms=96,
        no_speech_timeout_ms=500,
        max_duration_ms=2000,
        frame_ms=32,
    )
    silent = _tone_frame(0)
    loud = _tone_frame(6000)
    assert frame_rms(silent) == 0.0
    assert frame_rms(loud) > 0.1

    # First 2 frames ignored (chime bleed)
    assert cap.feed(loud)[0] is False
    assert cap.feed(loud)[0] is False
    # Speech frames
    assert cap.feed(loud)[0] is False
    assert cap.feed(loud)[0] is False
    # Trailing silence frames -> completes on 3rd silent frame (96ms)
    assert cap.feed(silent)[0] is False
    assert cap.feed(silent)[0] is False
    done, wav, dur_ms = cap.feed(silent)
    assert done is True
    assert wav is not None and wav[:4] == b"RIFF"
    assert dur_ms > 0


def test_wake_utterance_capture_times_out_when_no_speech() -> None:
    cap = WakeUtteranceCapture(
        speech_threshold=0.05,
        ignore_initial_ms=0,
        silence_end_ms=96,
        no_speech_timeout_ms=96,
        frame_ms=32,
    )
    silent = _tone_frame(0)
    assert cap.feed(silent)[0] is False
    assert cap.feed(silent)[0] is False
    done, wav, dur_ms = cap.feed(silent)
    assert done is True
    assert wav is None
    assert dur_ms == 0
