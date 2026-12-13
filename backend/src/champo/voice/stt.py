"""Speech-to-text engines (local whisper.cpp + Groq Whisper) and STTManager."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import groq

from champo.core.errors import ChampoError, ErrorCode
from champo.security.secrets import SecretStore
from champo.voice.base import BaseSTTEngine, STTMode, TranscriptResult

logger = logging.getLogger(__name__)

CommandRunner = Callable[[Sequence[str]], Awaitable[tuple[int, str, str]]]

GROQ_STT_MODEL = "whisper-large-v3-turbo"
_GROQ_TAGLISH_PROMPT = "English and Tagalog/Taglish desktop commands for Champo."
_NON_LATIN_SCRIPT_RE = re.compile(
    r"[\u0400-\u052F\u0600-\u06FF\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]"
)
_WHISPER_BOILERPLATE: frozenset[str] = frozenset(
    {
        "",
        "thank you",
        "thank you for watching",
        "thanks for watching",
        "subtitles by amara.org",
        "subtitles by the amara.org community",
        "you",
    }
)


def sanitize_transcript(text: str) -> str:
    """Reject non-Latin Whisper hallucinations (Cyrillic/CJK/Arabic) and silence boilerplate."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    if _NON_LATIN_SCRIPT_RE.search(cleaned):
        logger.info("Filtered non-Latin Whisper hallucination: %r", cleaned[:40])
        return ""
    if cleaned.lower().rstrip(".!? ") in _WHISPER_BOILERPLATE:
        return ""
    return cleaned


async def _run_command(
    cmd: Sequence[str],
    *,
    timeout_sec: float,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise ChampoError(
            ErrorCode.TIMEOUT,
            f"STT subprocess timed out after {timeout_sec:.1f}s.",
        ) from exc
    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


class WhisperCppSTTEngine(BaseSTTEngine):
    """Local offline speech-to-text using ``whisper-cli`` / ``whisper-cpp``."""

    engine_id: str = "whisper.cpp"

    def __init__(
        self,
        *,
        model_path: Path | None = None,
        binary: str | None = None,
        timeout_sec: float = 30.0,
        runner: CommandRunner | None = None,
    ) -> None:
        self._model_path = model_path
        self._binary = binary
        self._timeout_sec = timeout_sec
        self._runner = runner

    def _resolve_binary(self) -> str | None:
        if self._binary is not None:
            if self._runner is not None:
                return self._binary
            return shutil.which(self._binary)
        return shutil.which("whisper-cli") or shutil.which("whisper-cpp")

    async def is_available(self) -> bool:
        """Return True if a whisper.cpp binary and model file are both present."""
        if self._model_path is None or not self._model_path.is_file():
            return False
        return self._resolve_binary() is not None

    async def transcribe(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
    ) -> TranscriptResult:
        """Transcribe WAV bytes via ``whisper-cli`` using a temporary WAV file."""
        binary = self._resolve_binary()
        if binary is None or self._model_path is None or not self._model_path.is_file():
            raise ChampoError(
                ErrorCode.NOT_FOUND,
                "whisper.cpp binary or model file is unavailable.",
            )

        started = time.monotonic()
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp.write(wav_bytes)
                tmp_path = tmp.name

            cmd = (
                binary,
                "-m",
                str(self._model_path),
                "-l",
                language if language else "auto",
                "--no-timestamps",
                "-nt",
                "-f",
                tmp_path,
            )
            if self._runner is not None:
                rc, stdout, stderr = await self._runner(cmd)
            else:
                rc, stdout, stderr = await _run_command(cmd, timeout_sec=self._timeout_sec)

            if rc != 0:
                detail = stderr.strip() or f"exit code {rc}"
                raise ChampoError(
                    ErrorCode.UNKNOWN,
                    f"whisper.cpp transcription failed: {detail}",
                )

            duration_ms = int((time.monotonic() - started) * 1000)
            return TranscriptResult(
                text=stdout.strip(),
                engine=self.engine_id,
                language=language,
                duration_ms=duration_ms,
            )
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)


