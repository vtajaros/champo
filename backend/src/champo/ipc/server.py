"""Multi-client asyncio Unix domain socket NDJSON v1 broadcast server."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from champo.core.errors import ChampoError, ErrorCode
from champo.core.models import AssistantState, Message, Usage
from champo.core.orchestrator import Orchestrator, OrchestratorEventSink
from champo.ipc.protocol import (
    MAX_NDJSON_LINE_BYTES,
    PROTOCOL_VERSION,
    ChatCancelRequest,
    ChatResetRequest,
    ChatSendRequest,
    ClientHelloRequest,
    ClientRequest,
    PingRequest,
    ProtocolError,
    ProviderSetRequest,
    SessionDeleteRequest,
    SessionListRequest,
    SessionLoadRequest,
    SessionPinRequest,
    SessionRenameRequest,
    SfxPlayRequest,
    SnapshotGetRequest,
    ToolConfirmRequest,
    TtsStopRequest,
    VoiceEnrollClearRequest,
    VoiceEnrollSampleRequest,
    VoicePttStartRequest,
    VoicePttStopRequest,
    VoiceSetRequest,
    VoiceSpeechEndRequest,
    VoiceSpeechPartialRequest,
    VoiceWakeRequest,
    encode_ndjson,
    make_chat_chunk,
    make_chat_done,
    make_context_transfer_required,
    make_error,
    make_provider_updated,
    make_response,
    make_state_changed,
    make_tool_confirm_request,
    make_tool_status,
    make_tts_level,
    make_tts_speaking,
    make_voice_partial,
    make_voice_transcript,
    make_voice_updated,
    make_voice_wake,
    parse_client_request,
)
from champo.tools.base import ConfirmationRequest, ToolStatusUpdate
from champo.voice.base import TranscriptResult


def _default_now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(eq=False)
class _ClientConnection:
    """State for a single connected Unix socket client."""

    client_id: str
    writer: asyncio.StreamWriter
    queue: asyncio.Queue[bytes | None]
    writer_task: asyncio.Task[None] | None = None
    role: str | None = None
    subscriptions: set[str] | None = None
    closed: bool = False
    _close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def enqueue(self, frame: bytes) -> bool:
        """Non-blocking enqueue; returns False if client is closed or outbound queue is full."""
        if self.closed:
            return False
        try:
            self.queue.put_nowait(frame)
            return True
        except asyncio.QueueFull:
            return False


class ChampoIPCServer(OrchestratorEventSink):
    """Authoritative multi-client Unix socket hub speaking NDJSON v1."""

    def __init__(
        self,
        *,
        orchestrator: Orchestrator,
        socket_path: Path,
        max_queue_size: int = 256,
        line_limit: int = MAX_NDJSON_LINE_BYTES,
        now_ms: Callable[[], int] = _default_now_ms,
    ) -> None:
        self._orchestrator = orchestrator
        self._socket_path = socket_path
        self._max_queue_size = max_queue_size
        self._line_limit = line_limit
        self._now_ms = now_ms

        self._server: asyncio.Server | None = None
        self._socket_activated: bool = False
        self._last_activity: float = time.monotonic()
        self._clients: set[_ClientConnection] = set()
        self._client_tasks: set[asyncio.Task[None]] = set()

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    @property
    def socket_activated(self) -> bool:
        return self._socket_activated

    @property
    def idle_seconds(self) -> float:
        return max(0.0, time.monotonic() - self._last_activity)

    def touch_activity(self) -> None:
        self._last_activity = time.monotonic()

    @staticmethod
    def _adopt_systemd_socket() -> socket.socket | None:
        """Adopt FD 3 if launched via systemd socket activation (LISTEN_PID / LISTEN_FDS)."""
        listen_pid = os.environ.get("LISTEN_PID")
        listen_fds = os.environ.get("LISTEN_FDS")
        if not listen_pid or not listen_fds:
            return None
        try:
            if int(listen_pid) != os.getpid() or int(listen_fds) < 1:
                return None
        except ValueError:
            return None
        # Clear env vars so child processes don't mistake our socket FD for theirs.
        os.environ.pop("LISTEN_PID", None)
        os.environ.pop("LISTEN_FDS", None)
        os.environ.pop("LISTEN_FDNAMES", None)
        sock = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM)
        sock.setblocking(False)
        return sock

    def _cleanup_stale_socket(self) -> None:
        """Probe an existing socket path; unlink if stale, raise RuntimeError if live."""
        if not self._socket_path.exists() and not self._socket_path.is_symlink():
            return

        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.setblocking(False)
        try:
            probe.connect(str(self._socket_path))
        except (ConnectionRefusedError, FileNotFoundError):
            with contextlib.suppress(FileNotFoundError):
                self._socket_path.unlink()
            return
        except BlockingIOError as exc:
            raise RuntimeError(
                f"Another CHAMPO daemon is already listening on {self._socket_path}"
            ) from exc
        except OSError as exc:
            if exc.errno in (errno.ECONNREFUSED, errno.ENOENT):
                with contextlib.suppress(FileNotFoundError):
                    self._socket_path.unlink()
                return
            if exc.errno in (errno.EAGAIN, errno.EINPROGRESS):
                raise RuntimeError(
                    f"Another CHAMPO daemon is already listening on {self._socket_path}"
                ) from exc
            raise
        else:
            raise RuntimeError(
                f"Another CHAMPO daemon is already listening on {self._socket_path}"
            )
        finally:
            probe.close()

    async def start(self) -> None:
        """Bind the Unix domain socket (or adopt systemd FD 3) and start accepting clients."""
        self.touch_activity()
        inherited = self._adopt_systemd_socket()
        if inherited is not None:
            self._socket_activated = True
            self._server = await asyncio.start_unix_server(
                self._handle_client,
                sock=inherited,
                limit=self._line_limit,
            )
            return

        self._socket_activated = False
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._cleanup_stale_socket()

        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self._socket_path),
            limit=self._line_limit,
        )
        os.chmod(self._socket_path, 0o600)

    async def stop(self) -> None:
        """Cancel active turns, close all clients, shut down server, and unlink socket."""
        await self._orchestrator.cancel_turn()

        clients = list(self._clients)
        for conn in clients:
            await self._close_client(conn)

        for task in list(self._client_tasks):
            if not task.done():
                task.cancel()
        if self._client_tasks:
            await asyncio.gather(*list(self._client_tasks), return_exceptions=True)
            self._client_tasks.clear()

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        if not self._socket_activated:
            with contextlib.suppress(FileNotFoundError):
                self._socket_path.unlink()

    def _send_to_client(self, conn: _ClientConnection, payload: dict[str, Any]) -> None:
        """Unicast a single frame to one client; drop it if its bounded queue overflows."""
        frame = encode_ndjson(payload)
        if not conn.enqueue(frame):
            self._schedule_drop(conn)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        """Broadcast a single frame to all subscribed clients without head-of-line blocking."""
        self.touch_activity()
        if not self._clients:
            return
        event_type = payload.get("type")
        frame = encode_ndjson(payload)
        for conn in list(self._clients):
            if conn.subscriptions is not None and event_type not in conn.subscriptions:
                continue
            if not conn.enqueue(frame):
                self._schedule_drop(conn)

    def _schedule_drop(self, conn: _ClientConnection) -> None:
        """Detach and asynchronously close a slow or dead client."""
        if conn.closed:
            return
        conn.closed = True
        self._clients.discard(conn)
        task = asyncio.create_task(self._close_client(conn))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    async def _close_client(self, conn: _ClientConnection) -> None:
        """Close a client's writer task and transport idempotently."""
        async with conn._close_lock:
            conn.closed = True
            self._clients.discard(conn)

            writer_task = conn.writer_task
            if writer_task is not None and writer_task is not asyncio.current_task():
                if not writer_task.done():
                    writer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await writer_task

            if not conn.writer.is_closing():
                conn.writer.close()
            with contextlib.suppress(OSError, ConnectionError):
                await conn.writer.wait_closed()

    async def _writer_loop(self, conn: _ClientConnection) -> None:
        """Dedicated per-client writer draining bounded outbound queue."""
        try:
            while True:
                frame = await conn.queue.get()
                if frame is None:
                    return
                conn.writer.write(frame)
                await conn.writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError):
            pass
        finally:
            conn.closed = True
            self._clients.discard(conn)
            if not conn.writer.is_closing():
                conn.writer.close()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle a single client lifecycle: handshake snapshot + NDJSON request loop."""
        conn = _ClientConnection(
            client_id=f"cli_{uuid.uuid4().hex[:8]}",
            writer=writer,
            queue=asyncio.Queue(maxsize=self._max_queue_size),
        )
        conn.writer_task = asyncio.create_task(
            self._writer_loop(conn),
            name=f"champo-ipc-writer-{conn.client_id}",
        )
        self._clients.add(conn)
        self.touch_activity()

        try:
            # Connection handshake: immediately push authoritative snapshot.
            snapshot = await self._orchestrator.build_snapshot()
            self._send_to_client(conn, snapshot)

            while not conn.closed:
                try:
                    raw_bytes = await reader.readline()
                except ValueError:
                    self._send_to_client(
                        conn,
                        make_response(
                            None,
                            ok=False,
                            error="Request line exceeds maximum length (1 MiB).",
                            error_code=ErrorCode.INVALID_REQUEST,
                        ),
                    )
                    continue
                except (ConnectionResetError, BrokenPipeError, OSError):
                    break

                if not raw_bytes:
                    break
                self.touch_activity()

                try:
                    line = raw_bytes.decode("utf-8").strip()
                except UnicodeDecodeError:
                    self._send_to_client(
                        conn,
                        make_response(
                            None,
                            ok=False,
                            error="Request must be valid UTF-8.",
                            error_code=ErrorCode.INVALID_REQUEST,
                        ),
                    )
                    continue

                if not line:
                    continue

                try:
                    request = parse_client_request(line)
                except ProtocolError as err:
                    self._send_to_client(
                        conn,
                        make_response(
                            err.req_id,
                            ok=False,
                            error=err.message,
                            error_code=err.code,
                        ),
                    )
                    continue

                await self._dispatch_request(conn, request)
        finally:
            await self._close_client(conn)

    async def _dispatch_request(
        self,
        conn: _ClientConnection,
        request: ClientRequest,
    ) -> None:
        """Execute a validated ClientRequest and send response / events."""
        try:
            if isinstance(request, ClientHelloRequest):
                conn.role = request.role
                conn.subscriptions = (
                    set(request.subscribe) if request.subscribe is not None else None
                )
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"protocol_version": PROTOCOL_VERSION, "role": request.role},
                    ),
                )
                return

            if isinstance(request, PingRequest):
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"pong": True, "server_time_ms": self._now_ms()},
                    ),
                )
                return

            if isinstance(request, SnapshotGetRequest):
                snapshot = await self._orchestrator.build_snapshot()
                self._send_to_client(conn, snapshot)
                self._send_to_client(conn, make_response(request.req_id, ok=True))
                return

            if isinstance(request, ChatSendRequest):
                turn_id, session_id = await self._orchestrator.start_turn(
                    request.text,
                    session_id=request.session_id,
                    provider=request.provider,
                    model=request.model,
                    speak_reply=request.speak_reply,
                    attachments=[a.model_dump(mode="json") for a in request.attachments],
                    working_dir=request.working_dir,
                )
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"turn_id": turn_id, "session_id": session_id},
                    ),
                )
                return

            if isinstance(request, ChatCancelRequest):
                cancelled = await self._orchestrator.cancel_turn(request.turn_id)
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"cancelled": cancelled},
                    ),
                )
                return

            if isinstance(request, ChatResetRequest):
                session = await self._orchestrator.reset_session()
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"session_id": session.id},
                    ),
                )
                snapshot = await self._orchestrator.build_snapshot()
                self._broadcast(snapshot)
                return

            if isinstance(request, ProviderSetRequest):
                result = await self._orchestrator.set_provider(
                    provider=request.provider,
                    model=request.model,
                    routing_mode=request.routing_mode,
                    fallback_enabled=request.fallback_enabled,
                    context_transfer_policy=request.context_transfer_policy,
                    thinking_level=request.thinking_level,
                    clear_thinking_level=request.clear_thinking_level,
                    transfer_decision=request.transfer_decision,
                )
                if result.pending_transfer is not None:
                    self._send_to_client(
                        conn,
                        make_context_transfer_required(
                            req_id=request.req_id,
                            session_id=str(result.pending_transfer["session_id"]),
                            from_provider=str(result.pending_transfer["from_provider"]),
                            to_provider=str(result.pending_transfer["to_provider"]),
                            to_model=str(result.pending_transfer["to_model"]),
                            message_count=int(result.pending_transfer["message_count"]),
                        ),
                    )
                    self._send_to_client(
                        conn,
                        make_response(
                            request.req_id,
                            ok=True,
                            data={"pending_transfer": True},
                        ),
                    )
                    return

                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"applied": True, "session_reset": result.session_reset},
                    ),
                )
                if result.session_reset:
                    snapshot = await self._orchestrator.build_snapshot()
                    self._broadcast(snapshot)
                elif result.provider_update_payload is not None:
                    self._broadcast(make_provider_updated(**result.provider_update_payload))
                return

            if isinstance(request, ToolConfirmRequest):
                resolved = self._orchestrator.resolve_confirmation(
                    request.confirm_id,
                    request.approved,
                )
                if not resolved:
                    self._send_to_client(
                        conn,
                        make_response(
                            request.req_id,
                            ok=False,
                            error=(
                                f"Confirmation '{request.confirm_id}' "
                                "not found or already resolved."
                            ),
                            error_code=ErrorCode.NOT_FOUND,
                        ),
                    )
                    return
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"confirm_id": request.confirm_id, "approved": request.approved},
                    ),
                )
                return

            if isinstance(request, VoicePttStartRequest):
                data = await self._orchestrator.start_ptt()
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, VoicePttStopRequest):
                data = await self._orchestrator.stop_ptt()
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, VoiceWakeRequest):
                data = await self._orchestrator.handle_voice_wake(
                    wake_word=request.wake_word,
                    confidence=request.confidence,
                )
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, VoiceSpeechEndRequest):
                data = await self._orchestrator.handle_voice_speech_end(
                    audio_wav_b64=request.audio_wav_b64,
                    duration_ms=request.duration_ms,
                )
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, VoiceSpeechPartialRequest):
                data = await self._orchestrator.handle_voice_speech_partial(
                    audio_wav_b64=request.audio_wav_b64,
                )
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, VoiceSetRequest):
                data = await self._orchestrator.set_voice(
                    tts_enabled=request.tts_enabled,
                    stt_mode=request.stt_mode,
                    ducking_enabled=request.ducking_enabled,
                )
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, TtsStopRequest):
                data = await self._orchestrator.stop_tts()
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, SfxPlayRequest):
                data = self._orchestrator.play_sfx(request.name)
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, VoiceEnrollSampleRequest):
                data = await self._orchestrator.enroll_wake_sample(request.sample_index)
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, VoiceEnrollClearRequest):
                data = await self._orchestrator.clear_wake_enrollment()
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data=data),
                )
                return

            if isinstance(request, SessionListRequest):
                sessions = await self._orchestrator.list_sessions(limit=request.limit)
                self._send_to_client(
                    conn,
                    make_response(request.req_id, ok=True, data={"sessions": sessions}),
                )
                return

            if isinstance(request, SessionLoadRequest):
                session = await self._orchestrator.load_session(request.session_id)
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={"session_id": session.id},
                    ),
                )
                snapshot = await self._orchestrator.build_snapshot()
                self._broadcast(snapshot)
                return

            if isinstance(request, SessionDeleteRequest):
                await self._orchestrator.delete_session(request.session_id)
                active = await self._orchestrator.session_store.get_or_create_active()
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={
                            "deleted": True,
                            "session_id": request.session_id,
                            "active_session_id": active.id,
                        },
                    ),
                )
                snapshot = await self._orchestrator.build_snapshot()
                self._broadcast(snapshot)
                return

            if isinstance(request, SessionRenameRequest):
                await self._orchestrator.rename_session(request.session_id, request.title)
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={
                            "session_id": request.session_id,
                            "title": request.title.strip()[:120],
                        },
                    ),
                )
                return

            if isinstance(request, SessionPinRequest):
                await self._orchestrator.pin_session(request.session_id, request.pinned)
                self._send_to_client(
                    conn,
                    make_response(
                        request.req_id,
                        ok=True,
                        data={
                            "session_id": request.session_id,
                            "pinned": request.pinned,
                        },
                    ),
                )
                return

        except ChampoError as err:
            self._send_to_client(
                conn,
                make_response(
                    request.req_id,
                    ok=False,
                    error=err.message,
                    error_code=err.code,
                ),
            )
        except Exception as exc:
            self._send_to_client(
                conn,
                make_response(
                    request.req_id,
                    ok=False,
                    error=f"Internal server error: {type(exc).__name__}: {exc}",
                    error_code=ErrorCode.UNKNOWN,
                ),
            )

    # --- OrchestratorEventSink implementation ---

    async def on_state_changed(
        self,
        state: AssistantState,
        prev_state: AssistantState,
        turn_id: str | None,
        reason: str,
    ) -> None:
        self._broadcast(
            make_state_changed(
                state=state,
                prev_state=prev_state,
                turn_id=turn_id,
                reason=reason,
            )
        )

    async def on_text_chunk(
        self,
        turn_id: str,
        seq: int,
        delta: str,
        provider: str,
        model: str,
    ) -> None:
        self._broadcast(
            make_chat_chunk(
                turn_id=turn_id,
                seq=seq,
                delta=delta,
                provider=provider,
                model=model,
            )
        )

    async def on_tool_status(
        self,
        turn_id: str,
        update: ToolStatusUpdate,
    ) -> None:
        self._broadcast(make_tool_status(turn_id=turn_id, update=update))

    async def on_confirm_request(
        self,
        turn_id: str,
        request: ConfirmationRequest,
    ) -> None:
        self._broadcast(make_tool_confirm_request(turn_id=turn_id, request=request))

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
    ) -> None:
        self._broadcast(
            make_chat_done(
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
        )

    async def on_error(
        self,
        code: ErrorCode,
        message: str,
        recoverable: bool,
        provider: str | None,
        turn_id: str | None,
    ) -> None:
        self._broadcast(
            make_error(
                code=code,
                message=message,
                recoverable=recoverable,
                provider=provider,
                turn_id=turn_id,
            )
        )

    async def on_voice_transcript(self, result: TranscriptResult) -> None:
        self._broadcast(make_voice_transcript(result))

    async def on_voice_partial(self, text: str, engine: str) -> None:
        self._broadcast(make_voice_partial(text, engine))

    async def on_voice_wake(self, wake_word: str, confidence: float) -> None:
        self._broadcast(make_voice_wake(wake_word, confidence))

    async def on_tts_speaking(
        self,
        turn_id: str | None,
        speaking: bool,
        sentence: str,
    ) -> None:
        self._broadcast(
            make_tts_speaking(
                turn_id=turn_id,
                speaking=speaking,
                sentence=sentence,
            )
        )

    async def on_tts_level(self, level: float) -> None:
        self._broadcast(make_tts_level(level))

    async def on_voice_updated(self, voice_status: dict[str, Any]) -> None:
        self._broadcast(make_voice_updated(voice_status))
