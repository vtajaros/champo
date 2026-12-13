"""Piper neural TTS engine piped directly into PipeWire ``pw-play``."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import gc
import json
import logging
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from champo.core.errors import ChampoError, ErrorCode
from champo.voice.base import BaseTTSEngine

logger = logging.getLogger(__name__)

ProcessFactory = Callable[..., Awaitable[Any]]

DEFAULT_PIPER_SAMPLE_RATE = 22050
DEFAULT_VOICES_DIR = Path.home() / ".local" / "share" / "champo" / "voices"
_PIPE_CHUNK_BYTES = 4096


def _discover_voice_model(voices_dir: Path) -> Path | None:
    if not voices_dir.is_dir():
        return None
    matches = sorted(voices_dir.glob("*.onnx"))
    return matches[0] if matches else None


def _read_sample_rate(model_path: Path, default: int = DEFAULT_PIPER_SAMPLE_RATE) -> int:
    config_path = Path(f"{model_path}.json")
    if not config_path.is_file():
        return default
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        audio = data.get("audio")
        if isinstance(audio, dict):
            rate = audio.get("sample_rate")
            if isinstance(rate, int) and rate > 0:
                return rate
    except Exception as exc:
        logger.warning("Failed reading Piper model config '%s': %s", config_path, exc)
    return default


class PiperTTSEngine(BaseTTSEngine):
    """Synthesizes speech with Piper and streams raw PCM into ``pw-play``."""

    def __init__(
        self,
        *,
        model_path: Path | None = None,
        voices_dir: Path = DEFAULT_VOICES_DIR,
        piper_binary: str | None = None,
        player_binary: str | None = None,
        process_factory: ProcessFactory | None = None,
    ) -> None:
        self._explicit_model_path = model_path
        self._voices_dir = voices_dir
        self._piper_binary = piper_binary
        self._player_binary = player_binary
        self._process_factory = process_factory
        self._active_piper: Any | None = None
        self._active_player: Any | None = None
        self._stop_requested: bool = False

    def _resolve_piper(self) -> str | None:
        if self._piper_binary is not None:
            if self._process_factory is not None:
                return self._piper_binary
            return shutil.which(self._piper_binary)
        return shutil.which("piper-tts") or shutil.which("piper")

    def _resolve_player(self) -> str | None:
        if self._player_binary is not None:
            if self._process_factory is not None:
                return self._player_binary
            return shutil.which(self._player_binary)
        return shutil.which("pw-play")

    def _resolve_model(self) -> Path | None:
        if self._explicit_model_path is not None:
            return self._explicit_model_path if self._explicit_model_path.is_file() else None
        return _discover_voice_model(self._voices_dir)

    def is_available(self) -> bool:
        """Return True if Piper binary, ``pw-play``, and an ONNX voice model are present."""
        return (
            self._resolve_piper() is not None
            and self._resolve_player() is not None
            and self._resolve_model() is not None
        )

    async def speak_sentence(self, text: str) -> None:
        """Synthesize ``text`` via Piper and stream raw PCM directly to ``pw-play``."""
        cleaned = text.strip()
        if not cleaned:
            return

        piper_bin = self._resolve_piper()
        player_bin = self._resolve_player()
        model_path = self._resolve_model()
        if piper_bin is None or player_bin is None or model_path is None:
            raise ChampoError(
                ErrorCode.NOT_FOUND,
                "Piper TTS engine, pw-play, or voice model is unavailable.",
            )

        sample_rate = _read_sample_rate(model_path)
        factory: ProcessFactory = (
            self._process_factory
            if self._process_factory is not None
            else asyncio.create_subprocess_exec
        )

        self._stop_requested = False
        piper_proc = await factory(
            piper_bin,
            "--model",
            str(model_path),
            "--output-raw",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        player_proc = await factory(
            player_bin,
            "--raw",
            "--rate",
            str(sample_rate),
            "--channels",
            "1",
            "--format",
            "s16",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._active_piper = piper_proc
        self._active_player = player_proc

        try:
            if piper_proc.stdin is not None:
                piper_proc.stdin.write(cleaned.encode("utf-8") + b"\n")
                await piper_proc.stdin.drain()
                piper_proc.stdin.close()

            if piper_proc.stdout is not None and player_proc.stdin is not None:
                while not self._stop_requested:
                    chunk: bytes = await piper_proc.stdout.read(_PIPE_CHUNK_BYTES)
                    if not chunk:
                        break
                    player_proc.stdin.write(chunk)
                    await player_proc.stdin.drain()
                with contextlib.suppress(Exception):
                    player_proc.stdin.close()

            await asyncio.gather(
                piper_proc.wait(),
                player_proc.wait(),
                return_exceptions=True,
            )
        except (BrokenPipeError, ConnectionResetError):
            if not self._stop_requested:
                logger.debug("TTS pipe closed early during playback.")
        finally:
            if self._active_piper is piper_proc:
                self._active_piper = None
            if self._active_player is player_proc:
                self._active_player = None

    async def stop(self) -> None:
        """Immediately kill active ``piper`` and ``pw-play`` processes for instant barge-in."""
        self._stop_requested = True
        procs = [self._active_player, self._active_piper]
        self._active_player = None
        self._active_piper = None

        for proc in procs:
            if proc is None or proc.returncode is not None:
                continue
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=0.5)


DEFAULT_KOKORO_DIR = DEFAULT_VOICES_DIR / "kokoro"
DEFAULT_KOKORO_VOICE = "am_puck"
DEFAULT_KOKORO_SPEED = 1.05
_KOKORO_SAMPLE_RATE = 24000


def _discover_kokoro_files(kokoro_dir: Path) -> tuple[Path, Path] | None:
    if not kokoro_dir.is_dir():
        return None
    voices = kokoro_dir / "voices-v1.0.bin"
    if not voices.is_file():
        return None
    for candidate in ("kokoro-v1.0.int8.onnx", "kokoro-v1.0.onnx"):
        model = kokoro_dir / candidate
        if model.is_file():
            return (model, voices)
    return None


class KokoroTTSEngine(BaseTTSEngine):
    """Fast local expressive neural TTS via ``kokoro-onnx`` -> PipeWire ``pw-play``."""

    def __init__(
        self,
        *,
        kokoro_dir: Path = DEFAULT_KOKORO_DIR,
        voice: str = DEFAULT_KOKORO_VOICE,
        speed: float = DEFAULT_KOKORO_SPEED,
        lang: str = "en-us",
        idle_unload_sec: float = 300.0,
        player_binary: str | None = None,
        process_factory: ProcessFactory | None = None,
    ) -> None:
        self._kokoro_dir = kokoro_dir
        self._voice = voice
        self._speed = speed
        self._lang = lang
        self._idle_unload_sec = idle_unload_sec
        self._player_binary = player_binary
        self._process_factory = process_factory
        self._kokoro: Any | None = None
        self._unload_task: asyncio.Task[None] | None = None
        self._active_player: Any | None = None
        self._stop_requested: bool = False

    def _resolve_player(self) -> str | None:
        if self._player_binary is not None:
            if self._process_factory is not None:
                return self._player_binary
            return shutil.which(self._player_binary)
        return shutil.which("pw-play")

    def is_available(self) -> bool:
        """Return True if ``kokoro_onnx``, local model files, and ``pw-play`` are available."""
        try:
            import kokoro_onnx as _kokoro_onnx  # noqa: F401
        except ImportError:
            return False
        return (
            _discover_kokoro_files(self._kokoro_dir) is not None
            and self._resolve_player() is not None
        )

    def _get_kokoro(self) -> Any:
        if self._kokoro is not None:
            return self._kokoro
        files = _discover_kokoro_files(self._kokoro_dir)
        if files is None:
            raise ChampoError(ErrorCode.NOT_FOUND, "Kokoro ONNX voice files not found.")
        from kokoro_onnx import Kokoro

        model_path, voices_path = files
        self._kokoro = Kokoro(str(model_path), str(voices_path))
        return self._kokoro

    async def warmup(self) -> None:
        """Pre-load ONNX weights and JIT-warm the graph silently at daemon startup."""
        if not self.is_available():
            return
        try:
            kokoro = await asyncio.to_thread(self._get_kokoro)
            await asyncio.to_thread(
                kokoro.create,
                "Hi.",
                voice=self._voice,
                speed=self._speed,
                lang=self._lang,
            )
            logger.info("Kokoro TTS warmed up (voice=%s).", self._voice)
        except Exception as exc:
            logger.warning("Kokoro TTS warmup failed: %s", exc)

    def _schedule_idle_unload(self) -> None:
        """Unload Kokoro ONNX weights after idle_unload_sec of silence to keep idle RAM low."""
        if self._idle_unload_sec <= 0:
            return
        if self._unload_task is not None and not self._unload_task.done():
            self._unload_task.cancel()

        async def _unload_later() -> None:
            await asyncio.sleep(self._idle_unload_sec)
            if self._kokoro is not None:
                self._kokoro = None
                gc.collect()
                with contextlib.suppress(Exception):
                    ctypes.CDLL("libc.so.6").malloc_trim(0)
                logger.info("Unloaded idle Kokoro TTS model to free RAM.")

        with contextlib.suppress(RuntimeError):
            self._unload_task = asyncio.create_task(_unload_later())

    async def synthesize_pcm(self, text: str) -> bytes:
        """Synthesize ``text`` to raw 24kHz mono s16le PCM bytes without opening a player."""
        cleaned = text.strip()
        if not cleaned:
            return b""
        import numpy as np

        kokoro = await asyncio.to_thread(self._get_kokoro)
        samples, _sr = await asyncio.to_thread(
            kokoro.create,
            cleaned,
            voice=self._voice,
            speed=self._speed,
            lang=self._lang,
        )
        self._schedule_idle_unload()
        return bytes((np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())

    async def open_stream_player(self) -> Any:
        """Open a single persistent ``pw-play`` 24kHz mono s16le stream for a full spoken turn."""
        player_bin = self._resolve_player()
        if player_bin is None:
            raise ChampoError(ErrorCode.NOT_FOUND, "pw-play is unavailable for Kokoro TTS.")
        factory: ProcessFactory = (
            self._process_factory
            if self._process_factory is not None
            else asyncio.create_subprocess_exec
        )
        self._stop_requested = False
        proc = await factory(
            player_bin,
            "--raw",
            "--rate",
            str(_KOKORO_SAMPLE_RATE),
            "--channels",
            "1",
            "--format",
            "s16",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._active_player = proc
        return proc

    async def close_stream_player(self, proc: Any) -> None:
        """Close stdin on the persistent ``pw-play`` stream and wait for clean drain."""
        try:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            await proc.wait()
        finally:
            if self._active_player is proc:
                self._active_player = None

    async def speak_sentence(self, text: str) -> None:
        """Synthesize expressive local neural audio and stream raw PCM directly to ``pw-play``."""
        cleaned = text.strip()
        if not cleaned:
            return

        player_bin = self._resolve_player()
        if player_bin is None:
            raise ChampoError(ErrorCode.NOT_FOUND, "pw-play is unavailable for Kokoro TTS.")

        import numpy as np

        kokoro = await asyncio.to_thread(self._get_kokoro)
        factory: ProcessFactory = (
            self._process_factory
            if self._process_factory is not None
            else asyncio.create_subprocess_exec
        )

        self._stop_requested = False
        player_proc = await factory(
            player_bin,
            "--raw",
            "--rate",
            str(_KOKORO_SAMPLE_RATE),
            "--channels",
            "1",
            "--format",
            "s16",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._active_player = player_proc

        try:
            if hasattr(kokoro, "create_stream"):
                stream = kokoro.create_stream(
                    cleaned,
                    voice=self._voice,
                    speed=self._speed,
                    lang=self._lang,
                )
                async for samples, _sr in stream:
                    if self._stop_requested:
                        break
                    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                    if player_proc.stdin is not None and pcm:
                        player_proc.stdin.write(pcm)
                        await player_proc.stdin.drain()
            else:
                samples, _sr = await asyncio.to_thread(
                    kokoro.create,
                    cleaned,
                    voice=self._voice,
                    speed=self._speed,
                    lang=self._lang,
                )
                if not self._stop_requested and player_proc.stdin is not None:
                    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                    player_proc.stdin.write(pcm)
                    await player_proc.stdin.drain()

            if player_proc.stdin is not None:
                with contextlib.suppress(Exception):
                    player_proc.stdin.close()
            await player_proc.wait()
        except (BrokenPipeError, ConnectionResetError):
            if not self._stop_requested:
                logger.debug("Kokoro TTS playback pipe closed early.")
        finally:
            if self._active_player is player_proc:
                self._active_player = None

    async def stop(self) -> None:
        """Immediately kill active ``pw-play`` process for instant barge-in."""
        self._stop_requested = True
        proc = self._active_player
        self._active_player = None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=0.5)


DEFAULT_EDGE_TTS_VOICE = "en-US-AndrewMultilingualNeural"
_EDGE_PCM_SAMPLE_RATE = 24000


class EdgeTTSEngine(BaseTTSEngine):
    """Expressive free neural TTS via ``edge-tts`` -> ``ffmpeg`` -> PipeWire ``pw-play``."""

    def __init__(
        self,
        *,
        voice: str = DEFAULT_EDGE_TTS_VOICE,
        rate: str = "+4%",
        ffmpeg_binary: str | None = None,
        player_binary: str | None = None,
        process_factory: ProcessFactory | None = None,
    ) -> None:
        self._voice = voice
        self._rate = rate
        self._ffmpeg_binary = ffmpeg_binary
        self._player_binary = player_binary
        self._process_factory = process_factory
        self._active_ffmpeg: Any | None = None
        self._active_player: Any | None = None
        self._stop_requested: bool = False

    def _resolve_ffmpeg(self) -> str | None:
        if self._ffmpeg_binary is not None:
            if self._process_factory is not None:
                return self._ffmpeg_binary
            return shutil.which(self._ffmpeg_binary)
        return shutil.which("ffmpeg")

    def _resolve_player(self) -> str | None:
        if self._player_binary is not None:
            if self._process_factory is not None:
                return self._player_binary
            return shutil.which(self._player_binary)
        return shutil.which("pw-play")

    def is_available(self) -> bool:
        """Return True if ``edge_tts``, ``ffmpeg``, and ``pw-play`` are all available."""
        try:
            import edge_tts as _edge_tts  # noqa: F401
        except ImportError:
            return False
        return self._resolve_ffmpeg() is not None and self._resolve_player() is not None

    async def speak_sentence(self, text: str) -> None:
        """Stream expressive neural audio from ``edge-tts`` through ``ffmpeg`` into ``pw-play``."""
        cleaned = text.strip()
        if not cleaned:
            return

        ffmpeg_bin = self._resolve_ffmpeg()
        player_bin = self._resolve_player()
        if ffmpeg_bin is None or player_bin is None:
            raise ChampoError(
                ErrorCode.NOT_FOUND,
                "ffmpeg or pw-play is unavailable for Edge TTS.",
            )

        import edge_tts

        factory: ProcessFactory = (
            self._process_factory
            if self._process_factory is not None
            else asyncio.create_subprocess_exec
        )

        self._stop_requested = False
        ffmpeg_proc = await factory(
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "mp3",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-ac",
            "1",
            "-ar",
            str(_EDGE_PCM_SAMPLE_RATE),
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        player_proc = await factory(
            player_bin,
            "--raw",
            "--rate",
            str(_EDGE_PCM_SAMPLE_RATE),
            "--channels",
            "1",
            "--format",
            "s16",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._active_ffmpeg = ffmpeg_proc
        self._active_player = player_proc

        async def _feed_mp3() -> None:
            comm = edge_tts.Communicate(cleaned, voice=self._voice, rate=self._rate)
            try:
                async for chunk in comm.stream():
                    if self._stop_requested:
                        break
                    if chunk.get("type") == "audio" and ffmpeg_proc.stdin is not None:
                        data = chunk.get("data")
                        if isinstance(data, (bytes, bytearray)) and data:
                            ffmpeg_proc.stdin.write(data)
                            await ffmpeg_proc.stdin.drain()
            finally:
                if ffmpeg_proc.stdin is not None:
                    with contextlib.suppress(Exception):
                        ffmpeg_proc.stdin.close()

        async def _pump_pcm() -> None:
            if ffmpeg_proc.stdout is None or player_proc.stdin is None:
                return
            try:
                while not self._stop_requested:
                    pcm: bytes = await ffmpeg_proc.stdout.read(_PIPE_CHUNK_BYTES)
                    if not pcm:
                        break
                    player_proc.stdin.write(pcm)
                    await player_proc.stdin.drain()
            finally:
                with contextlib.suppress(Exception):
                    player_proc.stdin.close()

        try:
            await asyncio.gather(_feed_mp3(), _pump_pcm())
            await asyncio.gather(
                ffmpeg_proc.wait(),
                player_proc.wait(),
                return_exceptions=True,
            )
        except (BrokenPipeError, ConnectionResetError):
            if not self._stop_requested:
                logger.debug("Edge TTS audio pipe closed early.")
        finally:
            if self._active_ffmpeg is ffmpeg_proc:
                self._active_ffmpeg = None
            if self._active_player is player_proc:
                self._active_player = None

    async def stop(self) -> None:
        """Immediately kill active ``ffmpeg`` and ``pw-play`` processes for instant barge-in."""
        self._stop_requested = True
        procs = [self._active_player, self._active_ffmpeg]
        self._active_player = None
        self._active_ffmpeg = None
        for proc in procs:
            if proc is None or proc.returncode is not None:
                continue
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=0.5)


class FallbackTTSEngine(BaseTTSEngine):
    """Uses an expressive primary TTS engine with automatic local Piper offline fallback."""

    def __init__(self, primary: BaseTTSEngine, fallback: BaseTTSEngine) -> None:
        self._primary = primary
        self._fallback = fallback
        self._stopped = False

    @property
    def primary(self) -> BaseTTSEngine:
        return self._primary

    async def warmup(self) -> None:
        fn = getattr(self._primary, "warmup", None)
        if callable(fn):
            await fn()

    def is_available(self) -> bool:
        return self._primary.is_available() or self._fallback.is_available()

    async def speak_sentence(self, text: str) -> None:
        self._stopped = False
        if self._primary.is_available():
            try:
                await self._primary.speak_sentence(text)
                return
            except Exception as exc:
                if self._stopped:
                    return
                logger.warning("Primary TTS failed (%s); falling back to local Piper.", exc)
        if not self._stopped and self._fallback.is_available():
            await self._fallback.speak_sentence(text)

    async def stop(self) -> None:
        self._stopped = True
        await asyncio.gather(
            self._primary.stop(),
            self._fallback.stop(),
            return_exceptions=True,
        )
