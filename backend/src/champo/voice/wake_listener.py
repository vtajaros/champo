"""Always-on local 'Hey Champo' wake-word + VAD listener using sherpa-onnx KWS."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import math
import signal
import struct
import time
from pathlib import Path
from typing import Any

from champo.config import ChampoConfig
from champo.voice.capture import pcm16_to_wav, resolve_internal_mic_source
from champo.voice.vad import SileroVAD
from champo.voice.voiceprint import MAX_ENROLLMENT_SAMPLES, VoiceprintMatcher

logger = logging.getLogger("champo.wake")

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512  # 32ms @ 16kHz
FRAME_BYTES = FRAME_SAMPLES * 2
DEFAULT_WAKE_DIR = Path.home() / ".local" / "share" / "champo" / "wake"
DEFAULT_KWS_MODEL_DIR = DEFAULT_WAKE_DIR / "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"


def tokenize_keyword_phrase(phrase: str, vocab: set[str]) -> str:
    """Greedy longest-match BPE tokenizer turning e.g. 'HEY CHAMPO' into '▁HE Y ▁CHA M PO'."""
    pieces: list[str] = []
    for word in phrase.strip().upper().split():
        prefixed = f"\u2581{word}"
        idx = 0
        while idx < len(prefixed):
            matched: str | None = None
            for end in range(len(prefixed), idx, -1):
                candidate = prefixed[idx:end]
                if candidate in vocab:
                    matched = candidate
                    idx = end
                    break
            if matched is None:
                raise ValueError(f"Cannot tokenize '{prefixed[idx:]}' with KWS vocabulary.")
            pieces.append(matched)
    return " ".join(pieces)


def ensure_keywords_file(
    model_dir: Path,
    phrases: list[str],
    output_path: Path,
    *,
    boosting_score: float = 2.5,
    trigger_threshold: float = 0.12,
) -> Path:
    """Generate a sherpa-onnx keywords file from plain English phrases."""
    tokens_path = model_dir / "tokens.txt"
    vocab = {
        line.strip().split()[0]
        for line in tokens_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    lines: list[str] = []
    for phrase in phrases:
        cleaned = phrase.strip()
        if not cleaned:
            continue
        label = cleaned.upper().replace(" ", "_")
        tokenized = tokenize_keyword_phrase(cleaned, vocab)
        lines.append(f"{tokenized} :{boosting_score} #{trigger_threshold} @{label}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path


def frame_rms(pcm_bytes: bytes) -> float:
    """Compute normalized RMS amplitude [0.0..1.0] for s16le PCM bytes."""
    count = len(pcm_bytes) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    mean_sq = sum(s * s for s in samples) / count
    return math.sqrt(mean_sq) / 32768.0


class WakeUtteranceCapture:
    """Simple energy VAD segmenter capturing a spoken command after a wake-word hit."""

    def __init__(
        self,
        *,
        speech_threshold: float = 0.015,
        ignore_initial_ms: int = 180,
        silence_end_ms: int = 1050,
        no_speech_timeout_ms: int = 4500,
        max_duration_ms: int = 12000,
        frame_ms: int = 32,
    ) -> None:
        self._speech_threshold = speech_threshold
        self._ignore_frames = max(0, ignore_initial_ms // frame_ms)
        self._silence_end_frames = max(1, silence_end_ms // frame_ms)
        self._no_speech_frames = max(1, no_speech_timeout_ms // frame_ms)
        self._max_frames = max(1, max_duration_ms // frame_ms)
        self._frame_ms = frame_ms

        self._buffer = bytearray()
        self._total_frames = 0
        self._saw_speech = False
        self._silence_frames = 0

    def reset(self) -> None:
        self._buffer.clear()
        self._total_frames = 0
        self._saw_speech = False
        self._silence_frames = 0

    def snapshot_wav(self) -> bytes | None:
        """Return an interim WAV snapshot if speech has started and enough audio exists."""
        if not self._saw_speech or len(self._buffer) < 12_800:
            return None
        return pcm16_to_wav(bytes(self._buffer), sample_rate=SAMPLE_RATE, channels=1)

    def feed(
        self,
        pcm_bytes: bytes,
        *,
        is_speech_override: bool | None = None,
    ) -> tuple[bool, bytes | None, int]:
        """Feed one 32ms s16le frame.

        Returns ``(done, wav_bytes_or_none, duration_ms)``.
        ``wav_bytes_or_none`` is ``None`` if timed out with no speech.
        """
        self._total_frames += 1
        if self._total_frames <= self._ignore_frames:
            return False, None, 0

        self._buffer.extend(pcm_bytes)
        speaking = (
            is_speech_override
            if is_speech_override is not None
            else (frame_rms(pcm_bytes) >= self._speech_threshold)
        )

        if speaking:
            self._saw_speech = True
            self._silence_frames = 0
        elif self._saw_speech:
            self._silence_frames += 1

        if self._saw_speech and self._silence_frames >= self._silence_end_frames:
            wav = pcm16_to_wav(bytes(self._buffer), sample_rate=SAMPLE_RATE, channels=1)
            dur = self._total_frames * self._frame_ms
            self.reset()
            return True, wav, dur

        if not self._saw_speech and self._total_frames >= self._no_speech_frames:
            self.reset()
            return True, None, 0

        if self._total_frames >= self._max_frames:
            wav_out: bytes | None = (
                pcm16_to_wav(bytes(self._buffer), sample_rate=SAMPLE_RATE, channels=1)
                if self._saw_speech
                else None
            )
            dur = self._total_frames * self._frame_ms
            self.reset()
            return True, wav_out, dur

        return False, None, 0


class WakeDaemon:
    """Connects to champo.sock, listens for 'Hey Champo', and ships VAD-trimmed WAV commands."""

    def __init__(
        self,
        *,
        socket_path: Path,
        model_dir: Path = DEFAULT_KWS_MODEL_DIR,
        phrases: list[str] | None = None,
        audio_target: str = "auto_internal",
        vad_threshold: float = 0.015,
    ) -> None:
        self._socket_path = socket_path
        self._model_dir = model_dir
        self._phrases = (
            phrases if phrases else ["HEY CHAMPO", "HEY SHAMPO", "HEY CHAMP", "OKAY CHAMPO"]
        )
        self._audio_target = audio_target
        self._vad_threshold = vad_threshold

        self._remote_state: str = "IDLE"
        self._awaiting_followup: bool = False
        self._followup_ready_at: float | None = None
        self._followup_timeout_ms: int = 2500
        self._writer: asyncio.StreamWriter | None = None
        self._req_seq: int = 0
        self._stop_event = asyncio.Event()

    def _on_remote_state(self, new_state: str) -> None:
        prev = self._remote_state
        self._remote_state = new_state
        if new_state == "SPEAKING":
            self._awaiting_followup = True
            self._followup_ready_at = None
        elif prev == "SPEAKING" and new_state == "IDLE" and self._awaiting_followup:
            self._followup_ready_at = time.monotonic() + 0.25
        elif new_state in ("PROCESSING", "EXECUTING"):
            self._followup_ready_at = None

    def _build_spotter(self) -> Any:
        import sherpa_onnx  # type: ignore[import-untyped]

        kw_file = ensure_keywords_file(
            self._model_dir,
            self._phrases,
            DEFAULT_WAKE_DIR / "champo_keywords.txt",
        )
        return sherpa_onnx.KeywordSpotter(
            tokens=str(self._model_dir / "tokens.txt"),
            encoder=str(self._model_dir / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            decoder=str(self._model_dir / "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            joiner=str(self._model_dir / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            num_threads=1,
            keywords_file=str(kw_file),
        )

    async def _send_op(self, op: str, fields: dict[str, Any] | None = None) -> bool:
        writer = self._writer
        if writer is None or writer.is_closing():
            return False
        self._req_seq += 1
        payload: dict[str, Any] = {"op": op, "req_id": f"wake-{self._req_seq}"}
        if fields:
            payload.update(fields)
        try:
            writer.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
            await writer.drain()
            return True
        except Exception:
            return False

    async def _ipc_loop(self) -> None:
        delay = 1.0
        while not self._stop_event.is_set():
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.open_unix_connection(
                    str(self._socket_path),
                    limit=1024 * 1024,
                )
                self._writer = writer
                delay = 1.0
                await self._send_op(
                    "client.hello",
                    {"role": "ear", "subscribe": ["state.changed", "tts.speaking"]},
                )
                logger.info("Connected to champo-daemon at %s", self._socket_path)
                while not self._stop_event.is_set():
                    raw = await reader.readline()
                    if not raw:
                        break
                    try:
                        msg = json.loads(raw.decode("utf-8"))
                    except Exception:
                        continue
                    mtype = msg.get("type")
                    if mtype in ("snapshot", "state.changed") and isinstance(msg.get("state"), str):
                        self._on_remote_state(msg["state"])
                    elif mtype == "tts.speaking":
                        self._on_remote_state("SPEAKING" if msg.get("speaking") else "IDLE")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("IPC connection retry in %.1fs (%s)", delay, exc)
            finally:
                self._writer = None
                if writer is not None:
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
            if not self._stop_event.is_set():
                await asyncio.sleep(delay)
                delay = min(10.0, delay * 2.0)

    async def _audio_loop(self) -> None:
        import numpy as np

        spotter: Any = None
        stream: Any = None
        voiceprint = VoiceprintMatcher()
        if voiceprint.is_ready():
            logger.info(
                "Wake listener using enrolled personal voiceprint "
                "(skipping sherpa-onnx to save RAM)."
            )
        else:
            spotter = await asyncio.to_thread(self._build_spotter)
            stream = spotter.create_stream()
        silero = SileroVAD(threshold=0.5, min_silence_sec=0.25)
        use_silero = silero.is_available()
        if use_silero:
            logger.info("Wake listener using neural Silero VAD (ignores fan/room noise).")
        capture = WakeUtteranceCapture(
            speech_threshold=self._vad_threshold,
            silence_end_ms=1000,
        )
        followup_capture = WakeUtteranceCapture(
            speech_threshold=self._vad_threshold,
            silence_end_ms=1000,
            no_speech_timeout_ms=self._followup_timeout_ms,
        )
        active_capture = capture
        capturing = False
        partial_frame_tick = 0
        last_partial_len = 0
        partial_task: asyncio.Task[bool] | None = None
        vp_speech_buf = bytearray()
        vp_in_speech = False
        vp_quiet_frames = 0

        target: str | None = None
        if self._audio_target == "auto_internal":
            target = await resolve_internal_mic_source()
        elif self._audio_target != "default":
            target = self._audio_target

        cmd = ["pw-record"]
        if target:
            cmd.extend(["--target", target])
            logger.info("Wake listener using internal mic: %s", target)
        cmd.extend(["--raw", "--format", "s16", "--rate", str(SAMPLE_RATE), "--channels", "1", "-"])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        kws_buf = bytearray()
        kws_active_frames = 0
        try:
            assert proc.stdout is not None
            while not self._stop_event.is_set():
                try:
                    raw = await proc.stdout.readexactly(FRAME_BYTES)
                except asyncio.IncompleteReadError:
                    break

                # Echo guard: do not self-trigger on CHAMPO's own voice or while busy
                if not capturing and self._remote_state in ("SPEAKING", "PROCESSING", "EXECUTING"):
                    kws_buf.clear()
                    kws_active_frames = 0
                    if use_silero:
                        silero.reset()
                    continue

                # Post-response 2.5s follow-up listening window (no wake word needed)
                if (
                    not capturing
                    and self._remote_state == "IDLE"
                    and self._followup_ready_at is not None
                    and time.monotonic() >= self._followup_ready_at
                ):
                    self._followup_ready_at = None
                    self._awaiting_followup = False
                    vp_speech_buf.clear()
                    vp_in_speech = False
                    vp_quiet_frames = 0
                    kws_buf.clear()
                    kws_active_frames = 0
                    if use_silero:
                        silero.reset()
                    if await self._send_op(
                        "voice.wake",
                        {"wake_word": "followup", "confidence": 1.0},
                    ):
                        active_capture = followup_capture
                        active_capture.reset()
                        capturing = True
                        logger.info("Opened 2.5s follow-up listening window.")
                    continue

                speech_now: bool | None = silero.is_speech(raw) if use_silero else None

                if capturing:
                    done, wav_bytes, duration_ms = active_capture.feed(
                        raw,
                        is_speech_override=speech_now,
                    )
                    if done:
                        capturing = False
                        partial_frame_tick = 0
                        last_partial_len = 0
                        if spotter is not None and stream is not None:
                            spotter.reset_stream(stream)
                        if use_silero:
                            silero.reset()
                        kws_buf.clear()
                        kws_active_frames = 0
                        if wav_bytes is not None:
                            self._awaiting_followup = True
                            b64 = base64.b64encode(wav_bytes).decode("ascii")
                            await self._send_op(
                                "voice.speech_end",
                                {"audio_wav_b64": b64, "duration_ms": duration_ms},
                            )
                        else:
                            self._awaiting_followup = False
                            await self._send_op("chat.cancel", {})
                    else:
                        partial_frame_tick += 1
                        if (
                            partial_frame_tick >= 28
                            and (partial_task is None or partial_task.done())
                        ):
                            partial_frame_tick = 0
                            snap = active_capture.snapshot_wav()
                            if snap is not None and len(snap) > last_partial_len + 9_600:
                                last_partial_len = len(snap)
                                snap_b64 = base64.b64encode(snap).decode("ascii")
                                partial_task = asyncio.create_task(
                                    self._send_op(
                                        "voice.speech_partial",
                                        {"audio_wav_b64": snap_b64},
                                    )
                                )
                    continue

                # Personal 3-sample voiceprint mode (preferred when enrolled!)
                if voiceprint.is_ready():
                    is_sp = bool(speech_now) if speech_now is not None else (frame_rms(raw) >= 0.02)
                    if is_sp:
                        vp_in_speech = True
                        vp_quiet_frames = 0
                        if len(vp_speech_buf) < SAMPLE_RATE * 2 * 2:  # cap at 2.0s
                            vp_speech_buf.extend(raw)
                    elif vp_in_speech:
                        vp_quiet_frames += 1
                        vp_speech_buf.extend(raw)
                        if vp_quiet_frames >= 8:  # ~256ms pause ends wake candidate
                            candidate_pcm = bytes(vp_speech_buf)
                            vp_speech_buf.clear()
                            vp_in_speech = False
                            vp_quiet_frames = 0
                            if len(candidate_pcm) >= SAMPLE_RATE * 2 * 0.35:
                                matched, conf = voiceprint.match(candidate_pcm)
                                if matched:
                                    logger.info(
                                        "Personal voiceprint wake matched (conf=%.2f)",
                                        conf,
                                    )
                                    if await self._send_op(
                                        "voice.wake",
                                        {"wake_word": "hey_champo", "confidence": round(conf, 3)},
                                    ):
                                        active_capture = capture
                                        active_capture.reset()
                                        capturing = True
                    continue

                # Neural Silero VAD gate (or RMS fallback): skip ONNX KWS during room/fan noise
                is_active_sound = (
                    speech_now
                    if speech_now is not None
                    else (frame_rms(raw) >= max(0.008, self._vad_threshold * 0.6))
                )
                if is_active_sound:
                    kws_active_frames = 35
                elif kws_active_frames > 0:
                    kws_active_frames -= 1
                else:
                    kws_buf.clear()
                    continue

                # Batch into 160ms (5 frames) chunks to keep CPU ultra-low
                kws_buf.extend(raw)
                if len(kws_buf) < FRAME_BYTES * 5:
                    continue
                chunk_bytes = bytes(kws_buf)
                kws_buf.clear()

                if spotter is None or stream is None:
                    spotter = await asyncio.to_thread(self._build_spotter)
                    stream = spotter.create_stream()

                samples = np.frombuffer(chunk_bytes, dtype="<i2").astype(np.float32) / 32768.0
                stream.accept_waveform(SAMPLE_RATE, samples)
                while spotter.is_ready(stream):
                    spotter.decode_stream(stream)
                hit = spotter.get_result(stream)
                if hit:
                    logger.info("Wake word detected: %s", hit)
                    spotter.reset_stream(stream)
                    kws_buf.clear()
                    kws_active_frames = 0
                    if await self._send_op(
                        "voice.wake",
                        {"wake_word": "hey_champo", "confidence": 1.0},
                    ):
                        active_capture = capture
                        active_capture.reset()
                        capturing = True
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self._stop_event.set)

        ipc_task = asyncio.create_task(self._ipc_loop())
        audio_task = asyncio.create_task(self._audio_loop())
        try:
            await self._stop_event.wait()
        finally:
            for t in (audio_task, ipc_task):
                t.cancel()
            await asyncio.gather(audio_task, ipc_task, return_exceptions=True)


async def run_enrollment_wizard(audio_target: str = "auto_internal") -> None:
    """Interactive 5-sample 'Hey Google'-style CLI enrollment for 'Hey Champo'."""
    matcher = VoiceprintMatcher()
    target: str | None = None
    if audio_target == "auto_internal":
        target = await resolve_internal_mic_source()
    elif audio_target != "default":
        target = audio_target

    total = MAX_ENROLLMENT_SAMPLES
    print(f"\nCHAMPO Voice Enrollment ({total} samples of 'Hey Champo')")
    print(f"Microphone: {target or 'system default'}\n")
    for idx in range(1, total + 1):
        await asyncio.to_thread(
            input,
            f"Press Enter, then say 'Hey Champo' ({idx}/{total})... ",
        )
        cmd = ["pw-record"]
        if target:
            cmd.extend(["--target", target])
        cmd.extend(["--raw", "--format", "s16", "--rate", str(SAMPLE_RATE), "--channels", "1", "-"])
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        buf = bytearray()
        try:
            assert proc.stdout is not None
            # Record ~2.2 seconds
            for _ in range(70):
                try:
                    chunk = await asyncio.wait_for(
                        proc.stdout.readexactly(FRAME_BYTES),
                        timeout=1.0,
                    )
                    buf.extend(chunk)
                except Exception:
                    break
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
        wav = pcm16_to_wav(bytes(buf), sample_rate=SAMPLE_RATE, channels=1)
        st = matcher.save_sample(idx, wav)
        print(f"  Saved sample {idx}/{total} (enrolled={st['enrolled_count']}/{total})")

    print("\nEnrollment complete! Personal 'Hey Champo' voiceprint is now active.")


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(prog="champo-wake", description="CHAMPO 'Hey Champo' listener")
    parser.add_argument("--socket", type=Path, default=None)
    parser.add_argument("--phrase", action="append", default=None)
    parser.add_argument("--vad-threshold", type=float, default=0.015)
    parser.add_argument("--enroll", action="store_true", help=f"Record {MAX_ENROLLMENT_SAMPLES} samples of 'Hey Champo'")
    args = parser.parse_args(argv)

    cfg = ChampoConfig.load()
    if args.enroll:
        asyncio.run(run_enrollment_wizard(audio_target=cfg.audio_input_target))
        return

    daemon = WakeDaemon(
        socket_path=args.socket if args.socket is not None else cfg.socket_path,
        phrases=args.phrase,
        audio_target=cfg.audio_input_target,
        vad_threshold=args.vad_threshold,
    )
    asyncio.run(daemon.run())


if __name__ == "__main__":
    main()
