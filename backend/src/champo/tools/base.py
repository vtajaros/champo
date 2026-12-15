"""Base tool contract and status/confirmation models for CHAMPO's 3-tier tool system."""

from __future__ import annotations

import shutil
from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel

from champo.core.models import PermissionTier, ToolDefinition, ToolResult

ToolStatus = Literal[
    "running",
    "awaiting_confirm",
    "succeeded",
    "denied",
    "failed",
    "timed_out",
]


class BaseTool(ABC):
    """Abstract base class for all CHAMPO tools.

    Subclasses declare metadata, permission tier, a Pydantic v2 argument schema,
    and optional required system binaries verified via ``shutil.which``.
    """

    name: str
    description: str
    tier: PermissionTier
    args_model: type[BaseModel]
    required_binaries: tuple[str, ...] = ()
    dev_only: bool = False

    def check_dependencies(self) -> list[str]:
        """Return names of any required binaries missing from PATH."""
        return [binary for binary in self.required_binaries if shutil.which(binary) is None]

    def to_definition(self) -> ToolDefinition:
        """Convert this tool's schema into a provider-agnostic ToolDefinition."""
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters_schema=self.args_model.model_json_schema(),
        )

    @abstractmethod
    async def execute(self, args: BaseModel) -> ToolResult:
        """Execute the tool with Pydantic-validated arguments."""


class ToolStatusUpdate(BaseModel):
    """Lifecycle status event emitted while validating, confirming, or running a tool."""

    call_id: str
    tool_name: str
    tier: PermissionTier
    status: ToolStatus
    summary: str
    toast: bool
    detail: str = ""
    output_dir: str | None = None


class ConfirmationRequest(BaseModel):
    """Pending Tier-2 confirmation request forwarded to connected UI/CLI clients."""

    confirm_id: str
    call_id: str
    tool_name: str
    tier: PermissionTier
    description: str
    arguments: dict[str, Any]
    expires_at_ms: int
    remaining_ms: int
    auto_open: bool = True


class ConfirmationDecision(BaseModel):
    """Resolved decision for a Tier-2 confirmation request."""

    confirm_id: str
    approved: bool
    timed_out: bool = False
