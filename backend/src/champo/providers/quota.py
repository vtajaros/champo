"""Provider quota, rate-limit header parsing, and reset-window helpers."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)


@dataclass(frozen=True)
class ProviderQuotaBaseline:
    """Default free-tier quota baseline used when a provider omits live rate-limit headers."""

    label: str
    requests_limit: int | None
    tokens_limit: int | None
    reset_utc_hour: int = 0  # 0 = UTC midnight, 8 = Pacific midnight (PST)
    unlimited: bool = False


_DEFAULT_BASELINES: dict[str, ProviderQuotaBaseline] = {
    "groq": ProviderQuotaBaseline(
        label="Groq",
        requests_limit=1_000,
        tokens_limit=200_000,
        reset_utc_hour=0,
    ),
    "gemini": ProviderQuotaBaseline(
        label="Gemini",
        requests_limit=1_000,
        tokens_limit=250_000,
        reset_utc_hour=8,
    ),
    "cloudflare": ProviderQuotaBaseline(
        label="Cloudflare",
        requests_limit=500,
        tokens_limit=150_000,
        reset_utc_hour=0,
    ),
    "openrouter": ProviderQuotaBaseline(
        label="OpenRouter",
        requests_limit=50,
        tokens_limit=100_000,
        reset_utc_hour=0,
    ),
    "nvidia": ProviderQuotaBaseline(
        label="NVIDIA",
        requests_limit=1_000,
        tokens_limit=200_000,
        reset_utc_hour=0,
    ),
    "ollama": ProviderQuotaBaseline(
        label="Ollama",
        requests_limit=None,
        tokens_limit=None,
        unlimited=True,
    ),
}


def get_quota_baseline(provider_id: str) -> ProviderQuotaBaseline:
    """Return baseline quota metadata for a provider_id."""
    return _DEFAULT_BASELINES.get(
        provider_id,
        ProviderQuotaBaseline(
            label=provider_id.capitalize(),
            requests_limit=500,
            tokens_limit=100_000,
            reset_utc_hour=0,
        ),
    )


def parse_reset_duration_sec(raw: str | None) -> float | None:
    """Parse rate-limit reset strings like '2m59.56s', '1h20m', '45', or '500ms' into seconds."""
    if not raw:
        return None
    val = str(raw).strip()
    if not val:
        return None
    # Pure numeric seconds or epoch timestamp
    try:
        num = float(val)
        if num > 1_000_000_000:
            # Unix epoch seconds (or ms)
            if num > 1_000_000_000_000:
                num /= 1000.0
            return max(0.0, num - time.time())
        return max(0.0, num)
    except ValueError:
        pass

    matches = _DURATION_PART_RE.findall(val)
    if not matches:
        return None
    total_sec = 0.0
    for amount_str, unit in matches:
        amount = float(amount_str)
        u = unit.lower()
        if u == "h":
            total_sec += amount * 3600.0
        elif u == "m":
            total_sec += amount * 60.0
        elif u == "s":
            total_sec += amount
        elif u == "ms":
            total_sec += amount / 1000.0
    return max(0.0, total_sec)


def _parse_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def parse_rate_limit_headers(
    headers: Mapping[str, str] | None,
    *,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """Extract normalized rate-limit quota fields from HTTP response headers."""
    if not headers:
        return None
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    now = now_ms if now_ms is not None else int(time.time() * 1000)

    req_limit = _parse_int(lower.get("x-ratelimit-limit-requests"))
    req_rem = _parse_int(lower.get("x-ratelimit-remaining-requests"))
    tok_limit = _parse_int(lower.get("x-ratelimit-limit-tokens"))
    tok_rem = _parse_int(lower.get("x-ratelimit-remaining-tokens"))

    req_reset_sec = parse_reset_duration_sec(lower.get("x-ratelimit-reset-requests"))
    tok_reset_sec = parse_reset_duration_sec(lower.get("x-ratelimit-reset-tokens"))
    retry_after_sec = parse_reset_duration_sec(lower.get("retry-after"))

    if (
        req_limit is None
        and req_rem is None
        and tok_limit is None
        and tok_rem is None
        and req_reset_sec is None
        and tok_reset_sec is None
        and retry_after_sec is None
    ):
        return None

    reset_candidates = [s for s in (req_reset_sec, tok_reset_sec, retry_after_sec) if s is not None]
    reset_at_ms = (
        now + int(max(reset_candidates) * 1000) if reset_candidates else None
    )
    return {
        "requests_limit": req_limit,
        "requests_remaining": req_rem,
        "tokens_limit": tok_limit,
        "tokens_remaining": tok_rem,
        "reset_at_ms": reset_at_ms,
        "retry_after_sec": retry_after_sec,
        "observed_at_ms": now,
    }


def next_daily_reset_ms(reset_utc_hour: int = 0, *, now_ms: int | None = None) -> int:
    """Return epoch milliseconds of the next daily quota reset at reset_utc_hour UTC."""
    now_dt = (
        datetime.fromtimestamp(now_ms / 1000.0, tz=UTC)
        if now_ms is not None
        else datetime.now(tz=UTC)
    )
    candidate = now_dt.replace(hour=reset_utc_hour % 24, minute=0, second=0, microsecond=0)
    if candidate <= now_dt:
        candidate += timedelta(days=1)
    return int(candidate.timestamp() * 1000)
