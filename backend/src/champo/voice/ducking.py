"""PipeWire / PulseAudio-compat media ducking via ``pactl``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from champo.voice.base import AudioDucker

logger = logging.getLogger(__name__)

CommandRunner = Callable[[Sequence[str]], Awaitable[tuple[int, str, str]]]

_SINK_INPUT_HEADER_RE = re.compile(r"^Sink Input #(\d+)\s*$")
_VOLUME_PCT_RE = re.compile(r"(\d+)%")
_PROP_LINE_RE = re.compile(
    r'^\s*(application\.name|application\.process\.binary|media\.name)\s*=\s*"([^"]*)"'
)
_EXCLUDED_TOKENS: tuple[str, ...] = (
    "pw-play",
    "piper",
    "champo",
    "speech-dispatcher",
    "sd_dummy",
)
_APP_IDENTITY_PROPS: frozenset[str] = frozenset(
    {"application.name", "application.process.binary"}
)


@dataclass(frozen=True)
class _ParsedSinkInput:
    sink_input_id: int
    volume_pct: int
    labels: tuple[str, ...]
    app_keys: tuple[str, ...]


@dataclass(frozen=True)
class _DuckedStream:
    sink_input_id: int
    orig_pct: int
    target_pct: int
    app_keys: tuple[str, ...]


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


def _parse_sink_inputs_detailed(output: str) -> list[_ParsedSinkInput]:
    """Parse ``pactl list sink-inputs`` into structured stream metadata."""
    entries: list[_ParsedSinkInput] = []
    current_id: int | None = None
    current_vol: int | None = None
    current_labels: list[str] = []
    current_app_keys: list[str] = []

    def _flush() -> None:
        if current_id is not None and current_vol is not None:
            dedup_keys = tuple(dict.fromkeys(current_app_keys))
            entries.append(
                _ParsedSinkInput(
                    sink_input_id=current_id,
                    volume_pct=current_vol,
                    labels=tuple(current_labels),
                    app_keys=dedup_keys,
                )
            )

    for line in output.splitlines():
        header_match = _SINK_INPUT_HEADER_RE.match(line.strip())
        if header_match:
            _flush()
            current_id = int(header_match.group(1))
            current_vol = None
            current_labels = []
            current_app_keys = []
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
            prop_name, prop_val = prop_match.group(1), prop_match.group(2)
            current_labels.append(prop_val)
            if prop_name in _APP_IDENTITY_PROPS and prop_val.strip():
                current_app_keys.append(prop_val.strip().lower())

    _flush()
    return entries


def _parse_sink_inputs(output: str) -> list[tuple[int, int, list[str]]]:
    """Parse ``pactl list sink-inputs`` into ``(sink_input_id, volume_pct, labels)``."""
    return [
        (entry.sink_input_id, entry.volume_pct, list(entry.labels))
        for entry in _parse_sink_inputs_detailed(output)
    ]


def _is_champo_or_tts_stream(labels: Sequence[str]) -> bool:
    for label in labels:
        lowered = label.lower()
        if any(token in lowered for token in _EXCLUDED_TOKENS):
            return True
    return False


def _default_state_path() -> Path:
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")
    return runtime_dir / "champo_duck_state.json"


class PipeWireDucker(AudioDucker):
    """Ducks non-CHAMPO PipeWire sink-inputs via ``pactl`` and restores them reliably.

    - Serializes ``duck()`` and ``restore()`` with an ``asyncio.Lock`` to prevent
      barge-in races where ``duck()`` finishes after ``restore()``.
    - Falls back to matching ``application.name`` / ``application.process.binary``
      when a browser (e.g. Firefox) destroys and recreates a Sink Input while ducked.
    - Persists ducked stream state to ``$XDG_RUNTIME_DIR/champo_duck_state.json`` so
      a daemon restart while speaking can still restore background media on startup.
    """

    def __init__(
        self,
        *,
        binary: str = "pactl",
        runner: CommandRunner | None = None,
        state_path: Path | None = None,
    ) -> None:
        self._binary = binary
        self._runner = runner
        self._state_path: Path | None = (
            state_path
            if state_path is not None
            else (_default_state_path() if runner is None else None)
        )
        self._lock = asyncio.Lock()
        self._saved_streams: dict[int, _DuckedStream] = {}

    def is_available(self) -> bool:
        """Return True if ``pactl`` (or an injected runner) is available."""
        if self._runner is not None:
            return True
        return shutil.which(self._binary) is not None

    def _persist_state(self) -> None:
        if self._state_path is None:
            return
        try:
            payload = [
                {
                    "sink_input_id": entry.sink_input_id,
                    "orig_pct": entry.orig_pct,
                    "target_pct": entry.target_pct,
                    "app_keys": list(entry.app_keys),
                }
                for entry in self._saved_streams.values()
            ]
            if not payload:
                self._clear_persisted_state()
                return
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._state_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload), encoding="utf-8")
            tmp_path.replace(self._state_path)
        except OSError as exc:
            logger.debug("Failed to persist duck state: %s", exc)

    def _load_persisted_state(self) -> list[_DuckedStream]:
        if self._state_path is None or not self._state_path.is_file():
            return []
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("Ignoring unreadable duck state file: %s", exc)
            self._clear_persisted_state()
            return []
        if not isinstance(raw, list):
            self._clear_persisted_state()
            return []
        loaded: list[_DuckedStream] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                sid = int(item["sink_input_id"])
                orig_pct = int(item["orig_pct"])
                target_pct = int(item.get("target_pct", max(5, int(orig_pct * 0.25))))
                raw_keys = item.get("app_keys") or []
                app_keys = tuple(str(k).lower() for k in raw_keys if isinstance(k, str) and k)
                loaded.append(
                    _DuckedStream(
                        sink_input_id=sid,
                        orig_pct=orig_pct,
                        target_pct=target_pct,
                        app_keys=app_keys,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return loaded

    def _clear_persisted_state(self) -> None:
        if self._state_path is None:
            return
        with contextlib.suppress(OSError):
            self._state_path.unlink()

    async def duck(self, factor: float = 0.25) -> None:
        """Lower active non-CHAMPO sink-inputs by ``factor`` (idempotent if ducked)."""
        async with self._lock:
            if self._saved_streams or not self.is_available():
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

            for entry in _parse_sink_inputs_detailed(stdout):
                if _is_champo_or_tts_stream(entry.labels):
                    continue
                target_pct = max(5, int(entry.volume_pct * clamped_factor))
                self._saved_streams[entry.sink_input_id] = _DuckedStream(
                    sink_input_id=entry.sink_input_id,
                    orig_pct=entry.volume_pct,
                    target_pct=target_pct,
                    app_keys=entry.app_keys,
                )
                try:
                    await runner(
                        (
                            self._binary,
                            "set-sink-input-volume",
                            str(entry.sink_input_id),
                            f"{target_pct}%",
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to duck sink-input #%d: %s",
                        entry.sink_input_id,
                        exc,
                    )

            if self._saved_streams:
                self._persist_state()

    async def restore(self) -> None:
        """Restore every previously ducked sink-input (including recreated browser streams)."""
        async with self._lock:
            saved: list[_DuckedStream]
            if self._saved_streams:
                saved = list(self._saved_streams.values())
                self._saved_streams.clear()
            else:
                saved = self._load_persisted_state()

            self._clear_persisted_state()
            if not saved or not self.is_available():
                return

            runner = self._runner if self._runner is not None else _default_run_command
            restored_ids: set[int] = set()
            missing: list[_DuckedStream] = []

            for entry in saved:
                try:
                    rc, _stdout, _stderr = await runner(
                        (
                            self._binary,
                            "set-sink-input-volume",
                            str(entry.sink_input_id),
                            f"{entry.orig_pct}%",
                        )
                    )
                except Exception as exc:
                    logger.debug(
                        "Ignoring restore error for sink-input #%d: %s",
                        entry.sink_input_id,
                        exc,
                    )
                    missing.append(entry)
                    continue

                if rc == 0:
                    restored_ids.add(entry.sink_input_id)
                else:
                    missing.append(entry)

            # Fallback for apps (like Firefox) that destroy & recreate Sink Inputs while ducked,
            # inheriting the ducked volume via PipeWire module-stream-restore.
            if not missing:
                return

            try:
                rc, stdout, _stderr = await runner((self._binary, "list", "sink-inputs"))
            except Exception as exc:
                logger.debug("Fallback sink-input scan failed during restore: %s", exc)
                return
            if rc != 0:
                return

            live_entries = _parse_sink_inputs_detailed(stdout)
            for missed in missing:
                if not missed.app_keys:
                    continue
                missed_key_set = set(missed.app_keys)
                for live in live_entries:
                    if live.sink_input_id in restored_ids:
                        continue
                    if _is_champo_or_tts_stream(live.labels):
                        continue
                    if not (missed_key_set & set(live.app_keys)):
                        continue
                    # Only restore streams that still look ducked near target_pct
                    if (
                        live.volume_pct < missed.orig_pct
                        and live.volume_pct <= missed.target_pct + 3
                    ):
                        try:
                            await runner(
                                (
                                    self._binary,
                                    "set-sink-input-volume",
                                    str(live.sink_input_id),
                                    f"{missed.orig_pct}%",
                                )
                            )
                            restored_ids.add(live.sink_input_id)
                        except Exception as exc:
                            logger.debug(
                                "Fallback restore failed for sink-input #%d: %s",
                                live.sink_input_id,
                                exc,
                            )
