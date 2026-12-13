"""CHAMPO daemon runtime factory and CLI entrypoint (`python -m champo` / `champo-daemon`)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
from pathlib import Path
from typing import Any

from champo.config import ChampoConfig
from champo.core.fsm import AssistantFSM
from champo.core.orchestrator import Orchestrator
from champo.ipc.server import ChampoIPCServer
from champo.providers.gemini_provider import GeminiProvider
from champo.providers.groq_provider import GroqProvider
from champo.providers.manager import ProviderManager
from champo.providers.ollama_provider import OllamaProvider
from champo.security.secrets import SecretStore
from champo.storage.sqlite_store import SqliteMemoryStore
from champo.tools.builtin import register_builtin_tools
from champo.tools.desktop import register_desktop_tools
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
    ollama_provider = OllamaProvider(
        base_url=cfg.ollama_base_url,
        default_model=cfg.default_ollama_model,
    )

    active_model: str | None = None
    if cfg.default_provider == "groq":
        active_model = cfg.default_groq_model
    elif cfg.default_provider == "gemini":
        active_model = cfg.default_gemini_model
    elif cfg.default_provider == "ollama":
        active_model = cfg.default_ollama_model

    provider_manager = ProviderManager(
        providers={
            "groq": groq_provider,
            "gemini": gemini_provider,
            "ollama": ollama_provider,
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


async def run_daemon(config: ChampoConfig | None = None) -> None:
    """Start the CHAMPO Unix socket daemon and serve until SIGINT/SIGTERM."""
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
    await knowledge_index.initialize()
    await mcp_manager.start(orchestrator.tool_registry)

    await server.start()
    logger.info("CHAMPO daemon listening on %s", server.socket_path)
    warmup_task: asyncio.Task[None] | None = None
    if orchestrator.voice_controller is not None:
        tts_eng = getattr(orchestrator.voice_controller, "_tts_engine", None)
        warmup_fn = getattr(tts_eng, "warmup", None)
        if callable(warmup_fn):
            warmup_task = asyncio.create_task(warmup_fn())
    try:
        await stop_event.wait()
    finally:
        if warmup_task is not None and not warmup_task.done():
            warmup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await warmup_task
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        logger.info("Shutting down CHAMPO daemon...")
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for `champo-daemon` and `python -m champo`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    args = _parse_args(argv)
    cfg = ChampoConfig.load()
    updates: dict[str, Any] = {}
    if args.dev_tools:
        updates["enable_dev_tools"] = True
    if args.socket is not None:
        updates["socket_path"] = args.socket
    if updates:
        cfg = cfg.model_copy(update=updates)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_daemon(cfg))


if __name__ == "__main__":
    main()
