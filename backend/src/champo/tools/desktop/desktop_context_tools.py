"""Read-only local desktop context tools for Calendar/Reminders and AI Agent Usage."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.weather_tools import DEFAULT_WEATHER_CACHE_PATH

DEFAULT_CALENDAR_EVENTS_PATH = (
    Path.home() / ".config" / "quickshell" / "data" / "calendar-events.json"
)
DEFAULT_AGENT_USAGE_PATH = (
    Path.home() / ".cache" / "quickshell" / "agent-usage" / "providers.json"
)


def format_weather_summary(
    cache_path: Path = DEFAULT_WEATHER_CACHE_PATH,
    *,
    include_hourly: bool = True,
    include_weekly: bool = True,
) -> str | None:
    """Return a concise text summary of the Quickshell weather cache, or None if missing."""
    if not cache_path.is_file():
        return None
    try:
        data: dict[str, Any] = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    location = str(data.get("location") or "Unknown location")
    current = data.get("current") or {}
    lines: list[str] = [f"Location: {location}"]
    if isinstance(current, dict) and current:
        temp = current.get("temperature")
        feels = current.get("apparentTemperature")
        hum = current.get("humidity")
        cond = current.get("condition", "Unknown")
        lines.append(
            f"Now: {temp}°C ({cond}), feels like {feels}°C, humidity {hum}%."
        )

    if include_hourly:
        hourly = data.get("hourly") or []
        if isinstance(hourly, list) and hourly:
            slots = [
                f"{h.get('time')} {h.get('temperature')}°C "
                f"({h.get('condition')}, {h.get('precipProb', 0)}% rain)"
                for h in hourly[:8]
                if isinstance(h, dict)
            ]
            if slots:
                lines.append("Next hours: " + "; ".join(slots))

    if include_weekly:
        daily = data.get("daily") or []
        if isinstance(daily, list) and daily:
            days = [
                f"{d.get('dayLabel')}: {d.get('tempMin')}–{d.get('tempMax')}°C "
                f"({d.get('condition')}, {d.get('precipProbMax', 0)}% rain)"
                for d in daily[:7]
                if isinstance(d, dict)
            ]
            if days:
                lines.append("7-day forecast: " + "; ".join(days))

    return "\n".join(lines)


def format_calendar_summary(
    events_path: Path = DEFAULT_CALENDAR_EVENTS_PATH,
    *,
    days_ahead: int = 30,
    target_date: str | None = None,
) -> str | None:
    """Return upcoming calendar holidays/reminders from Quickshell's calendar-events.json."""
    if not events_path.is_file():
        return None
    try:
        raw: dict[str, Any] = json.loads(events_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None

    today = date.today()
    if target_date:
        items = raw.get(target_date.strip())
        if isinstance(items, list) and items:
            return f"{target_date.strip()}: " + "; ".join(str(x) for x in items)
        return f"No calendar events or holidays on {target_date.strip()}."

    end_date = today + timedelta(days=max(1, days_ahead))
    lines: list[str] = []
    for key in sorted(raw.keys()):
        try:
            d = date.fromisoformat(key)
        except ValueError:
            continue
        if today <= d <= end_date:
            items = raw.get(key)
            if isinstance(items, list) and items:
                label = (
                    "Today"
                    if d == today
                    else ("Tomorrow" if d == today + timedelta(days=1) else key)
                )
                lines.append(f"- {label} ({key}): " + "; ".join(str(x) for x in items))

    if not lines:
        return (
            f"No calendar events or holidays in the next {days_ahead} days "
            f"(today is {today.isoformat()})."
        )
    return f"Calendar (today is {today.isoformat()}, next {days_ahead} days):\n" + "\n".join(lines)


def format_ai_usage_summary(usage_path: Path = DEFAULT_AGENT_USAGE_PATH) -> str | None:
    """Return remaining AI quota percentages from Quickshell's agent-usage cache."""
    if not usage_path.is_file():
        return None
    try:
        data: dict[str, Any] = json.loads(usage_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    providers = data.get("providers") or []
    if not isinstance(providers, list) or not providers:
        return None

    lines: list[str] = []
    updated_ms = data.get("updatedAtMs")
    if isinstance(updated_ms, (int, float)) and updated_ms > 0:
        dt = datetime.fromtimestamp(updated_ms / 1000.0).astimezone()
        lines.append(f"AI Usage (updated {dt.strftime('%Y-%m-%d %H:%M')}):")
    else:
        lines.append("AI Usage:")

    for prov in providers:
        if not isinstance(prov, dict):
            continue
        name = str(prov.get("name") or prov.get("id") or "Provider")
        if not prov.get("ready", False):
            err = str(prov.get("error") or "not ready")
            lines.append(f"- {name}: unavailable ({err})")
            continue
        groups = prov.get("groups") or []
        if not isinstance(groups, list) or not groups:
            lines.append(f"- {name}: ready (no quota buckets reported)")
            continue
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            gname = str(grp.get("name") or "")
            buckets = grp.get("buckets") or []
            parts: list[str] = []
            for b in buckets:
                if not isinstance(b, dict):
                    continue
                blabel = str(b.get("label") or b.get("window") or "Limit")
                rem = b.get("remainingPct")
                used = b.get("usedPct")
                reset = str(b.get("resetTime") or "").strip()
                part = f"{blabel}: {rem}% left ({used}% used)"
                if reset:
                    part += f" [resets {reset}]"
                parts.append(part)
            prefix = f"{name} — {gname}" if gname else name
            lines.append(f"- {prefix}: " + "; ".join(parts))

    return "\n".join(lines) if len(lines) > 1 else None


_WEATHER_CUES: tuple[str, ...] = (
    "weather",
    "forecast",
    "temperature",
    "rain",
    "raining",
    "humidity",
    "feels like",
    "panahon",
    "ulan",
)
_CALENDAR_CUES: tuple[str, ...] = (
    "calendar",
    "holiday",
    "holidays",
    "reminder",
    "reminders",
    "event",
    "events",
    "schedule",
    "upcoming",
)
_USAGE_CUES: tuple[str, ...] = (
    "usage",
    "quota",
    "limit",
    "limits",
    "remaining",
    "percent",
    "antigravity",
    "copilot",
    "credits",
    "token left",
    "tokens left",
)


def build_desktop_context_block(user_text: str) -> str:
    """Build an optional live desktop context snippet for prompts asking about local widgets."""
    lower = user_text.lower()
    sections: list[str] = []

    if any(cue in lower for cue in _WEATHER_CUES):
        w = format_weather_summary()
        if w:
            sections.append("[Live Desktop Weather]\n" + w)

    if any(cue in lower for cue in _CALENDAR_CUES):
        c = format_calendar_summary()
        if c:
            sections.append("[Live Desktop Calendar & Reminders]\n" + c)

    if any(cue in lower for cue in _USAGE_CUES):
        u = format_ai_usage_summary()
        if u:
            sections.append("[Live System Tray AI Usage Quotas]\n" + u)

    return "\n\n".join(sections)


class GetCalendarEventsArgs(BaseModel):
    """Arguments for get_calendar_events."""

    model_config = ConfigDict(extra="forbid")

    days_ahead: int = Field(
        default=30,
        ge=1,
        le=365,
        description="Number of days ahead from today to include.",
    )
    target_date: str | None = Field(
        default=None,
        description="Optional ISO date (YYYY-MM-DD) to inspect directly.",
    )


class GetCalendarEventsTool(BaseTool):
    """Read upcoming holidays and reminders from Quickshell's Calendar & Weather drawer."""

    name = "get_calendar_events"
    description = (
        "Read the user's upcoming holidays, events, and reminders from the desktop "
        "Calendar & Weather drawer (~/.config/quickshell/data/calendar-events.json)."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GetCalendarEventsArgs

    def __init__(self, *, events_path: Path = DEFAULT_CALENDAR_EVENTS_PATH) -> None:
        self._events_path = events_path

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, GetCalendarEventsArgs)
            else GetCalendarEventsArgs.model_validate(args)
        )
        summary = format_calendar_summary(
            self._events_path,
            days_ahead=parsed.days_ahead,
            target_date=parsed.target_date,
        )
        if summary is None:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Calendar events file not found at {self._events_path}.",
            )
        return ToolResult(call_id="", name=self.name, ok=True, content=summary)


class GetAIUsageArgs(BaseModel):
    """Arguments for get_ai_usage."""

    model_config = ConfigDict(extra="forbid")


class GetAIUsageTool(BaseTool):
    """Read live AI agent quota percentages from Quickshell's system tray usage cache."""

    name = "get_ai_usage"
    description = (
        "Read remaining AI quota percentages and reset times for Antigravity "
        "(Gemini, Claude/GPT) and Copilot from the desktop system tray usage tracker."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GetAIUsageArgs

    def __init__(self, *, usage_path: Path = DEFAULT_AGENT_USAGE_PATH) -> None:
        self._usage_path = usage_path

    async def execute(self, args: BaseModel) -> ToolResult:
        summary = format_ai_usage_summary(self._usage_path)
        if summary is None:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"AI usage cache not found at {self._usage_path}.",
            )
        return ToolResult(call_id="", name=self.name, ok=True, content=summary)
