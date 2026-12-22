"""CHAMPO daemon runtime factory and CLI entrypoint (`python -m champo` / `champo-daemon`)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
from pathlib import Path
from typing import Any

from champo.config import ChampoConfig
from champo.core.fsm import AssistantFSM
from champo.core.models import AssistantState
from champo.core.orchestrator import Orchestrator
from champo.ipc.server import ChampoIPCServer
from champo.providers.gemini_provider import GeminiProvider
from champo.providers.groq_provider import GroqProvider
from champo.providers.manager import ProviderManager
from champo.providers.openai_compat_provider import (
    CloudflareProvider,
    NvidiaProvider,
    OpenRouterProvider,
)
from champo.security.secrets import SecretStore
from champo.storage.sqlite_store import SqliteMemoryStore
from champo.tools.builtin import register_builtin_tools
from champo.tools.desktop import register_desktop_tools
from champo.tools.desktop.gmail_tools import GmailInboxNotifier
from champo.tools.mcp_client import MCPManager
from champo.tools.memory_tools import register_memory_tools
from champo.tools.rag_tools import LocalKnowledgeIndex, register_rag_tools
from champo.tools.registry import ConfirmationGate, ToolRegistry
from champo.voice import (
    FallbackTTSEngine,
    GroqWhisperSTTEngine,
    KokoroTTSEngine,
    PiperTTSEngine,
    PipeWireDucker,
    PipeWireRecorder,
    SoundEffectsPlayer,
    STTManager,
    VoiceController,
    WhisperCppSTTEngine,
)

logger = logging.getLogger("champo.daemon")


def _load_dotenv_into_environ(paths: tuple[Path, ...]) -> None:
    """Load simple KEY=VALUE env files into os.environ without overwriting existing vars."""
    for path in paths:
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val and not os.environ.get(key):
                os.environ[key] = val


def _build_runtime_components(
    config: ChampoConfig | None = None,
) -> tuple[
    Orchestrator,
    ChampoIPCServer,
    ProviderManager,
    LocalKnowledgeIndex,
    MCPManager,
]:
    """Assemble the complete CHAMPO backend runtime and lifecycle-managed resources."""
    cfg = config if config is not None else ChampoConfig.load()
    secret_store = SecretStore()
    groq_provider = GroqProvider(secret_store=secret_store)
    gemini_provider = GeminiProvider(secret_store=secret_store)
    openrouter_provider = OpenRouterProvider(
        secret_store=secret_store,
        default_model=cfg.default_openrouter_model,
    )
    nvidia_provider = NvidiaProvider(
        secret_store=secret_store,
        default_model=cfg.default_nvidia_model,
    )
    cloudflare_provider = CloudflareProvider(
        secret_store=secret_store,
        account_id=cfg.cloudflare_account_id,
        default_model=cfg.default_cloudflare_model,
    )

    active_model: str | None = None
    if cfg.default_provider == "groq":
        active_model = cfg.default_groq_model
    elif cfg.default_provider == "gemini":
        active_model = cfg.default_gemini_model
    elif cfg.default_provider == "openrouter":
        active_model = cfg.default_openrouter_model
    elif cfg.default_provider == "nvidia":
        active_model = cfg.default_nvidia_model
    elif cfg.default_provider == "cloudflare":
        active_model = cfg.default_cloudflare_model

    provider_manager = ProviderManager(
        providers={
            "groq": groq_provider,
            "gemini": gemini_provider,
            "openrouter": openrouter_provider,
            "nvidia": nvidia_provider,
            "cloudflare": cloudflare_provider,
        },
        secret_store=secret_store,
        active_provider=cfg.default_provider,
        active_model=active_model,
        routing_mode=cfg.routing_mode,
        fallback_enabled=cfg.fallback_enabled,
        context_transfer_policy=cfg.context_transfer_policy,
        thinking_level=cfg.thinking_level,
    )

    session_store = SqliteMemoryStore(db_path=cfg.db_path)
    knowledge_index = LocalKnowledgeIndex(db_path=cfg.knowledge_db_path)
    mcp_manager = MCPManager(cfg.mcp_servers)
    tool_registry = ToolRegistry()
    register_builtin_tools(tool_registry)
    register_desktop_tools(tool_registry)
    register_memory_tools(tool_registry, session_store)
    register_rag_tools(tool_registry, knowledge_index, cfg.knowledge_dirs)
    confirmation_gate = ConfirmationGate()
    fsm = AssistantFSM()

    voice_controller = VoiceController(
        recorder=PipeWireRecorder(target=cfg.audio_input_target),
        stt_manager=STTManager(
            local=WhisperCppSTTEngine(
                model_path=cfg.whisper_model_path,
                binary=cfg.whisper_binary,
            ),
            groq=GroqWhisperSTTEngine(secret_store=secret_store),
            mode=cfg.stt_mode,
        ),
        tts_engine=FallbackTTSEngine(
            primary=KokoroTTSEngine(
                voice=cfg.kokoro_voice,
                speed=cfg.kokoro_speed,
            ),
            fallback=PiperTTSEngine(model_path=cfg.piper_model_path),
        ),
        ducker=PipeWireDucker(),
        tts_enabled=cfg.tts_enabled,
        ducking_enabled=cfg.ducking_enabled,
        duck_factor=cfg.duck_factor,
        coalesce_max_chars=140,
        coalesce_window_sec=0.05,
    )

    orchestrator = Orchestrator(
        config=cfg,
        fsm=fsm,
        provider_manager=provider_manager,
        tool_registry=tool_registry,
        session_store=session_store,
        confirmation_gate=confirmation_gate,
        voice_controller=voice_controller,
        sfx_player=SoundEffectsPlayer(enabled=cfg.sfx_enabled),
    )
    server = ChampoIPCServer(
        orchestrator=orchestrator,
        socket_path=cfg.socket_path,
    )
    orchestrator.set_event_sink(server)
    return orchestrator, server, provider_manager, knowledge_index, mcp_manager


def build_runtime(
    config: ChampoConfig | None = None,
) -> tuple[Orchestrator, ChampoIPCServer, ProviderManager]:
    """Assemble the complete CHAMPO backend runtime and attach the IPC event sink."""
    orchestrator, server, provider_manager, _, _ = _build_runtime_components(config)
    return orchestrator, server, provider_manager


async def _notify_quickshell_wake() -> None:
    """Best-effort notify Quickshell so ChampoClient attaches when woken by voice."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "quickshell",
            "ipc",
            "call",
            "champo",
            "connect",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except Exception:
        pass


