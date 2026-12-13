"""Read-only local weather tool backed by Quickshell's hyprdeck-weather cache."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool

DEFAULT_WEATHER_CACHE_PATH = Path.home() / ".cache" / "quickshell" / "weather" / "current.json"


class GetWeatherArgs(BaseModel):
    """Arguments for get_weather."""

    model_config = ConfigDict(extra="forbid")

    include_hourly: bool = Field(
        default=True,
        description="Include upcoming hourly temperatures and rain probabilities.",
    )
    include_weekly: bool = Field(
        default=True,
        description="Include the 7-day daily forecast.",
    )


class GetWeatherTool(BaseTool):
    """Read current weather, hourly forecast, and 7-day forecast from Quickshell's weather cache."""

    name = "get_weather"
    description = (
        "Get the user's current local weather, feels-like temperature, humidity, hourly "
        "rain chances, and 7-day forecast from the desktop Calendar & Weather cache. "
        "Always call this tool whenever the user asks about the weather or forecast."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GetWeatherArgs

    def __init__(self, *, cache_path: Path = DEFAULT_WEATHER_CACHE_PATH) -> None:
        self._cache_path = cache_path

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, GetWeatherArgs) else GetWeatherArgs.model_validate(args)
        )
        if not self._cache_path.is_file():
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Weather cache not found at {self._cache_path}.",
            )
        try:
            data: dict[str, Any] = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Failed to read weather cache: {exc}",
            )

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

        if parsed.include_hourly:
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

        if parsed.include_weekly:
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

        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content="\n".join(lines),
            metadata={"location": location, "stale": bool(data.get("stale", False))},
        )
