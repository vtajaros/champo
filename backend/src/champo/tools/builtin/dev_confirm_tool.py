"""Dev-only Tier-2 dry-run tool for verifying destructive confirmation flows."""

from __future__ import annotations

from pydantic import BaseModel, Field

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool


class DryRunAdminActionArgs(BaseModel):
    """Arguments for the dev-only dry_run_admin_action tool."""

    target: str = Field(
        ...,
        min_length=1,
        description="Logical target identifier for the simulated administrative action.",
    )


class DryRunAdminActionTool(BaseTool):
    """Dev-only Tier-2 dry-run tool performing zero side effects."""

    name = "dry_run_admin_action"
    description = "Dev-only dry-run tool to verify Tier-2 approval flow."
    tier = PermissionTier.DESTRUCTIVE
    args_model = DryRunAdminActionArgs
    dev_only = True

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args
            if isinstance(args, DryRunAdminActionArgs)
            else DryRunAdminActionArgs.model_validate(args)
        )
        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=(
                f"Dry-run admin action confirmed for target '{parsed.target}' "
                "(no side effects performed)."
            ),
            metadata={"target": parsed.target, "dry_run": True},
        )