async def run_daemon(
    config: ChampoConfig | None = None,
    idle_timeout_sec: float | None = None,
) -> None:
    """Start the CHAMPO Unix socket daemon and serve until SIGINT/SIGTERM or idle timeout."""
    orchestrator, server, provider_manager, knowledge_index, mcp_manager = (
        _build_runtime_components(config)
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        stop_event.set()

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
            installed_signals.append(sig)
        except NotImplementedError:
            pass

    if isinstance(orchestrator.session_store, SqliteMemoryStore):
        await orchestrator.session_store.initialize()
        # Start on a fresh empty conversation on daemon startup/reboot while keeping
        # all previous conversations accessible in History.
        active = await orchestrator.session_store.get_or_create_active()
        existing_msgs, _ = await orchestrator.session_store.list_messages(active.id, limit=1)
        if existing_msgs:
            await orchestrator.session_store.reset_session()
    if orchestrator.voice_controller is not None:
        await orchestrator.voice_controller.recover_ducking()
    await knowledge_index.initialize()
    await mcp_manager.start(orchestrator.tool_registry)

    await server.start()
    gmail_notifier = GmailInboxNotifier(
        interval_sec=float(os.environ.get("CHAMPO_GMAIL_POLL_INTERVAL_SEC", "300"))
    )
    gmail_notifier.start()
    logger.info(
        "CHAMPO daemon listening on %s (socket_activated=%s)",
        server.socket_path,
        server.socket_activated,
    )

    if idle_timeout_sec is None:
        env_timeout = os.environ.get("CHAMPO_IDLE_TIMEOUT_SEC")
        if env_timeout is not None and env_timeout.strip():
            idle_timeout_sec = max(0.0, float(env_timeout))
        elif server.socket_activated:
            idle_timeout_sec = 900.0
        else:
            idle_timeout_sec = 0.0

    idle_task: asyncio.Task[None] | None = None
    if idle_timeout_sec > 0:
        check_interval = min(30.0, max(1.0, idle_timeout_sec / 4.0))

        async def _idle_watchdog() -> None:
            while not stop_event.is_set():
                await asyncio.sleep(check_interval)
                if server.idle_seconds < idle_timeout_sec:
                    continue
                if orchestrator.fsm.state != AssistantState.IDLE:
                    server.touch_activity()
                    continue
                if orchestrator.confirmation_gate.list_pending():
                    server.touch_activity()
                    continue
                logger.info(
                    "Idle timeout reached (%.0fs); sleeping until next wake",
                    server.idle_seconds,
                )
                stop_event.set()
                return

        idle_task = asyncio.create_task(_idle_watchdog(), name="champo-idle-watchdog")

    wake_notify_task: asyncio.Task[None] | None = None
    if server.socket_activated:
        wake_notify_task = asyncio.create_task(_notify_quickshell_wake())

    # Kokoro TTS loads lazily on first spoken reply and auto-unloads after 5m idle.
    try:
        await stop_event.wait()
    finally:
        if idle_task is not None and not idle_task.done():
            idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await idle_task
        if wake_notify_task is not None and not wake_notify_task.done():
            wake_notify_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await wake_notify_task
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        logger.info("Shutting down CHAMPO daemon...")
        await gmail_notifier.stop()
        await server.stop()
        await mcp_manager.close()
        await knowledge_index.close()
        await provider_manager.close()
        if isinstance(orchestrator.session_store, SqliteMemoryStore):
            await orchestrator.session_store.close()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="champo-daemon",
        description="CHAMPO local AI assistant backend daemon.",
    )
    parser.add_argument(
        "--dev-tools",
        action="store_true",
        help="Enable dev-only tools (including Tier-2 dry_run_admin_action).",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=None,
        help="Override Unix domain socket path (defaults to $XDG_RUNTIME_DIR/champo.sock).",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="Exit cleanly after N idle seconds (0 disables; defaults to 900s when socket-activated).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for `champo-daemon` and `python -m champo`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    args = _parse_args(argv)
    _load_dotenv_into_environ(
        (
            Path.home() / ".config" / "champo" / "secrets.env",
            Path.home() / ".config" / "llama-xd" / "env",
        )
    )
    cfg = ChampoConfig.load()
    updates: dict[str, Any] = {}
    if args.dev_tools:
        updates["enable_dev_tools"] = True
    if args.socket is not None:
        updates["socket_path"] = args.socket
    if updates:
        cfg = cfg.model_copy(update=updates)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_daemon(cfg, idle_timeout_sec=args.idle_timeout))


if __name__ == "__main__":
    main()
