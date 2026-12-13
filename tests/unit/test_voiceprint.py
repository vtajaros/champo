"""Unit tests for STT transcript sanitization and 3-sample personal voiceprint matching."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from champo.voice.capture import pcm16_to_wav
from champo.voice.stt import sanitize_transcript
from champo.voice.voiceprint import (
    SAMPLE_RATE,
    VoiceprintMatcher,
    dtw_cosine_distance,
    extract_mfcc,
)


def _synth_chirp_pcm(
    *,
    duration_s: float = 0.7,
    f0: float = 280.0,
    f1: float = 720.0,
    amp: float = 0.5,
    noise_seed: int | None = None,
) -> bytes:
    """Generate a synthetic 16kHz mono s16le harmonic chirp resembling a short phrase."""
    n = int(SAMPLE_RATE * duration_s)
    t = np.linspace(0.0, duration_s, n, endpoint=False, dtype=np.float32)
    phase = 2.0 * math.pi * (f0 * t + 0.5 * (f1 - f0) * t * t / duration_s)
    sig = amp * (0.65 * np.sin(phase) + 0.35 * np.sin(2.0 * phase + 0.3))
    if noise_seed is not None:
        rng = np.random.default_rng(noise_seed)
        sig = sig + rng.normal(0.0, 0.015, size=n).astype(np.float32)
    pcm = np.clip(sig * 32767.0, -32768, 32767).astype("<i2")
    return pcm.tobytes()


# ---------------------------------------------------------------------------
# 1. STT transcript sanitization (anti-Russian / anti-boilerplate)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "Хорошо, дайте знать, чем могу помочь.",
        "Спасибо за просмотр!",
        "こんにちは世界",
        "안녕하세요",
        "مرحبا بالعالم",
        "Thank you for watching.",
        "Thanks for watching!",
        "Subtitles by Amara.org",
        "   ",
    ],
)
def test_sanitize_transcript_rejects_non_latin_and_boilerplate(raw: str) -> None:
    assert sanitize_transcript(raw) == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Hey Champo, set a timer for 5 minutes please.",
            "Hey Champo, set a timer for 5 minutes please.",
        ),
        ("Kumusta bro, buksan mo yung Firefox", "Kumusta bro, buksan mo yung Firefox"),
        ("  What's the weather today?  ", "What's the weather today?"),
    ],
)
def test_sanitize_transcript_preserves_english_and_taglish(raw: str, expected: str) -> None:
    assert sanitize_transcript(raw) == expected


# ---------------------------------------------------------------------------
# 2. Personal 3-sample voiceprint enrollment & DTW matching
# ---------------------------------------------------------------------------


def test_extract_mfcc_and_dtw_identity_vs_different() -> None:
    pcm_a = _synth_chirp_pcm(f0=260.0, f1=680.0, noise_seed=1)
    pcm_a2 = _synth_chirp_pcm(f0=265.0, f1=690.0, noise_seed=2)
    pcm_b = _synth_chirp_pcm(f0=1400.0, f1=300.0, noise_seed=3)

    mfcc_a = extract_mfcc(pcm_a)
    mfcc_a2 = extract_mfcc(pcm_a2)
    mfcc_b = extract_mfcc(pcm_b)

    assert mfcc_a.shape[1] == 13
    assert mfcc_a.shape[0] > 40

    dist_same = dtw_cosine_distance(mfcc_a, mfcc_a2)
    dist_diff = dtw_cosine_distance(mfcc_a, mfcc_b)
    assert dist_same < 0.15
    assert dist_diff > dist_same + 0.2


def test_voiceprint_matcher_enroll_match_and_clear(tmp_path: Path) -> None:
    matcher = VoiceprintMatcher(enroll_dir=tmp_path / "enroll")
    assert matcher.is_ready() is False
    assert matcher.status()["enrolled_count"] == 0

    for idx in (1, 2, 3):
        pcm = _synth_chirp_pcm(f0=260.0 + idx * 4.0, f1=680.0 + idx * 5.0, noise_seed=idx)
        res = matcher.save_sample(idx, pcm16_to_wav(pcm))
        assert res["enrolled_count"] == idx

    assert matcher.is_ready() is True
    assert matcher.status()["ready"] is True

    # Similar phrase matches
    candidate_ok = _synth_chirp_pcm(f0=266.0, f1=688.0, noise_seed=99)
    matched, conf = matcher.match(candidate_ok)
    assert matched is True
    assert conf > 0.5

    # Completely different frequency contour does not match
    candidate_bad = _synth_chirp_pcm(f0=1600.0, f1=220.0, noise_seed=100)
    matched_bad, _ = matcher.match(candidate_bad)
    assert matched_bad is False

    # Too-short / silent clip does not match
    matched_short, _ = matcher.match(b"\x00\x00" * 100)
    assert matched_short is False

    # Clear removes all samples
    cleared = matcher.clear_samples()
    assert cleared["enrolled_count"] == 0
    assert matcher.is_ready() is False


def test_voiceprint_matcher_rejects_invalid_index(tmp_path: Path) -> None:
    matcher = VoiceprintMatcher(enroll_dir=tmp_path / "enroll")
    with pytest.raises(ValueError, match="sample_index"):
        matcher.save_sample(6, b"RIFF")


def test_auto_router_balances_groq_and_gemini_and_keeps_failover() -> None:
    from champo.core.models import RoutingMode
    from champo.providers.router import ProviderRouter

    router = ProviderRouter()
    keys = {"groq": True, "gemini": True}

    r0 = router.decide(
        "open firefox",
        active_provider="groq",
        active_model="openai/gpt-oss-20b",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
        available_keys=keys,
        balance_turn_index=0,
    )
    r1 = router.decide(
        "what time is it",
        active_provider="groq",
        active_model="openai/gpt-oss-20b",
        routing_mode=RoutingMode.AUTO,
        fallback_enabled=True,
        default_groq_model="openai/gpt-oss-20b",
        default_gemini_model="gemini-3.5-flash-lite",
        available_keys=keys,
        balance_turn_index=1,
    )
    assert r0.provider_id == "groq"
    assert r0.fallback_provider_id == "gemini"
    assert r1.provider_id == "gemini"
    assert r1.fallback_provider_id == "groq"


def test_wake_listener_schedules_followup_after_speaking_ends(tmp_path: Path) -> None:
    from champo.voice.wake_listener import WakeDaemon

    listener = WakeDaemon(socket_path=tmp_path / "champo.sock")
    assert listener._followup_ready_at is None

    listener._on_remote_state("SPEAKING")
    assert listener._awaiting_followup is True
    assert listener._followup_ready_at is None

    listener._on_remote_state("IDLE")
    assert listener._followup_ready_at is not None


async def test_get_weather_tool_reads_quickshell_cache(tmp_path: Path) -> None:
    import json

    from champo.tools.desktop.weather_tools import GetWeatherTool

    cache = tmp_path / "current.json"
    cache.write_text(
        json.dumps(
            {
                "location": "Imus, Cavite, Philippines",
                "stale": False,
                "current": {
                    "temperature": 32.3,
                    "apparentTemperature": 34.1,
                    "humidity": 53,
                    "condition": "Clear",
                },
                "hourly": [
                    {"time": "15:00", "temperature": 32.0, "condition": "Clear", "precipProb": 4}
                ],
                "daily": [
                    {
                        "dayLabel": "Today",
                        "tempMin": 26.1,
                        "tempMax": 32.4,
                        "condition": "Light Drizzle",
                        "precipProbMax": 4,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    tool = GetWeatherTool(cache_path=cache)
    res = await tool.execute(tool.args_model.model_validate({}))
    assert res.ok is True
    assert "Imus, Cavite, Philippines" in res.content
    assert "32.3°C" in res.content
    assert "Today: 26.1–32.4°C" in res.content


def test_strip_markdown_never_leaves_stray_asterisks() -> None:
    from champo.voice.sentence_buffer import strip_markdown_for_speech

    raw = (
        "* **Tether:** Full control over timers.\n"
        "* **Weather & Calendar:** Real-time **local** weather."
    )
    cleaned = strip_markdown_for_speech(raw)
    assert "*" not in cleaned
    assert "Tether: Full control over timers." in cleaned
    assert "Weather & Calendar: Real-time local weather." in cleaned


def test_strip_markdown_speaks_latex_naturally() -> None:
    from champo.voice.sentence_buffer import strip_markdown_for_speech

    cleaned = strip_markdown_for_speech(r"$10,000\sqrt{2} \approx 14,142.1356$")
    assert "\\" not in cleaned
    assert "$" not in cleaned
    assert "square root of 2" in cleaned
    assert "approximately" in cleaned


async def test_stream_with_fallback_cascades_to_ollama_when_cloud_rate_limited() -> None:
    from collections.abc import AsyncIterator
    from typing import Any

    from champo.core.errors import ErrorCode, ProviderError
    from champo.core.models import (
        Message,
        ModelSpec,
        Role,
        StreamEvent,
        TextDeltaEvent,
        TurnCompleteEvent,
        Usage,
    )
    from champo.providers.base import BaseAIProvider, ProviderCapabilities
    from champo.providers.manager import ProviderManager
    from champo.providers.router import RouteDecision
    from champo.security.secrets import SecretStore

    class _FailingProvider(BaseAIProvider):
        capabilities = ProviderCapabilities()

        def __init__(self, pid: str) -> None:
            self.provider_id = pid
            self.label = pid
            self.default_model = f"{pid}-m"

        def model_specs(self) -> list[ModelSpec]:
            return [ModelSpec(id=self.default_model)]

        async def close(self) -> None:
            return None

        async def stream_turn(self, **_kwargs: Any) -> AsyncIterator[StreamEvent]:
            raise ProviderError(
                ErrorCode.RATE_LIMIT,
                f"{self.provider_id} busy",
                provider=self.provider_id,
                retryable=True,
            )
            yield TextDeltaEvent(delta="")

    class _LocalOllama(BaseAIProvider):
        provider_id = "ollama"
        label = "Ollama"
        default_model = "qwen3:4b"
        capabilities = ProviderCapabilities()

        def model_specs(self) -> list[ModelSpec]:
            return [ModelSpec(id="qwen3:4b")]

        async def close(self) -> None:
            return None

        async def is_reachable(self) -> bool:
            return True

        async def stream_turn(self, **_kwargs: Any) -> AsyncIterator[StreamEvent]:
            yield TextDeltaEvent(delta="Local Ollama reply!")
            yield TurnCompleteEvent(finish_reason="stop", usage=Usage())

    mgr = ProviderManager(
        providers={
            "groq": _FailingProvider("groq"),
            "gemini": _FailingProvider("gemini"),
            "ollama": _LocalOllama(),
        },
        secret_store=SecretStore(keyring_get=lambda _s, _u: None),
        fallback_enabled=True,
    )
    msg = Message(id="m1", session_id="s1", role=Role.USER, content="hi", created_at_ms=1)
    route = RouteDecision(
        provider_id="groq",
        model="groq-m",
        fallback_provider_id="gemini",
        fallback_model="gemini-m",
        reason="test",
    )
    envelopes = [
        env
        async for env in mgr.stream_with_fallback(
            messages=[msg],
            current_turn_message=msg,
            system_prompt="sys",
            tools=[],
            route=route,
            allow_history_on_fallback=True,
        )
    ]
    assert envelopes[0].provider_id == "ollama"
    assert envelopes[0].model == "qwen3:4b"
    assert envelopes[0].fallback_used is True
