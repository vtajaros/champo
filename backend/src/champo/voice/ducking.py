"""PipeWire / PulseAudio-compat media ducking via ``pactl``."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from collections.abc import Awaitable, Callable, Sequence

from champo.voice.base import AudioDucker

logger = logging.getLogger(__name__)

CommandRunner = Callable[[Sequence[str]], Awaitable[tuple[int, str, str]]]

_SINK_INPUT_HEADER_RE = re.compile(r"^Sink Input #(\d+)\s*$")
_VOLUME_PCT_RE = re.compile(r"(\d+)%")
_PROP_LINE_RE = re.compile(
    r'^\s*(application\.name|application\.process\.binary|media\.name)\s*=\s*"([^"]*)"'
)
_EXCLUDED_TOKENS: tuple[str, ...] = ("pw-play", "piper", "champo")


async def _default_run_command(cmd: Sequence[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _parse_sink_inputs(output: str) -> list[tuple[int, int, list[str]]]:
    """Parse ``pactl list sink-inputs`` into ``(sink_input_id, volume_pct, labels)``."""
    entries: list[tuple[int, int, list[str]]] = []
    current_id: int | None = None
    current_vol: int | None = None
    current_labels: list[str] = []

    def _flush() -> None:
        if current_id is not None and current_vol is not None:
            entries.append((current_id, current_vol, list(current_labels)))

    for line in output.splitlines():
        header_match = _SINK_INPUT_HEADER_RE.match(line.strip())
        if header_match:
            _flush()
            current_id = int(header_match.group(1))
            current_vol = None
            current_labels = []
            continue

        if current_id is None:
            continue

        stripped = line.strip()
        if stripped.startswith("Volume:") and current_vol is None:
            pct_match = _VOLUME_PCT_RE.search(stripped)
            if pct_match:
                current_vol = int(pct_match.group(1))
            continue

        prop_match = _PROP_LINE_RE.match(line)
        if prop_match:
            current_labels.append(prop_match.group(2))

    _flush()
    return entries


def _is_champo_or_tts_stream(labels: Sequence[str]) -> bool:
    for label in labels:
        lowered = label.lower()
        if any(token in lowered for token in _EXCLUDED_TOKENS):
            return True
    return False


class PipeWireDucker(AudioDucker):
    """Ducks non-CHAMPO PipeWire sink-inputs via ``pactl`` and restores them cleanly."""

    def __init__(
        self,
        *,
        binary: str = "pactl",
        runner: CommandRunner | None = None,
    ) -> None:
        self._binary = binary
        self._runner = runner
        self._saved_volumes: dict[int, int] = {}

    def is_available(self) -> bool:
        """Return True if ``pactl`` (or an injected runner) is available."""
        if self._runner is not None:
            return True
        return shutil.which(self._binary) is not None

    async def duck(self, factor: float = 0.25) -> None:
        """Lower active non-CHAMPO sink-inputs by ``factor`` (idempotent if ducked)."""
        if self._saved_volumes or not self.is_available():
            return

        clamped_factor = min(max(factor, 0.0), 1.0)
        runner = self._runner if self._runner is not None else _default_run_command
        try:
            rc, stdout, _stderr = await runner((self._binary, "list", "sink-inputs"))
        except Exception as exc:
            logger.warning("PipeWire ducking failed listing sink-inputs: %s", exc)
            return

        if rc != 0:
            return

        for sink_input_id, orig_pct, labels in _parse_sink_inputs(stdout):
            if _is_champo_or_tts_stream(labels):
                continue
            target_pct = max(5, int(orig_pct * clamped_factor))
            self._saved_volumes[sink_input_id] = orig_pct
            try:
                await runner(
                    (
                        self._binary,
                        "set-sink-input-volume",
                        str(sink_input_id),
                        f"{target_pct}%",
                    )
                )
            except Exception as exc:
                logger.warning(
                    "Failed to duck sink-input #%d: %s",
                    sink_input_id,
                    exc,
                )

    async def restore(self) -> None:
        """Restore every previously ducked sink-input back to its recorded volume."""
        if not self._saved_volumes:
            return

        saved = dict(self._saved_volumes)
        self._saved_volumes.clear()
        if not self.is_available():
            return

        runner = self._runner if self._runner is not None else _default_run_command
        for sink_input_id, orig_pct in saved.items():
            try:
                await runner(
                    (
                        self._binary,
                        "set-sink-input-volume",
                        str(sink_input_id),
                        f"{orig_pct}%",
                    )
                )
            except Exception as exc:
                logger.debug(
                    "Ignoring restore error for sink-input #%d: %s",
                    sink_input_id,
                    exc,
                )