class GroqWhisperSTTEngine(BaseSTTEngine):
    """Cloud speech-to-text using Groq ``whisper-large-v3-turbo``."""

    engine_id: str = "groq"

    def __init__(
        self,
        secret_store: SecretStore | None = None,
        *,
        api_key: str | None = None,
        model: str = GROQ_STT_MODEL,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._api_key = api_key
        self._model = model
        self._client_factory: Callable[[str], Any] = (
            client_factory
            if client_factory is not None
            else (lambda key: groq.AsyncGroq(api_key=key))
        )
        self._client: Any | None = None
        self._client_key: str | None = None

    async def _resolve_api_key(self) -> str | None:
        if self._api_key and self._api_key.strip():
            return self._api_key.strip()
        if self._secret_store is not None:
            return await self._secret_store.get_key("groq")
        return None

    async def is_available(self) -> bool:
        """Return True if a Groq API key is configured."""
        return (await self._resolve_api_key()) is not None

    async def _get_client(self) -> Any:
        key = await self._resolve_api_key()
        if not key:
            raise ChampoError(
                ErrorCode.AUTH,
                "Missing Groq API key for speech-to-text.",
            )
        if self._client is None or self._client_key != key:
            self._client = self._client_factory(key)
            self._client_key = key
        return self._client

    async def transcribe(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
    ) -> TranscriptResult:
        """Transcribe WAV bytes via Groq Whisper API."""
        client = await self._get_client()
        started = time.monotonic()
        kwargs: dict[str, Any] = {
            "model": self._model,
            "file": ("speech.wav", wav_bytes, "audio/wav"),
            "language": language if language else "en",
            "prompt": _GROQ_TAGLISH_PROMPT,
        }

        try:
            response = await client.audio.transcriptions.create(**kwargs)
        except ChampoError:
            raise
        except Exception as exc:
            raise ChampoError(
                ErrorCode.NETWORK,
                f"Groq transcription failed: {exc}",
            ) from exc

        raw_text = str(getattr(response, "text", "") or "").strip()
        text = sanitize_transcript(raw_text)
        detected_lang = getattr(response, "language", None)
        if not isinstance(detected_lang, str):
            detected_lang = language or "en"

        duration_ms = int((time.monotonic() - started) * 1000)
        return TranscriptResult(
            text=text,
            engine=self.engine_id,
            language=detected_lang,
            duration_ms=duration_ms,
        )


class STTManager:
    """Coordinates local ``whisper.cpp`` and cloud Groq Whisper STT engines."""

    def __init__(
        self,
        *,
        local: BaseSTTEngine,
        groq: BaseSTTEngine,
        mode: STTMode = STTMode.AUTO,
    ) -> None:
        self._local = local
        self._groq = groq
        self._mode = mode

    @property
    def mode(self) -> STTMode:
        """Return the active STT routing mode."""
        return self._mode

    @mode.setter
    def mode(self, value: STTMode) -> None:
        self._mode = value

    async def engine_availability(self) -> dict[str, bool]:
        """Return availability map ``{"local": bool, "groq": bool}``."""
        return {
            "local": await self._local.is_available(),
            "groq": await self._groq.is_available(),
        }

    async def transcribe(
        self,
        wav_bytes: bytes,
        *,
        language: str | None = None,
    ) -> TranscriptResult:
        """Transcribe WAV audio according to the active ``STTMode``."""
        if self._mode == STTMode.LOCAL:
            if not await self._local.is_available():
                raise ChampoError(
                    ErrorCode.NOT_FOUND,
                    "Local STT engine (whisper.cpp) is not available.",
                )
            return await self._local.transcribe(wav_bytes, language=language)

        if self._mode == STTMode.GROQ:
            if not await self._groq.is_available():
                raise ChampoError(
                    ErrorCode.AUTH,
                    "Groq STT engine is not available (missing API key).",
                )
            return await self._groq.transcribe(wav_bytes, language=language)

        # STTMode.AUTO: try local first, fall back to Groq on unavailability or failure.
        local_error: Exception | None = None
        if await self._local.is_available():
            try:
                return await self._local.transcribe(wav_bytes, language=language)
            except Exception as exc:
                local_error = exc
                logger.warning(
                    "Local STT failed (%s); falling back to Groq Whisper.",
                    exc,
                )

        if await self._groq.is_available():
            return await self._groq.transcribe(wav_bytes, language=language)

        if isinstance(local_error, ChampoError):
            raise local_error
        raise ChampoError(
            ErrorCode.NOT_FOUND,
            "No STT engine is available (configure local whisper.cpp or Groq API key).",
        )
