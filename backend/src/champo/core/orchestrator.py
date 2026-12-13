"""Turn lifecycle orchestrator coordinating FSM, providers, tools, and session state."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from champo.config import ChampoConfig
from champo.core.errors import ChampoError, ErrorCode, ProviderError
from champo.core.fsm import AssistantFSM
from champo.core.models import (
    AssistantState,
    ContextTransferPolicy,
    GenerationOptions,
    Message,
    Role,
    RoutingMode,
    Session,
    TextDeltaEvent,
    ThinkingLevel,
    ToolCall,
    ToolCallEvent,
    TurnCompleteEvent,
    Usage,
)
from champo.providers.manager import ProviderManager
from champo.providers.router import RouteDecision
from champo.storage.session import SessionStore
from champo.tools.base import ConfirmationRequest, ToolStatusUpdate
from champo.tools.registry import ConfirmationGate, ToolRegistry

DEFAULT_SYSTEM_PROMPT: str = (
    "You are Champo, a composed, attentive desktop assistant styled after a refined "
    "Siamese cat butler on Arch Linux and Hyprland. Be concise, accurate, and polite "
    "with a light touch of dignified charm—never verbose or theatrical. Use available "
    "tools when real-time system or clock information is needed, respect permission "
    "boundaries, and clearly report when an action is denied or unavailable."
)

_HISTORY_PAGE_SIZE = 500


def _default_now_ms() -> int:
    return int(time.time() * 1000)


@runtime_checkable
class OrchestratorEventSink(Protocol):
    """Typed async event sink matching SOCKET_CONTRACT.md server -> client events."""

    async def on_state_changed(
        self,
        state: AssistantState,
        prev_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None: ...

    async def on_text_chunk(
        self,
        turn_id: str,
        seq: int,
        delta: str,
        provider: str,
        model: str,
    ) -> None: ...

    async def on_tool_status(
        self,
        turn_id: str,
        update: ToolStatusUpdate,
    ) -> None: ...

    async def on_confirm_request(
        self,
        turn_id: str,
        request: ConfirmationRequest,
    ) -> None: ...

    async def on_turn_done(
        self,
        turn_id: str,
        session_id: str,
        cancelled: bool,
        message: Message | None,
        provider: str,
        model: str,
        fallback_used: bool,
        context_isolated: bool,
        usage: Usage,
    ) -> None: ...

    async def on_error(
        self,
        code: ErrorCode,
        message: str,
        recoverable: bool,
        provider: str | None,
        turn_id: str | None,
    ) -> None: ...


@dataclass
class ActiveTurnState:
    """In-flight streaming turn metadata used for mid-turn snapshot reconnect replay."""

    turn_id: str
    session_id: str
    provider: str
    model: str
    partial_text: str = ""
    last_seq: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        """Project to SOCKET_CONTRACT.md §3.1 active_turn payload shape."""
        return {
            "turn_id": self.turn_id,
            "provider": self.provider,
            "model": self.model,
            "partial_text": self.partial_text,
            "last_seq": self.last_seq,
        }


@dataclass(frozen=True)
class ProviderSetResult:
    """Outcome of Orchestrator.set_provider indicating applied vs pending transfer."""

    applied: bool
    session_reset: bool
    pending_transfer: dict[str, Any] | None = None
    provider_update_payload: dict[str, Any] | None = None


class Orchestrator:
    """Authoritative backend coordinator for turns, bounded tool loops, and state snapshots."""

    def __init__(
        self,
        *,
        config: ChampoConfig,
        fsm: AssistantFSM,
        provider_manager: ProviderManager,
        tool_registry: ToolRegistry,
        session_store: SessionStore,
        confirmation_gate: ConfirmationGate,
        event_sink: OrchestratorEventSink | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        now_ms: Callable[[], int] = _default_now_ms,
    ) -> None:
        self._config = config
        self._fsm = fsm
        self._provider_manager = provider_manager
        self._tool_registry = tool_registry
        self._session_store = session_store
        self._confirmation_gate = confirmation_gate
        self._event_sink = event_sink
        self._system_prompt = system_prompt
        self._now_ms = now_ms

        self._active_task: asyncio.Task[None] | None = None
        self._active_turn: ActiveTurnState | None = None

        self._fsm.add_listener(self._on_fsm_transition)

    @property
    def config(self) -> ChampoConfig:
        return self._config

    @property
    def fsm(self) -> AssistantFSM:
        return self._fsm

    @property
    def provider_manager(self) -> ProviderManager:
        return self._provider_manager

    @property
    def tool_registry(self) -> ToolRegistry:
        return self._tool_registry

    @property
    def session_store(self) -> SessionStore:
        return self._session_store

    @property
    def confirmation_gate(self) -> ConfirmationGate:
        return self._confirmation_gate

    @property
    def active_turn(self) -> ActiveTurnState | None:
        return self._active_turn

    @property
    def is_busy(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def set_event_sink(self, event_sink: OrchestratorEventSink | None) -> None:
        """Attach or replace the async event sink."""
        self._event_sink = event_sink

    async def _on_fsm_transition(
        self,
        prev_state: AssistantState,
        state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_state_changed(
                state=state,
                prev_state=prev_state,
                turn_id=turn_id,
                reason=reason,
            )

    async def _emit_text_chunk(
        self,
        *,
        turn_id: str,
        seq: int,
        delta: str,
        provider: str,
        model: str,
    ) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_text_chunk(
                turn_id=turn_id,
                seq=seq,
                delta=delta,
                provider=provider,
                model=model,
            )

    async def _emit_tool_status(self, turn_id: str, update: ToolStatusUpdate) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_tool_status(turn_id=turn_id, update=update)

    async def _emit_confirm_request(
        self,
        turn_id: str,
        request: ConfirmationRequest,
    ) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_confirm_request(turn_id=turn_id, request=request)

    async def _emit_turn_done(
        self,
        *,
        turn_id: str,
        session_id: str,
        cancelled: bool,
        message: Message | None,
        provider: str,
        model: str,
        fallback_used: bool,
        context_isolated: bool,
        usage: Usage,
    ) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_turn_done(
                turn_id=turn_id,
                session_id=session_id,
                cancelled=cancelled,
                message=message,
                provider=provider,
                model=model,
                fallback_used=fallback_used,
                context_isolated=context_isolated,
                usage=usage,
            )

    async def _emit_error(
        self,
        *,
        code: ErrorCode,
        message: str,
        recoverable: bool,
        provider: str | None,
        turn_id: str | None,
    ) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_error(
                code=code,
                message=message,
                recoverable=recoverable,
                provider=provider,
                turn_id=turn_id,
            )

    async def _list_all_messages(self, session_id: str) -> list[Message]:
        """Collect all persisted messages in ascending seq order via SessionStore pagination."""
        pages: list[list[Message]] = []
        before_seq: int | None = None
        while True:
            batch, has_more = await self._session_store.list_messages(
                session_id,
                limit=_HISTORY_PAGE_SIZE,
                before_seq=before_seq,
            )
            if not batch:
                break
            pages.append(batch)
            if not has_more:
                break
            before_seq = batch[0].seq
        ordered: list[Message] = []
        for page in reversed(pages):
            ordered.extend(page)
        return ordered

    def _options_for_target(self, provider_id: str, model: str) -> GenerationOptions:
        """Build GenerationOptions with thinking_level filtered for target model support."""
        level = self._provider_manager.thinking_level
        if level is not None:
            provider = self._provider_manager.get_provider(provider_id)
            spec = provider.get_model_spec(model)
            if spec is None or level not in spec.supported_thinking_levels:
                level = None
        return GenerationOptions(thinking_level=level)

    async def _provider_update_payload(self) -> dict[str, Any]:
        """Build SOCKET_CONTRACT.md §3.1b provider.updated payload fields."""
        return {
            "active_provider": self._provider_manager.active_provider,
            "active_model": self._provider_manager.active_model,
            "routing_mode": self._provider_manager.routing_mode.value,
            "fallback_enabled": self._provider_manager.fallback_enabled,
            "context_transfer_policy": self._provider_manager.context_transfer_policy.value,
            "thinking_level": (
                self._provider_manager.thinking_level.value
                if self._provider_manager.thinking_level is not None
                else None
            ),
            "providers": await self._provider_manager.provider_catalog_snapshot(),
        }

    async def start_turn(
        self,
        text: str,
        *,
        session_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> tuple[str, str]:
        """Validate and launch a non-blocking turn task, returning (turn_id, session_id)."""
        cleaned_text = text.strip()
        if not cleaned_text:
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message="Message text must not be empty.",
                recoverable=True,
            )
        if self.is_busy:
            raise ChampoError(
                code=ErrorCode.BUSY,
                message="Another turn is already in progress.",
                recoverable=True,
            )

        effective_provider_override = provider
        if provider is not None:
            self._provider_manager.validate_selection(provider, model, None)
        elif model is not None:
            self._provider_manager.validate_selection(
                self._provider_manager.active_provider,
                model,
                None,
            )
            effective_provider_override = self._provider_manager.active_provider

        if session_id is not None:
            session = await self._session_store.get_session(session_id)
            if session is None:
                raise ChampoError(
                    code=ErrorCode.NOT_FOUND,
                    message=f"Session not found: '{session_id}'.",
                    recoverable=True,
                )
        else:
            session = await self._session_store.get_or_create_active()

        route = await self._provider_manager.decide_route(
            cleaned_text,
            provider_override=effective_provider_override,
            model_override=model,
        )

        turn_id = f"turn_{uuid.uuid4().hex[:12]}"
        self._active_turn = ActiveTurnState(
            turn_id=turn_id,
            session_id=session.id,
            provider=route.provider_id,
            model=route.model,
            partial_text="",
            last_seq=0,
        )
        self._active_task = asyncio.create_task(
            self._run_turn(
                turn_id=turn_id,
                session=session,
                user_text=cleaned_text,
                route=route,
                explicit_provider_override=provider,
            ),
            name=f"champo-turn-{turn_id}",
        )
        return turn_id, session.id

    async def wait_for_active_turn(self) -> None:
        """Await completion of the currently running turn, if any."""
        task = self._active_task
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def cancel_turn(self, turn_id: str | None = None) -> bool:
        """Cancel the active turn (matching turn_id if provided) and clear pending confirms."""
        task = self._active_task
        active = self._active_turn
        if task is None or task.done():
            return False
        if turn_id is not None and (active is None or active.turn_id != turn_id):
            return False

        self._confirmation_gate.cancel_all()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        # If cancelled before _run_turn entered its try/except block, finalize cleanly here.
        if active is not None and self._active_turn is active:
            self._active_turn = None
            if self._fsm.state is not AssistantState.IDLE:
                await self._fsm.transition(
                    AssistantState.IDLE,
                    turn_id=active.turn_id,
                    reason="turn_cancelled",
                )
            await self._emit_turn_done(
                turn_id=active.turn_id,
                session_id=active.session_id,
                cancelled=True,
                message=None,
                provider=active.provider,
                model=active.model,
                fallback_used=False,
                context_isolated=False,
                usage=Usage(),
            )
        return True

    async def reset_session(self) -> Session:
        """Reset to a fresh active session scoped to the current active provider."""
        if self.is_busy:
            raise ChampoError(
                code=ErrorCode.BUSY,
                message="Cannot reset session while a turn is active.",
                recoverable=True,
            )
        return await self._session_store.reset_session(
            provider_scope=self._provider_manager.active_provider
        )

    async def set_provider(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        routing_mode: RoutingMode | None = None,
        fallback_enabled: bool | None = None,
        context_transfer_policy: ContextTransferPolicy | None = None,
        thinking_level: ThinkingLevel | None = None,
        clear_thinking_level: bool = False,
        transfer_decision: Literal["carry_over", "isolated"] | None = None,
    ) -> ProviderSetResult:
        """Validate and apply provider/model/policy updates with cross-provider context gating."""
        if self.is_busy:
            raise ChampoError(
                code=ErrorCode.BUSY,
                message="Cannot update provider settings while a turn is active.",
                recoverable=True,
            )

        target_provider = (
            provider if provider is not None else self._provider_manager.active_provider
        )
        if model is not None:
            target_model: str | None = model
        elif provider is not None and provider != self._provider_manager.active_provider:
            target_model = None
        else:
            target_model = self._provider_manager.active_model

        if clear_thinking_level:
            candidate_thinking: ThinkingLevel | None = None
        elif thinking_level is not None:
            candidate_thinking = thinking_level
        else:
            prov_obj = self._provider_manager.get_provider(target_provider)
            preview_model = target_model if target_model is not None else prov_obj.default_model
            spec = prov_obj.get_model_spec(preview_model)
            current_tl = self._provider_manager.thinking_level
            if (
                current_tl is not None
                and spec is not None
                and current_tl in spec.supported_thinking_levels
            ):
                candidate_thinking = current_tl
            else:
                candidate_thinking = None

        resolved_provider, resolved_model, resolved_thinking = (
            self._provider_manager.validate_selection(
                target_provider,
                target_model,
                candidate_thinking,
            )
        )

        session_reset = False
        session: Session | None = None
        if provider is not None:
            session = await self._session_store.get_or_create_active()
            all_messages = await self._list_all_messages(session.id)
            current_provider = session.provider_scope or self._provider_manager.active_provider
            has_messages = len(all_messages) > 0

            prev_policy = self._provider_manager.context_transfer_policy
            if context_transfer_policy is not None:
                self._provider_manager.context_transfer_policy = context_transfer_policy
            try:
                action = self._provider_manager.check_context_transfer(
                    current_provider=current_provider,
                    target_provider=resolved_provider,
                    session_has_messages=has_messages,
                    transfer_decision=transfer_decision,
                )
            finally:
                self._provider_manager.context_transfer_policy = prev_policy

            if action == "ask_user":
                return ProviderSetResult(
                    applied=False,
                    session_reset=False,
                    pending_transfer={
                        "session_id": session.id,
                        "from_provider": current_provider,
                        "to_provider": resolved_provider,
                        "to_model": resolved_model,
                        "message_count": len(all_messages),
                    },
                    provider_update_payload=None,
                )
            session_reset = action == "proceed_isolated"

        # Apply validated updates atomically now that transfer gating passed.
        self._provider_manager.active_provider = resolved_provider
        self._provider_manager.active_model = resolved_model
        self._provider_manager.thinking_level = resolved_thinking
        if routing_mode is not None:
            self._provider_manager.routing_mode = routing_mode
        if fallback_enabled is not None:
            self._provider_manager.fallback_enabled = fallback_enabled
        if context_transfer_policy is not None:
            self._provider_manager.context_transfer_policy = context_transfer_policy

        if provider is not None and session is not None:
            if session_reset:
                await self._session_store.reset_session(provider_scope=resolved_provider)
            else:
                await self._session_store.set_provider_scope(session.id, resolved_provider)

        return ProviderSetResult(
            applied=True,
            session_reset=session_reset,
            pending_transfer=None,
            provider_update_payload=await self._provider_update_payload(),
        )

    def resolve_confirmation(self, confirm_id: str, approved: bool) -> bool:
        """Resolve a pending Tier-2 confirmation request once."""
        return self._confirmation_gate.resolve(confirm_id, approved)

    async def build_snapshot(self, *, message_limit: int = 50) -> dict[str, Any]:
        """Build the authoritative SOCKET_CONTRACT.md §3.1 snapshot payload."""
        now = self._now_ms()
        session = await self._session_store.get_or_create_active()
        messages, has_more = await self._session_store.list_messages(
            session.id,
            limit=message_limit,
        )
        active = self._active_turn
        active_turn_id = active.turn_id if active is not None else None
        pending_requests = self._confirmation_gate.list_pending(now_ms=now)
        pending_payload = [
            {
                "confirm_id": req.confirm_id,
                "turn_id": active_turn_id,
                "call_id": req.call_id,
                "tool_name": req.tool_name,
                "tier": int(req.tier),
                "description": req.description,
                "arguments": req.arguments,
                "expires_at_ms": req.expires_at_ms,
                "remaining_ms": req.remaining_ms,
                "auto_open": req.auto_open,
            }
            for req in pending_requests
        ]

        return {
            "type": "snapshot",
            "protocol_version": 1,
            "server_time_ms": now,
            "state": self._fsm.state.value,
            "session_id": session.id,
            "active_turn_id": active_turn_id,
            "active_turn": active.to_public_dict() if active is not None else None,
            "active_provider": self._provider_manager.active_provider,
            "active_model": self._provider_manager.active_model,
            "routing_mode": self._provider_manager.routing_mode.value,
            "fallback_enabled": self._provider_manager.fallback_enabled,
            "context_transfer_policy": self._provider_manager.context_transfer_policy.value,
            "thinking_level": (
                self._provider_manager.thinking_level.value
                if self._provider_manager.thinking_level is not None
                else None
            ),
            "providers": await self._provider_manager.provider_catalog_snapshot(),
            "messages": [m.to_public_dict() for m in messages],
            "has_more_messages": has_more,
            "oldest_seq": messages[0].seq if messages else None,
            "pending_confirmations": pending_payload,
            "usage_session": self._provider_manager.usage_snapshot(),
        }

    async def _transition_error_and_recover(self, turn_id: str, reason: str) -> None:
        """Transition FSM to ERROR (if not already) then cleanly recover to IDLE."""
        if self._fsm.state is not AssistantState.ERROR:
            await self._fsm.transition(
                AssistantState.ERROR,
                turn_id=turn_id,
                reason=reason,
            )
        await self._fsm.transition(
            AssistantState.IDLE,
            turn_id=turn_id,
            reason="error_recovered",
        )

    async def _run_turn(
        self,
        *,
        turn_id: str,
        session: Session,
        user_text: str,
        route: RouteDecision,
        explicit_provider_override: str | None,
    ) -> None:
        active_provider = route.provider_id
        active_model = route.model
        current_route = route
        fallback_used = False
        context_isolated = False
        total_prompt_tokens = 0
        total_completion_tokens = 0

        try:
            if self._fsm.state is AssistantState.ERROR:
                await self._fsm.transition(
                    AssistantState.IDLE,
                    turn_id=turn_id,
                    reason="recover_from_error",
                )
            await self._fsm.transition(
                AssistantState.PROCESSING,
                turn_id=turn_id,
                reason="streaming_response",
            )

            prior_messages = await self._list_all_messages(session.id)
            if session.provider_scope is None:
                if (
                    explicit_provider_override is not None
                    and explicit_provider_override != self._provider_manager.active_provider
                ):
                    effective_scope = self._provider_manager.active_provider
                else:
                    effective_scope = route.provider_id
                await self._session_store.set_provider_scope(session.id, effective_scope)
            else:
                effective_scope = session.provider_scope

            allow_carry = (
                self._provider_manager.context_transfer_policy
                is ContextTransferPolicy.CARRY_OVER
            )
            if not allow_carry and (
                (
                    explicit_provider_override is not None
                    and explicit_provider_override != effective_scope
                )
                or (route.provider_id != effective_scope and len(prior_messages) > 0)
            ):
                context_isolated = True

            user_msg = Message(
                id=f"msg_{uuid.uuid4().hex[:12]}",
                session_id=session.id,
                role=Role.USER,
                content=user_text,
                provider=None,
                model=None,
                created_at_ms=self._now_ms(),
            )
            user_msg = await self._session_store.append_message(session.id, user_msg)

            turn_messages: list[Message] = [user_msg]
            full_history: list[Message] = [*prior_messages, user_msg]
            tools = self._tool_registry.list_definitions(
                include_dev=self._config.enable_dev_tools
            )

            chunk_seq = 0
            tool_rounds_executed = 0
            max_tool_rounds = self._config.max_tool_rounds

            while True:
                request_messages = (
                    list(turn_messages) if context_isolated else list(full_history)
                )
                round_text_parts: list[str] = []
                round_tool_calls: list[ToolCall] = []
                round_provider_metadata: dict[str, Any] = {}
                fallback_error_emitted = False

                async for envelope in self._provider_manager.stream_with_fallback(
                    messages=request_messages,
                    current_turn_message=user_msg,
                    system_prompt=self._system_prompt,
                    tools=tools,
                    route=current_route,
                    allow_history_on_fallback=allow_carry and not context_isolated,
                    options=self._options_for_target(
                        current_route.provider_id,
                        current_route.model,
                    ),
                ):
                    active_provider = envelope.provider_id
                    active_model = envelope.model
                    if self._active_turn is not None:
                        self._active_turn.provider = active_provider
                        self._active_turn.model = active_model

                    if envelope.fallback_used:
                        fallback_used = True
                        if envelope.context_isolated:
                            context_isolated = True
                        current_route = RouteDecision(
                            provider_id=active_provider,
                            model=active_model,
                            fallback_provider_id=None,
                            fallback_model=None,
                            reason="fallback_pinned",
                        )
                        if envelope.fallback_error is not None and not fallback_error_emitted:
                            fallback_error_emitted = True
                            fb_err = envelope.fallback_error
                            iso_note = (
                                " (current turn isolated)"
                                if envelope.context_isolated
                                else ""
                            )
                            await self._emit_error(
                                code=fb_err.code,
                                message=(
                                    f"{fb_err.message}; fell back to "
                                    f"{active_provider}{iso_note}."
                                ),
                                recoverable=True,
                                provider=fb_err.provider,
                                turn_id=turn_id,
                            )

                    event = envelope.event
                    if isinstance(event, TextDeltaEvent):
                        round_text_parts.append(event.delta)
                        chunk_seq += 1
                        if self._active_turn is not None:
                            self._active_turn.partial_text += event.delta
                            self._active_turn.last_seq = chunk_seq
                        await self._emit_text_chunk(
                            turn_id=turn_id,
                            seq=chunk_seq,
                            delta=event.delta,
                            provider=active_provider,
                            model=active_model,
                        )
                    elif isinstance(event, ToolCallEvent):
                        round_tool_calls.append(event.tool_call)
                    elif isinstance(event, TurnCompleteEvent):
                        total_prompt_tokens += event.usage.prompt_tokens
                        total_completion_tokens += event.usage.completion_tokens
                        if event.provider_metadata:
                            round_provider_metadata.update(event.provider_metadata)

                round_text = "".join(round_text_parts)

                if not round_tool_calls:
                    final_msg = Message(
                        id=f"msg_{uuid.uuid4().hex[:12]}",
                        session_id=session.id,
                        role=Role.ASSISTANT,
                        content=round_text,
                        provider=active_provider,
                        model=active_model,
                        created_at_ms=self._now_ms(),
                        provider_metadata=round_provider_metadata,
                    )
                    final_msg = await self._session_store.append_message(session.id, final_msg)
                    await self._fsm.transition(
                        AssistantState.IDLE,
                        turn_id=turn_id,
                        reason="turn_complete",
                    )
                    self._active_turn = None
                    await self._emit_turn_done(
                        turn_id=turn_id,
                        session_id=session.id,
                        cancelled=False,
                        message=final_msg,
                        provider=active_provider,
                        model=active_model,
                        fallback_used=fallback_used,
                        context_isolated=context_isolated,
                        usage=Usage(
                            prompt_tokens=total_prompt_tokens,
                            completion_tokens=total_completion_tokens,
                        ),
                    )
                    return

                if tool_rounds_executed >= max_tool_rounds:
                    await self._emit_error(
                        code=ErrorCode.TIMEOUT,
                        message=f"Maximum tool rounds ({max_tool_rounds}) exceeded.",
                        recoverable=True,
                        provider=active_provider,
                        turn_id=turn_id,
                    )
                    await self._fsm.transition(
                        AssistantState.IDLE,
                        turn_id=turn_id,
                        reason="max_tool_rounds_exceeded",
                    )
                    self._active_turn = None
                    await self._emit_turn_done(
                        turn_id=turn_id,
                        session_id=session.id,
                        cancelled=False,
                        message=None,
                        provider=active_provider,
                        model=active_model,
                        fallback_used=fallback_used,
                        context_isolated=context_isolated,
                        usage=Usage(
                            prompt_tokens=total_prompt_tokens,
                            completion_tokens=total_completion_tokens,
                        ),
                    )
                    return

                assistant_tc_msg = Message(
                    id=f"msg_{uuid.uuid4().hex[:12]}",
                    session_id=session.id,
                    role=Role.ASSISTANT,
                    content=round_text,
                    tool_calls=round_tool_calls,
                    provider=active_provider,
                    model=active_model,
                    created_at_ms=self._now_ms(),
                    provider_metadata=round_provider_metadata,
                )
                assistant_tc_msg = await self._session_store.append_message(
                    session.id,
                    assistant_tc_msg,
                )
                turn_messages.append(assistant_tc_msg)
                full_history.append(assistant_tc_msg)

                await self._fsm.transition(
                    AssistantState.EXECUTING,
                    turn_id=turn_id,
                    reason="executing_tools",
                )

                async def _on_status(update: ToolStatusUpdate) -> None:
                    await self._emit_tool_status(turn_id, update)

                async def _on_confirm(request: ConfirmationRequest) -> None:
                    await self._emit_confirm_request(turn_id, request)

                for call in round_tool_calls:
                    result = await self._tool_registry.execute_call(
                        call,
                        include_dev=self._config.enable_dev_tools,
                        on_status=_on_status,
                        on_confirm_request=_on_confirm,
                        gate=self._confirmation_gate,
                        confirm_timeout_sec=self._config.confirm_timeout_sec,
                    )
                    tool_msg = Message(
                        id=f"msg_{uuid.uuid4().hex[:12]}",
                        session_id=session.id,
                        role=Role.TOOL,
                        content=result.content,
                        tool_result=result,
                        provider=active_provider,
                        model=active_model,
                        created_at_ms=self._now_ms(),
                    )
                    tool_msg = await self._session_store.append_message(session.id, tool_msg)
                    turn_messages.append(tool_msg)
                    full_history.append(tool_msg)

                tool_rounds_executed += 1
                await self._fsm.transition(
                    AssistantState.PROCESSING,
                    turn_id=turn_id,
                    reason="processing_tool_results",
                )

        except asyncio.CancelledError:
            self._confirmation_gate.cancel_all()
            if self._fsm.state is not AssistantState.IDLE:
                await self._fsm.transition(
                    AssistantState.IDLE,
                    turn_id=turn_id,
                    reason="turn_cancelled",
                )
            self._active_turn = None
            await self._emit_turn_done(
                turn_id=turn_id,
                session_id=session.id,
                cancelled=True,
                message=None,
                provider=active_provider,
                model=active_model,
                fallback_used=fallback_used,
                context_isolated=context_isolated,
                usage=Usage(
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                ),
            )
            return

        except ProviderError as err:
            self._confirmation_gate.cancel_all()
            await self._emit_error(
                code=err.code,
                message=err.message,
                recoverable=err.recoverable,
                provider=err.provider,
                turn_id=turn_id,
            )
            await self._transition_error_and_recover(turn_id, reason="provider_error")
            self._active_turn = None
            await self._emit_turn_done(
                turn_id=turn_id,
                session_id=session.id,
                cancelled=False,
                message=None,
                provider=active_provider,
                model=active_model,
                fallback_used=fallback_used,
                context_isolated=context_isolated,
                usage=Usage(
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                ),
            )

        except ChampoError as err:
            self._confirmation_gate.cancel_all()
            await self._emit_error(
                code=err.code,
                message=err.message,
                recoverable=err.recoverable,
                provider=active_provider,
                turn_id=turn_id,
            )
            await self._transition_error_and_recover(turn_id, reason="orchestrator_error")
            self._active_turn = None
            await self._emit_turn_done(
                turn_id=turn_id,
                session_id=session.id,
                cancelled=False,
                message=None,
                provider=active_provider,
                model=active_model,
                fallback_used=fallback_used,
                context_isolated=context_isolated,
                usage=Usage(
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                ),
            )

        except Exception as exc:
            self._confirmation_gate.cancel_all()
            await self._emit_error(
                code=ErrorCode.UNKNOWN,
                message=f"Unexpected turn error: {type(exc).__name__}: {exc}",
                recoverable=True,
                provider=active_provider,
                turn_id=turn_id,
            )
            await self._transition_error_and_recover(turn_id, reason="unexpected_error")
            self._active_turn = None
            await self._emit_turn_done(
                turn_id=turn_id,
                session_id=session.id,
                cancelled=False,
                message=None,
                provider=active_provider,
                model=active_model,
                fallback_used=fallback_used,
                context_isolated=context_isolated,
                usage=Usage(
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                ),
            )

        finally:
            self._active_turn = None
