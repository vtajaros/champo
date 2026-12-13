"""Tier-0 read-only built-in tool for querying the current local or IANA time."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool


class GetCurrentTimeArgs(BaseModel):
    """Arguments for the get_current_time tool."""

    timezone: str | None = Field(
        default=None,
        description=(
            "Optional IANA timezone name (e.g., 'UTC', 'Asia/Manila', 'America/New_York'). "
            "Omit to use the local system timezone."
        ),
    )

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("Timezone must be a non-empty IANA timezone name or null.")
        try:
            ZoneInfo(stripped)
        except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
            raise ValueError(f"Unknown or invalid IANA timezone: '{stripped}'") from exc
        return stripped


class GetCurrentTimeTool(BaseTool):
    """Return the current date and time in ISO-8601 and human-readable formats."""

    name = "get_current_time"
    description = (
        "Get the current date and time in ISO-8601 and human-readable format for the "
        "local timezone or a requested IANA timezone."
    )
    tier = PermissionTier.READ_ONLY
    args_model = GetCurrentTimeArgs

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, GetCurrentTimeArgs)
            else GetCurrentTimeArgs.model_validate(args)
        )
        if parsed.timezone is not None:
            tz = ZoneInfo(parsed.timezone)
            now = datetime.now(tz)
            tz_label = parsed.timezone
        else:
            now = datetime.now().astimezone()
            tz_label = now.tzname() or "local"

        iso_str = now.isoformat(timespec="seconds")
        human_str = now.strftime("%A, %B %d, %Y %H:%M:%S %Z").strip()
        content = f"{iso_str} ({human_str})"
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=content,
            metadata={
                "iso": iso_str,
                "human": human_str,
                "timezone": tz_label,
            },
        )
