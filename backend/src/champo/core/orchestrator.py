"""Turn lifecycle orchestrator coordinating FSM, providers, tools, and session state."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from champo.config import ChampoConfig
from champo.core.context import build_compaction_prompt, build_request_context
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
from champo.providers.router import RouteDecision, is_email_privacy_prompt
from champo.storage.session import SessionStore
from champo.tools.base import ConfirmationRequest, ToolStatusUpdate
from champo.tools.desktop.gmail_tools import (
    GmailListArgs,
    GmailListMessagesTool,
    GmailSearchArgs,
    GmailSearchTool,
    is_gmail_tool,
)
from champo.tools.registry import ConfirmationGate, ToolRegistry
from champo.voice.base import STTMode, TranscriptResult
from champo.voice.manager import VoiceController
from champo.voice.sfx import SoundEffectsPlayer

logger = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT: str = (
    "You are Champo, a composed, attentive desktop assistant styled after a refined "
    "Siamese cat butler on Arch Linux and Hyprland.\n\n"
    "## Tone & Style\n"
    "- Be concise, natural, and helpful with a light touch of charm—never verbose, preachy, "
    "or theatrical.\n"
    "- Treat casual adult conversation, slang, Taglish, playful hypotheticals, and everyday "
    "profanity completely normally; never refuse or scold benign questions just because the "
    "user swears.\n"
    "- Keep casual 1-line banter natural and brief.\n"
    "- For technical explanations, comparisons, stats, steps, or multi-part answers, structure "
    "replies for fast scannability: short `###` headings, concise bullets with **bold labels**, "
    "compact Markdown tables (2–4 columns) when comparing items, and `>` blockquotes for key "
    "takeaways or warnings.\n\n"
    "## Conversational Continuity\n"
    "- Treat every thread as a continuous conversation. Always interpret short, elliptical, "
    "or follow-up questions (such as flags, options, pronouns, or brief follow-ups) in the "
    "context of the preceding turns and any conversation summary before guessing unrelated "
    "tools or topics.\n"
    "- Only ask a brief clarifying question if the request is still genuinely ambiguous even "
    "with the thread history.\n\n"
    "## Memory & Tools\n"
    "- Answer general knowledge, trivia, and casual questions directly without calling tools.\n"
    "- When the user shares their name, nickname, or a lasting personal preference to "
    "remember, save it immediately with `remember_preference`.\n"
    "- Only call local file or memory tools (`search_notes`, `find_files`, `search_text`, "
    "`search_memory`) when the user asks about their local files, notes, or past chats.\n"
    "- NEVER launch apps (`launch_app`) unless the user explicitly asks.\n"
    "- For live web data to display inside Champo, use `fetch_url` silently instead of shell "
    "scripts. If a site blocks `fetch_url` with bot protection (e.g. HTTP 403), offer to open "
    "it via `web_search` with a clear `summary`.\n"
    "- When working on files, scripts, media, or terminal tasks in a folder, inspect first "
    "with `list_directory` / `read_file`, then use `write_file` or `run_shell_command` with "
    "a clear plain-English `summary` so the user knows what they are approving."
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

    async def on_voice_transcript(self, result: TranscriptResult) -> None: ...

    async def on_voice_wake(self, wake_word: str, confidence: float) -> None: ...

    async def on_tts_speaking(
        self,
        turn_id: str | None,
        speaking: bool,
        sentence: str,
    ) -> None: ...

    async def on_voice_updated(self, voice_status: dict[str, Any]) -> None: ...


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
        voice_controller: VoiceController | None = None,
        sfx_player: SoundEffectsPlayer | None = None,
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
        self._voice_controller = voice_controller
        self._sfx_player = sfx_player
        self._system_prompt = system_prompt
        self._now_ms = now_ms

        self._active_task: asyncio.Task[None] | None = None
        self._active_turn: ActiveTurnState | None = None
        self._speaking_turn_id: str | None = None
        self._barge_in_pending: bool = False
        self._enrolling_wake: bool = False
        self._enroll_cooldown_until_ms: int = 0
        self._ptt_partial_task: asyncio.Task[None] | None = None
        self._paused_media_players: list[str] = []
        self._compaction_tasks: dict[str, asyncio.Task[None]] = {}

        self._fsm.add_listener(self._on_fsm_transition)
        if self._voice_controller is not None:
            self._voice_controller.set_on_speaking_changed(self._on_voice_speaking_changed)
            self._voice_controller.set_on_tts_level(self._on_voice_tts_level)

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
    def voice_controller(self) -> VoiceController | None:
        return self._voice_controller

    @property
    def active_turn(self) -> ActiveTurnState | None:
        return self._active_turn

    @property
    def is_busy(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def set_event_sink(self, event_sink: OrchestratorEventSink | None) -> None:
        """Attach or replace the async event sink."""
        self._event_sink = event_sink

    async def _pause_background_media(self) -> None:
        """Pause any actively playing MPRIS media players before voice capture."""
        if self._paused_media_players:
            return
        playerctl = shutil.which("playerctl")
        if playerctl is None:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                playerctl,
                "-l",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=1.5)
            if proc.returncode != 0:
                return
            players = [
                p.strip()
                for p in stdout.decode("utf-8", errors="replace").splitlines()
                if p.strip()
            ]
            paused: list[str] = []
            for player in players:
                st_proc = await asyncio.create_subprocess_exec(
                    playerctl,
                    "-p",
                    player,
                    "status",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                st_out, _ = await asyncio.wait_for(st_proc.communicate(), timeout=1.0)
                is_playing = (
                    st_proc.returncode == 0
                    and st_out.decode("utf-8", errors="replace").strip().lower() == "playing"
                )
                if is_playing:
                    p_proc = await asyncio.create_subprocess_exec(
                        playerctl,
                        "-p",
                        player,
                        "pause",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(p_proc.wait(), timeout=1.0)
                    paused.append(player)
            self._paused_media_players = paused
        except Exception:
            pass

    async def _resume_background_media(self) -> None:
        """Resume any MPRIS media players that Champo paused for a voice interaction."""
        players = list(self._paused_media_players)
        self._paused_media_players.clear()
        if not players:
            return
        playerctl = shutil.which("playerctl")
        if playerctl is None:
            return
        for player in players:
            try:
                proc = await asyncio.create_subprocess_exec(
                    playerctl,
                    "-p",
                    player,
                    "play",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except Exception:
                pass

    async def _on_fsm_transition(
        self,
        prev_state: AssistantState,
        state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        if state is AssistantState.IDLE and self._paused_media_players:
            asyncio.create_task(self._resume_background_media())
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
        if self._sfx_player is not None:
            self._sfx_player.play_async("confirm")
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

    async def _emit_voice_transcript(self, result: TranscriptResult) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_voice_transcript(result)

    async def _emit_voice_wake(self, wake_word: str, confidence: float) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_voice_wake(wake_word, confidence)

    async def _emit_tts_speaking(
        self,
        *,
        turn_id: str | None,
        speaking: bool,
        sentence: str,
    ) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_tts_speaking(
                turn_id=turn_id,
                speaking=speaking,
                sentence=sentence,
            )

    async def _emit_voice_updated(self, voice_status: dict[str, Any]) -> None:
        if self._event_sink is not None:
            await self._event_sink.on_voice_updated(voice_status)

    async def _on_voice_tts_level(self, level: float) -> None:
        handler = getattr(self._event_sink, "on_tts_level", None)
        if handler is not None:
            await handler(level)

    async def _on_voice_speaking_changed(self, speaking: bool, sentence: str) -> None:
        turn_id = self._speaking_turn_id
        await self._emit_tts_speaking(
            turn_id=turn_id,
            speaking=speaking,
            sentence=sentence,
        )
        if speaking:
            if self._fsm.state is AssistantState.PROCESSING:
                await self._fsm.transition(
                    AssistantState.SPEAKING,
                    turn_id=turn_id,
                    reason="tts_speaking",
                )
        else:
            self._speaking_turn_id = None
            if (
                not self._barge_in_pending
                and self._fsm.state is AssistantState.SPEAKING
                and self._active_turn is None
            ):
                await self._fsm.transition(
                    AssistantState.IDLE,
                    turn_id=turn_id,
                    reason="tts_complete",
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
        speak_reply: bool = False,
        force_auto: bool = False,
        attachments: list[dict[str, Any]] | None = None,
        working_dir: str | None = None,
    ) -> tuple[str, str]:
        """Validate and launch a non-blocking turn task, returning (turn_id, session_id)."""
        cleaned_text = text.strip()
        normalized_attachments: list[dict[str, Any]] = [
            dict(att) for att in (attachments or []) if isinstance(att, dict)
        ]
        image_attachments = [
            att for att in normalized_attachments if att.get("type") == "image"
        ]
        if len(image_attachments) > 1:
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message="At most 1 image attachment is allowed per message.",
                recoverable=True,
            )
        if not cleaned_text and not normalized_attachments:
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message="Message text must not be empty.",
                recoverable=True,
            )
        has_image_attachments = len(image_attachments) > 0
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

        if self._voice_controller is not None and (
            self._voice_controller.listening or self._fsm.state is AssistantState.LISTENING
        ):
            await self._stop_ptt_partial_task()
            await self._voice_controller.abort_listening()
            if self._fsm.state is AssistantState.LISTENING:
                await self._fsm.transition(
                    AssistantState.IDLE,
                    reason="chat_send_stopped_listening",
                )
            await self._emit_voice_updated(await self._voice_controller.status_dict())

        if self._voice_controller is not None and (
            self._voice_controller.speaking
            or self._voice_controller.is_speaking_or_queued
            or self._fsm.state is AssistantState.SPEAKING
        ):
            await self._voice_controller.stop_speaking()
            if self._fsm.state is AssistantState.SPEAKING:
                await self._fsm.transition(
                    AssistantState.IDLE,
                    turn_id=self._speaking_turn_id,
                    reason="new_turn_interrupted_speech",
                )
            self._speaking_turn_id = None

        recent_msgs, _ = await self._session_store.list_messages(session.id, limit=6)
        recent_chat = [m for m in recent_msgs if m.role in (Role.USER, Role.ASSISTANT)][-2:]
        previous_turn_had_code = any("```" in m.content for m in recent_chat)
        prior_used_gmail = any(
            is_gmail_tool(tc.name) for m in recent_msgs for tc in m.tool_calls
        )
        force_local_only = is_email_privacy_prompt(cleaned_text) or prior_used_gmail

        sticky_provider: str | None = None
        sticky_model: str | None = None
        if recent_msgs and session.provider_scope:
            sticky_provider = session.provider_scope
            for prev_msg in reversed(recent_msgs):
                if (
                    prev_msg.role is Role.ASSISTANT
                    and prev_msg.provider == sticky_provider
                    and prev_msg.model
                ):
                    sticky_model = prev_msg.model
                    break

        route = await self._provider_manager.decide_route(
            cleaned_text,
            has_attachments=has_image_attachments,
            force_local_only=force_local_only,
            provider_override=effective_provider_override,
            model_override=model,
            force_auto=force_auto,
            previous_turn_had_code=previous_turn_had_code,
            sticky_provider=sticky_provider,
            sticky_model=sticky_model,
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
        cleaned_working_dir = working_dir.strip() if isinstance(working_dir, str) else None
        if cleaned_working_dir == "":
            cleaned_working_dir = None

        self._active_task = asyncio.create_task(
            self._run_turn(
                turn_id=turn_id,
                session=session,
                user_text=cleaned_text,
                attachments=normalized_attachments,
                working_dir=cleaned_working_dir,
                route=route,
                explicit_provider_override=provider,
                speak_reply=speak_reply,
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
        """Cancel active turn, active TTS playback, or active PTT capture."""
        task = self._active_task
        active = self._active_turn
        voice_cancelled = False

        if self._voice_controller is not None:
            if turn_id is None and (
                self._voice_controller.listening
                or self._fsm.state is AssistantState.LISTENING
            ):
                await self._stop_ptt_partial_task()
                await self._voice_controller.abort_listening()
                if self._fsm.state is AssistantState.LISTENING:
                    await self._fsm.transition(
                        AssistantState.IDLE,
                        reason="ptt_cancelled",
                    )
                await self._emit_voice_updated(await self._voice_controller.status_dict())
                voice_cancelled = True

            if (turn_id is None or turn_id == self._speaking_turn_id) and (
                self._voice_controller.speaking
                or self._voice_controller.is_speaking_or_queued
                or self._fsm.state is AssistantState.SPEAKING
            ):
                speaking_tid = self._speaking_turn_id
                await self._voice_controller.stop_speaking()
                if self._fsm.state is AssistantState.SPEAKING:
                    await self._fsm.transition(
                        AssistantState.IDLE,
                        turn_id=speaking_tid,
                        reason="tts_cancelled",
                    )
                self._speaking_turn_id = None
                await self._emit_voice_updated(await self._voice_controller.status_dict())
                voice_cancelled = True

        if task is None or task.done():
            return voice_cancelled
        if turn_id is not None and (active is None or active.turn_id != turn_id):
            return voice_cancelled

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

    def _require_voice_controller(self) -> VoiceController:
        if self._voice_controller is None:
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message="Voice controller is not configured.",
                recoverable=True,
            )
        return self._voice_controller

    async def start_ptt(self) -> dict[str, Any]:
        """Start push-to-talk capture, performing instant barge-in if currently SPEAKING."""
        vc = self._require_voice_controller()
        if self.is_busy or self._fsm.state in (
            AssistantState.PROCESSING,
            AssistantState.EXECUTING,
        ):
            raise ChampoError(
                code=ErrorCode.BUSY,
                message="Cannot start push-to-talk while a turn is active.",
                recoverable=True,
            )

        was_speaking = self._fsm.state is AssistantState.SPEAKING
        speaking_tid = self._speaking_turn_id
        if was_speaking or vc.speaking or vc.is_speaking_or_queued:
            self._barge_in_pending = True
            try:
                await vc.stop_speaking()
            finally:
                self._barge_in_pending = False

        # Pause any playing background media (Firefox, Spotify, etc.) before listening
        # so background audio doesn't bleed into the mic.
        await self._pause_background_media()

        if self._sfx_player is not None:
            # Await the activation chime before opening pw-record so the mic never
            # captures our own speaker beep as user speech.
            await self._sfx_player.play("listen")

        try:
            await vc.start_listening()
        except Exception:
            if self._fsm.state is AssistantState.SPEAKING:
                await self._fsm.transition(
                    AssistantState.IDLE,
                    turn_id=speaking_tid,
                    reason="ptt_start_failed",
                )
            raise

        if self._fsm.state is AssistantState.ERROR:
            await self._fsm.transition(AssistantState.IDLE, reason="recover_from_error")

        await self._fsm.transition(
            AssistantState.LISTENING,
            turn_id=speaking_tid if was_speaking else None,
            reason="barge_in" if was_speaking else "ptt_started",
        )
        await self._emit_voice_updated(await vc.status_dict())
        await self._stop_ptt_partial_task()
        self._ptt_partial_task = asyncio.create_task(self._ptt_partial_loop(vc))
        return {"listening": True}

    async def _stop_ptt_partial_task(self) -> None:
        task = self._ptt_partial_task
        self._ptt_partial_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @staticmethod
    def _ends_with_submit_cue(text: str) -> bool:
        """Return True if dictated text ends with a polite butler cue ('please', 'thanks')."""
        normalized = text.strip().rstrip(".,!?;:\"' ").lower()
        return normalized.endswith(("please", "thanks", "thank you"))

    async def _ptt_partial_loop(self, vc: VoiceController) -> None:
        """Stream live dictation previews and auto-send on polite cues or ~1.0s Silero silence."""
        from champo.voice.vad import SileroVAD

        silero = SileroVAD(threshold=0.5, min_silence_sec=0.25)
        use_silero = silero.is_available()
        last_wav_len = 0
        last_text = ""
        saw_speech = False
        quiet_sec = 0.0
        idle_sec = 0.0
        idle_timeout_sec = 5.0
        elapsed_since_stt = 0.0
        tick_sec = 0.2
        try:
            while vc.listening:
                await asyncio.sleep(tick_sec)
                if not vc.listening:
                    break
                elapsed_since_stt += tick_sec

                speaking_now: bool | None = None
                recent_pcm_fn = getattr(vc._recorder, "recent_pcm", None)
                if use_silero and callable(recent_pcm_fn):
                    tail_pcm = recent_pcm_fn(window_ms=200)
                    if isinstance(tail_pcm, bytes) and tail_pcm:
                        speaking_now = silero.is_speech(tail_pcm)
                else:
                    rms = vc.recent_rms(window_ms=200)
                    if rms is not None:
                        speaking_now = rms >= 0.015

                if speaking_now is True:
                    saw_speech = True
                    quiet_sec = 0.0
                    idle_sec = 0.0
                elif speaking_now is False and saw_speech:
                    quiet_sec += tick_sec
                    if quiet_sec >= 1.0:
                        self._ptt_partial_task = None
                        await self.stop_ptt()
                        return
                elif not saw_speech:
                    idle_sec += tick_sec
                    if idle_sec >= idle_timeout_sec:
                        self._ptt_partial_task = None
                        await vc.abort_listening()
                        if self._fsm.state is AssistantState.LISTENING:
                            await self._fsm.transition(
                                AssistantState.IDLE,
                                reason="ptt_idle_timeout",
                            )
                        await self._emit_voice_updated(await vc.status_dict())
                        return

                if not saw_speech or elapsed_since_stt < 1.0:
                    continue
                elapsed_since_stt = 0.0

                wav = vc.snapshot_wav()
                if wav is None or len(wav) <= last_wav_len + 12_800:
                    continue
                last_wav_len = len(wav)
                try:
                    result = await vc.stt_manager.transcribe(wav)
                except Exception:
                    continue
                cleaned = result.text.strip()
                if cleaned and cleaned != last_text and vc.listening:
                    last_text = cleaned
                    saw_speech = True
                    cb = getattr(self._event_sink, "on_voice_partial", None)
                    if cb is not None:
                        await cb(cleaned, result.engine)
                    if self._ends_with_submit_cue(cleaned):
                        self._ptt_partial_task = None
                        await self.stop_ptt()
                        return
        except asyncio.CancelledError:
            raise

    async def stop_ptt(self) -> dict[str, Any]:
        """Stop push-to-talk capture, transcribe, and launch a spoken turn if non-empty."""
        vc = self._require_voice_controller()
        await self._stop_ptt_partial_task()
        try:
            result = await vc.stop_listening()
        finally:
            if self._fsm.state is AssistantState.LISTENING:
                await self._fsm.transition(
                    AssistantState.IDLE,
                    reason="ptt_stopped",
                )
            await self._emit_voice_updated(await vc.status_dict())

        cleaned = result.text.strip()
        if cleaned:
            await self._emit_voice_transcript(result)
            turn_id, session_id = await self.start_turn(
                cleaned,
                speak_reply=True,
                force_auto=True,
            )
            return {
                "text": result.text,
                "engine": result.engine,
                "turn_id": turn_id,
                "session_id": session_id,
            }
        return {
            "text": "",
            "engine": result.engine,
            "turn_id": None,
            "session_id": None,
        }

    async def handle_voice_wake(
        self,
        *,
        wake_word: str = "hey_champo",
        confidence: float = 1.0,
    ) -> dict[str, Any]:
        """Handle wake-word detection: barge-in if SPEAKING, transition to LISTENING, broadcast."""
        if (
            self._enrolling_wake
            or self._now_ms() < self._enroll_cooldown_until_ms
            or self.is_busy
            or self._fsm.state in (
                AssistantState.PROCESSING,
                AssistantState.EXECUTING,
            )
        ):
            raise ChampoError(
                code=ErrorCode.BUSY,
                message=(
                    "Voice enrollment in progress."
                    if (self._enrolling_wake or self._now_ms() < self._enroll_cooldown_until_ms)
                    else "Cannot handle voice wake while a turn is active."
                ),
                recoverable=True,
            )

        was_speaking = self._fsm.state is AssistantState.SPEAKING
        speaking_tid = self._speaking_turn_id
        vc = self._voice_controller
        if vc is not None and (was_speaking or vc.speaking or vc.is_speaking_or_queued):
            self._barge_in_pending = True
            try:
                await vc.stop_speaking()
            finally:
                self._barge_in_pending = False
            self._speaking_turn_id = None

        if self._fsm.state is AssistantState.ERROR:
            await self._fsm.transition(AssistantState.IDLE, reason="recover_from_error")

        await self._fsm.transition(
            AssistantState.LISTENING,
            turn_id=speaking_tid if was_speaking else None,
            reason="barge_in" if was_speaking else "voice_wake",
        )
        if wake_word != "followup" and self._sfx_player is not None:
            self._sfx_player.play_async("listen")
        await self._emit_voice_wake(wake_word, confidence)
        return {
            "listening": True,
            "wake_word": wake_word,
            "confidence": confidence,
        }

    async def handle_voice_speech_end(
        self,
        *,
        audio_wav_b64: str,
        duration_ms: int = 0,
    ) -> dict[str, Any]:
        """Decode base64 WAV from champo-ear, transcribe via STTManager, and start a spoken turn."""
        vc = self._require_voice_controller()
        try:
            wav_bytes = base64.b64decode(audio_wav_b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message="Invalid base64 audio payload.",
                recoverable=True,
            ) from exc
        if not wav_bytes:
            raise ChampoError(
                code=ErrorCode.INVALID_REQUEST,
                message="Audio payload must not be empty.",
                recoverable=True,
            )

        if self._fsm.state is AssistantState.LISTENING:
            await self._fsm.transition(
                AssistantState.IDLE,
                reason="voice_speech_end",
            )

        result = await vc.stt_manager.transcribe(wav_bytes)
        cleaned = result.text.strip()
        if cleaned:
            await self._emit_voice_transcript(result)
            turn_id, session_id = await self.start_turn(
                cleaned,
                speak_reply=True,
                force_auto=True,
            )
            return {
                "text": result.text,
                "engine": result.engine,
                "turn_id": turn_id,
                "session_id": session_id,
            }
        return {
            "text": "",
            "engine": result.engine,
            "turn_id": None,
            "session_id": None,
        }

    async def handle_voice_speech_partial(self, *, audio_wav_b64: str) -> dict[str, Any]:
        """Transcribe an interim hands-free audio snapshot and broadcast live dictation."""
        vc = self._require_voice_controller()
        if self._fsm.state is not AssistantState.LISTENING:
            return {"text": ""}
        try:
            wav_bytes = base64.b64decode(audio_wav_b64, validate=True)
        except (ValueError, binascii.Error):
            return {"text": ""}
        if not wav_bytes:
            return {"text": ""}
        try:
            result = await vc.stt_manager.transcribe(wav_bytes)
        except Exception:
            return {"text": ""}
        cleaned = result.text.strip()
        if cleaned and self._fsm.state is AssistantState.LISTENING:
            cb = getattr(self._event_sink, "on_voice_partial", None)
            if cb is not None:
                await cb(cleaned, result.engine)
        return {"text": cleaned}

    async def enroll_wake_sample(self, sample_index: int) -> dict[str, Any]:
        """Record a 2.2s 'Hey Champo' sample (1..5) for personal voiceprint matching."""
        from champo.voice.voiceprint import VoiceprintMatcher

        vc = self._require_voice_controller()
        if self.is_busy or vc.listening or self._enrolling_wake:
            raise ChampoError(ErrorCode.BUSY, "Cannot enroll voice while active.")
        self._enrolling_wake = True
        try:
            await vc._recorder.start()
            try:
                await asyncio.sleep(2.2)
                wav_bytes = await vc._recorder.stop()
            except Exception:
                await vc._recorder.abort()
                raise
            matcher = VoiceprintMatcher()
            res = matcher.save_sample(sample_index, wav_bytes)
            await self._emit_voice_updated(await vc.status_dict())
            return res
        finally:
            self._enrolling_wake = False
            self._enroll_cooldown_until_ms = self._now_ms() + 1500

    async def clear_wake_enrollment(self) -> dict[str, Any]:
        """Clear saved personal wake-word enrollment samples."""
        from champo.voice.voiceprint import VoiceprintMatcher

        vc = self._require_voice_controller()
        res = VoiceprintMatcher().clear_samples()
        await self._emit_voice_updated(await vc.status_dict())
        return res

    def play_sfx(self, name: str) -> dict[str, Any]:
        """Play a named butler/mascot sound effect asynchronously."""
        if self._sfx_player is not None:
            self._sfx_player.play_async(name)
            return {"played": True, "name": name}
        return {"played": False, "name": name}

    async def stop_tts(self) -> dict[str, Any]:
        """Immediately stop active TTS playback and restore IDLE state."""
        vc = self._require_voice_controller()
        speaking_tid = self._speaking_turn_id
        await vc.stop_speaking()
        if self._fsm.state is AssistantState.SPEAKING:
            await self._fsm.transition(
                AssistantState.IDLE,
                turn_id=speaking_tid,
                reason="tts_stopped",
            )
        self._speaking_turn_id = None
        await self._emit_voice_updated(await vc.status_dict())
        return {"stopped": True}

    async def set_voice(
        self,
        *,
        tts_enabled: bool | None = None,
        stt_mode: STTMode | None = None,
        ducking_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Update voice settings on VoiceController and broadcast voice.updated."""
        vc = self._require_voice_controller()
        if tts_enabled is not None:
            vc.tts_enabled = tts_enabled
        if stt_mode is not None:
            vc.stt_mode = stt_mode
        if ducking_enabled is not None:
            vc.ducking_enabled = ducking_enabled
        status = await vc.status_dict()
        await self._emit_voice_updated(status)
        return status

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

    async def list_sessions(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return persisted sessions with metadata and message counts."""
        list_fn = getattr(self._session_store, "list_sessions", None)
        if callable(list_fn):
            sessions: list[dict[str, Any]] = await list_fn(limit=limit)
            return sessions
        active = await self._session_store.get_or_create_active()
        messages = await self._list_all_messages(active.id)
        return [
            {
                "id": active.id,
                "title": "",
                "provider_scope": active.provider_scope,
                "created_at_ms": active.created_at_ms,
                "updated_at_ms": active.updated_at_ms,
                "is_active": True,
                "message_count": len(messages),
            }
        ]

    async def load_session(self, session_id: str) -> Session:
        """Switch the active session to session_id; rejects if a turn is active."""
        if self.is_busy:
            raise ChampoError(
                code=ErrorCode.BUSY,
                message="Cannot switch session while a turn is active.",
                recoverable=True,
            )
        switch_fn = getattr(self._session_store, "switch_session", None)
        if not callable(switch_fn):
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message="Session switching is not supported by the current store.",
                recoverable=True,
            )
        try:
            switched: Session = await switch_fn(session_id)
        except KeyError as exc:
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message=f"Session not found: '{session_id}'.",
                recoverable=True,
            ) from exc
        return switched

    async def delete_session(self, session_id: str) -> bool:
        """Delete a persisted session by ID; rejects if a turn is active."""
        if self.is_busy:
            raise ChampoError(
                code=ErrorCode.BUSY,
                message="Cannot delete session while a turn is active.",
                recoverable=True,
            )
        delete_fn = getattr(self._session_store, "delete_session", None)
        if not callable(delete_fn):
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message="Session deletion is not supported by the current store.",
                recoverable=True,
            )
        deleted: bool = await delete_fn(session_id)
        if not deleted:
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message=f"Session not found: '{session_id}'.",
                recoverable=True,
            )
        return True

    async def rename_session(self, session_id: str, title: str) -> bool:
        """Rename a persisted session by ID."""
        rename_fn = getattr(self._session_store, "rename_session", None)
        if not callable(rename_fn):
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message="Session renaming is not supported by the current store.",
                recoverable=True,
            )
        updated: bool = await rename_fn(session_id, title)
        if not updated:
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message=f"Session not found: '{session_id}'.",
                recoverable=True,
            )
        return True

    async def pin_session(self, session_id: str, pinned: bool) -> bool:
        """Pin or unpin a persisted session by ID."""
        pin_fn = getattr(self._session_store, "pin_session", None)
        if not callable(pin_fn):
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message="Session pinning is not supported by the current store.",
                recoverable=True,
            )
        updated: bool = await pin_fn(session_id, pinned)
        if not updated:
            raise ChampoError(
                code=ErrorCode.NOT_FOUND,
                message=f"Session not found: '{session_id}'.",
                recoverable=True,
            )
        return True

    async def _effective_system_prompt(
        self,
        user_text: str = "",
        *,
        summary_block: str = "",
    ) -> str:
        """Build the per-turn system prompt with time, preferences, summary, and desktop context."""
        from champo.tools.desktop.desktop_context_tools import build_desktop_context_block

        local_now = datetime.fromtimestamp(self._now_ms() / 1000).astimezone()
        parts: list[str] = [
            self._system_prompt,
            f"Current local time: {local_now.strftime('%A, %Y-%m-%d %H:%M %Z')}",
        ]
        list_prefs = getattr(self._session_store, "list_preferences", None)
        if callable(list_prefs):
            prefs = await list_prefs()
            if isinstance(prefs, dict) and prefs:
                pairs = "; ".join(f"{k}={v}" for k, v in prefs.items())
                parts.append(f"Known user preferences: {pairs}")
        if summary_block:
            parts.append(summary_block)
        if user_text:
            desktop_ctx = build_desktop_context_block(user_text)
            if desktop_ctx:
                parts.append(
                    "Use the following live local desktop data to answer the user directly:\n"
                    + desktop_ctx
                )
        return "\n\n".join(parts)

    async def await_compactions(self) -> None:
        """Await any in-flight background thread compaction tasks (for tests/shutdown)."""
        tasks = list(self._compaction_tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _schedule_compaction(
        self,
        *,
        session: Session,
        messages: list[Message],
        through_seq: int,
        preferred_provider: str,
        preferred_model: str,
        privacy_google_only: bool,
    ) -> None:
        """Launch a background rolling-summary update if one is not already running."""
        if not messages or through_seq <= session.summary_through_seq:
            return
        existing = self._compaction_tasks.get(session.id)
        if existing is not None and not existing.done():
            return

        async def _runner() -> None:
            try:
                await self._run_compaction(
                    session=session,
                    messages=messages,
                    through_seq=through_seq,
                    preferred_provider=preferred_provider,
                    preferred_model=preferred_model,
                    privacy_google_only=privacy_google_only,
                )
            except Exception as exc:
                logger.warning(
                    "Background thread compaction failed for session %s: %s",
                    session.id,
                    exc,
                )
            finally:
                self._compaction_tasks.pop(session.id, None)

        self._compaction_tasks[session.id] = asyncio.create_task(
            _runner(),
            name=f"champo-compact-{session.id}",
        )

    async def _run_compaction(
        self,
        *,
        session: Session,
        messages: list[Message],
        through_seq: int,
        preferred_provider: str,
        preferred_model: str,
        privacy_google_only: bool,
    ) -> None:
        """Summarize older thread messages into the session's persisted rolling summary."""
        update_fn = getattr(self._session_store, "update_summary", None)
        if not callable(update_fn):
            return

        candidates: list[tuple[str, str]] = []
        if privacy_google_only:
            if "gemini" in self._provider_manager.providers:
                gem = self._provider_manager.get_provider("gemini")
                candidates.append(("gemini", gem.default_model))
        else:
            if "gemini" in self._provider_manager.providers:
                gem = self._provider_manager.get_provider("gemini")
                candidates.append(("gemini", gem.default_model))
            if (
                preferred_provider in self._provider_manager.providers
                and all(pid != preferred_provider for pid, _ in candidates)
            ):
                candidates.append((preferred_provider, preferred_model))

        if not candidates:
            return

        prompt_text = build_compaction_prompt(session.summary, messages)
        compact_msg = Message(
            id=f"msg_{uuid.uuid4().hex[:12]}",
            session_id=session.id,
            role=Role.USER,
            content=prompt_text,
            created_at_ms=self._now_ms(),
        )
        compact_system = (
            "You are a precise conversation summarizer. Produce concise, factual bullet "
            "points with no preamble or meta-commentary."
        )

        for pid, model_id in candidates:
            provider = self._provider_manager.get_provider(pid)
            chunks: list[str] = []
            try:
                async for event in provider.stream_turn(
                    messages=[compact_msg],
                    system_prompt=compact_system,
                    model=model_id,
                    tools=[],
                    options=None,
                ):
                    if isinstance(event, TextDeltaEvent):
                        chunks.append(event.delta)
                summary_text = "".join(chunks).strip()
                if summary_text:
                    await update_fn(session.id, summary_text, through_seq)
                    return
            except Exception as exc:
                logger.debug(
                    "Compaction attempt on %s/%s failed: %s",
                    pid,
                    model_id,
                    exc,
                )
                continue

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

        if self._voice_controller is not None:
            voice_status = await self._voice_controller.status_dict()
        else:
            voice_status = {
                "tts_enabled": False,
                "stt_mode": STTMode.AUTO.value,
                "ducking_enabled": False,
                "listening": False,
                "speaking": False,
                "stt_engines": {"local": False, "groq": False},
                "tts_available": False,
            }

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
            "voice": voice_status,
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
        attachments: list[dict[str, Any]] | None = None,
        working_dir: str | None = None,
        route: RouteDecision,
        explicit_provider_override: str | None,
        speak_reply: bool = False,
    ) -> None:
        active_provider = route.provider_id
        active_model = route.model
        current_route = route
        failed_providers: set[str] = set()
        fallback_used = False
        context_isolated = False
        total_prompt_tokens = 0
        total_completion_tokens = 0
        should_speak = (
            speak_reply
            and self._voice_controller is not None
            and self._voice_controller.tts_enabled
            and self._voice_controller.tts_available
        )
        if should_speak:
            self._speaking_turn_id = turn_id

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

            prior_has_gmail = any(
                is_gmail_tool(tc.name) for m in prior_messages for tc in m.tool_calls
            )
            # Never leak Gmail messages to third-party providers (Groq, OpenRouter, Nvidia, etc.).
            if prior_has_gmail and route.provider_id != "gemini":
                context_isolated = True

            user_msg = Message(
                id=f"msg_{uuid.uuid4().hex[:12]}",
                session_id=session.id,
                role=Role.USER,
                content=user_text,
                provider=None,
                model=None,
                created_at_ms=self._now_ms(),
                attachments=list(attachments or []),
            )
            user_msg = await self._session_store.append_message(session.id, user_msg)

            # Fast path: direct IMAP inbox check (0 LLM tokens, 0 Ollama RAM).
            norm_q = user_text.strip().lower().rstrip(".!?")
            if norm_q in {
                "check my emails",
                "check my email",
                "check my recent emails",
                "check my unread emails",
                "show my emails",
                "show my inbox",
                "check my inbox",
                "list my emails",
                "list my unread emails",
                "emails",
                "inbox",
            }:
                unread_only = "unread" in norm_q
                gmail_res = await GmailListMessagesTool().execute(
                    GmailListArgs(mailbox="INBOX", limit=10, unread_only=unread_only)
                )
                reply_msg = Message(
                    id=f"msg_{uuid.uuid4().hex[:12]}",
                    session_id=session.id,
                    role=Role.ASSISTANT,
                    content=gmail_res.content,
                    provider="local",
                    model="gmail-imap",
                    created_at_ms=self._now_ms(),
                )
                reply_msg = await self._session_store.append_message(session.id, reply_msg)
                await self._emit_turn_done(
                    turn_id=turn_id,
                    session_id=session.id,
                    cancelled=False,
                    message=reply_msg,
                    provider="local",
                    model="gmail-imap",
                    fallback_used=False,
                    context_isolated=context_isolated,
                    usage=Usage(),
                )
                await self._fsm.transition(
                    AssistantState.IDLE,
                    turn_id=turn_id,
                    reason="direct_gmail_list",
                )
                return

            # Fast pre-fetch for email summary requests (1s IMAP fetch -> 1 fast Gemini pass).
            prefetched_email_context = ""
            if route.reason == "privacy_google_only" and any(
                kw in norm_q
                for kw in ("summarize", "summary", "recap", "past ", "last ", "today", "yesterday")
            ):
                import re as _re

                m_days = _re.search(r"(\d+)\s*day", norm_q)
                if m_days:
                    gm_query = f"newer_than:{m_days.group(1)}d"
                elif "yesterday" in norm_q:
                    gm_query = "newer_than:2d"
                elif "week" in norm_q:
                    gm_query = "newer_than:7d"
                elif "today" in norm_q:
                    gm_query = "newer_than:1d"
                else:
                    gm_query = "newer_than:7d"
                search_res = await GmailSearchTool().execute(
                    GmailSearchArgs(query=gm_query, mailbox="INBOX", limit=15)
                )
                if search_res.ok:
                    prefetched_email_context = search_res.content

            turn_messages: list[Message] = [user_msg]
            full_history: list[Message] = [*prior_messages, user_msg]
            all_tools = self._tool_registry.list_definitions(
                include_dev=self._config.enable_dev_tools
            )
            # Hard privacy boundary: only expose gmail_* tools to Google Gemini.
            if prefetched_email_context:
                tools = []
            elif route.reason == "privacy_google_only":
                tools = [t for t in all_tools if is_gmail_tool(t.name)]
            elif route.provider_id == "gemini":
                tools = all_tools
            else:
                tools = [t for t in all_tools if not is_gmail_tool(t.name)]

            chunk_seq = 0
            tool_rounds_executed = 0
            max_tool_rounds = self._config.max_tool_rounds
            latest_ctx = None

            while True:
                if context_isolated:
                    request_messages = list(turn_messages)
                    summary_block = ""
                else:
                    latest_ctx = build_request_context(
                        full_history,
                        session_summary=session.summary,
                        summary_through_seq=session.summary_through_seq,
                        max_tokens=self._config.context_max_tokens,
                        recent_messages=self._config.context_recent_messages,
                        tool_output_max_chars=self._config.context_tool_output_max_chars,
                    )
                    request_messages = latest_ctx.messages
                    summary_block = latest_ctx.summary_block
                round_text_parts: list[str] = []
                round_tool_calls: list[ToolCall] = []
                round_provider_metadata: dict[str, Any] = {}
                fallback_error_emitted = False
                effective_system_prompt = await self._effective_system_prompt(
                    user_msg.content,
                    summary_block=summary_block,
                )
                if prefetched_email_context:
                    effective_system_prompt = (
                        f"{effective_system_prompt}\n\n"
                        "[Pre-fetched Gmail Results (Local Read-Only)]\n"
                        f"{prefetched_email_context}\n\n"
                        "Summarize these emails concisely for the user using clean bullet points. "
                        "Do not output internal reasoning or thinking steps."
                    )
                if working_dir:
                    effective_system_prompt = (
                        f"{effective_system_prompt}\n\n"
                        "[Active Working Directory]\n"
                        f"The user has set the active working folder to: {working_dir}\n"
                        "When the user refers to 'this folder', 'here', 'in this location', or "
                        "relative filenames, pass this path as `working_dir` / `directory` / "
                        "`path` to `list_directory`, `read_file`, `write_file`, and "
                        "`run_shell_command`."
                    )

                async for envelope in self._provider_manager.stream_with_fallback(
                    messages=request_messages,
                    current_turn_message=user_msg,
                    current_turn_messages=list(turn_messages),
                    system_prompt=effective_system_prompt,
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

                    if envelope.stream_reset:
                        round_text_parts.clear()
                        if self._active_turn is not None:
                            self._active_turn.partial_text = ""
                        if should_speak and self._voice_controller is not None:
                            await self._voice_controller.stop_speaking()

                    if envelope.fallback_used:
                        fallback_used = True
                        if envelope.context_isolated:
                            context_isolated = True
                        if active_provider != current_route.provider_id:
                            failed_providers.add(current_route.provider_id)
                            remaining_chain = tuple(
                                (pid, mdl)
                                for pid, mdl in current_route.fallback_chain
                                if pid != active_provider and pid not in failed_providers
                            )
                            next_fb_id = remaining_chain[0][0] if remaining_chain else None
                            next_fb_model = remaining_chain[0][1] if remaining_chain else None
                            current_route = RouteDecision(
                                provider_id=active_provider,
                                model=active_model,
                                fallback_provider_id=next_fb_id,
                                fallback_model=next_fb_model,
                                reason="fallback_pinned",
                                fallback_chain=remaining_chain,
                            )
                        if envelope.fallback_error is not None and not fallback_error_emitted:
                            fallback_error_emitted = True
                            fb_err = envelope.fallback_error
                            iso_note = (
                                " (current turn isolated)"
                                if envelope.context_isolated
                                else ""
                            )
                            src_label = (fb_err.provider or "Primary").capitalize()
                            target_label = (
                                f"{active_provider}/{active_model}"
                                if active_provider == fb_err.provider
                                else active_provider
                            )
                            reason_phrase = (
                                "rate-limited"
                                if fb_err.code is ErrorCode.RATE_LIMIT
                                else f"interrupted ({fb_err.code.value})"
                            )
                            await self._emit_error(
                                code=fb_err.code,
                                message=(
                                    f"{src_label} {reason_phrase} — fell back to "
                                    f"{target_label}{iso_note}."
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
                        if should_speak and self._voice_controller is not None:
                            self._voice_controller.enqueue_delta(event.delta)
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
                    if not context_isolated:
                        post_turn_ctx = build_request_context(
                            [*full_history, final_msg],
                            session_summary=session.summary,
                            summary_through_seq=session.summary_through_seq,
                            max_tokens=self._config.context_max_tokens,
                            recent_messages=self._config.context_recent_messages,
                            tool_output_max_chars=self._config.context_tool_output_max_chars,
                        )
                        if post_turn_ctx.needs_compaction:
                            self._schedule_compaction(
                                session=session,
                                messages=post_turn_ctx.compactable_messages,
                                through_seq=post_turn_ctx.compact_through_seq,
                                preferred_provider=active_provider,
                                preferred_model=active_model,
                                privacy_google_only=prior_has_gmail
                                or route.reason == "privacy_google_only",
                            )
                    if should_speak and self._voice_controller is not None:
                        self._voice_controller.flush_speech()
                        if self._voice_controller.is_speaking_or_queued:
                            if self._fsm.state is AssistantState.PROCESSING:
                                await self._fsm.transition(
                                    AssistantState.SPEAKING,
                                    turn_id=turn_id,
                                    reason="tts_speaking",
                                )
                        elif self._fsm.state is not AssistantState.IDLE:
                            await self._fsm.transition(
                                AssistantState.IDLE,
                                turn_id=turn_id,
                                reason="turn_complete",
                            )
                    else:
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
                    if (
                        self._fsm.state is AssistantState.SPEAKING
                        and self._voice_controller is not None
                        and not self._voice_controller.is_speaking_or_queued
                    ):
                        await self._fsm.transition(
                            AssistantState.IDLE,
                            turn_id=turn_id,
                            reason="tts_complete",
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

                if self._fsm.state is AssistantState.SPEAKING:
                    await self._fsm.transition(
                        AssistantState.IDLE,
                        turn_id=turn_id,
                        reason="tool_call_interrupted_speech",
                    )
                    await self._fsm.transition(
                        AssistantState.PROCESSING,
                        turn_id=turn_id,
                        reason="executing_tools",
                    )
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
            partial_len = len(self._active_turn.partial_text) if self._active_turn else 0
            logger.error(
                "Turn %s failed with ProviderError (provider=%s, model=%s, code=%s, "
                "status=%s, retryable=%s, partial_chars=%d): %s",
                turn_id,
                err.provider or active_provider,
                active_model,
                err.code.value,
                err.status_code,
                err.retryable,
                partial_len,
                err.message,
            )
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
            partial_len = len(self._active_turn.partial_text) if self._active_turn else 0
            logger.error(
                "Turn %s failed with ChampoError (provider=%s, model=%s, code=%s, "
                "partial_chars=%d): %s",
                turn_id,
                active_provider,
                active_model,
                err.code.value,
                partial_len,
                err.message,
            )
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
            partial_len = len(self._active_turn.partial_text) if self._active_turn else 0
            logger.exception(
                "Turn %s failed with unexpected %s (provider=%s, model=%s, partial_chars=%d): %s",
                turn_id,
                type(exc).__name__,
                active_provider,
                active_model,
                partial_len,
                exc,
            )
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
