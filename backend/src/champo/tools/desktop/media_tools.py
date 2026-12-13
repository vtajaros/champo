"""Tier-2 media conversion tool using curated ffmpeg presets strictly inside $HOME."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from champo.core.models import PermissionTier, ToolResult
from champo.tools.base import BaseTool
from champo.tools.desktop.runner import (
    CommandRunner,
    resolve_home_path,
    run_exec,
    truncate_output,
)

MediaPreset = Literal[
    "extract_audio_mp3",
    "extract_audio_wav",
    "compress_mp4",
    "to_gif",
    "to_webp",
]

_FFMPEG_TIMEOUT_SEC = 60.0

_PRESET_ARGS: dict[MediaPreset, tuple[str, ...]] = {
    "extract_audio_mp3": ("-vn", "-codec:a", "libmp3lame", "-q:a", "2"),
    "extract_audio_wav": ("-vn", "-codec:a", "pcm_s16le"),
    "compress_mp4": (
        "-c:v",
        "libx264",
        "-crf",
        "26",
        "-preset",
        "medium",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
    ),
    "to_gif": ("-vf", "fps=12,scale=480:-1:flags=lanczos", "-loop", "0"),
    "to_webp": ("-c:v", "libwebp", "-lossless", "0", "-q:v", "75", "-loop", "0"),
}


class ConvertMediaArgs(BaseModel):
    """Arguments for convert_media."""

    model_config = ConfigDict(extra="forbid")

    input_path: str = Field(
        min_length=1,
        max_length=512,
        description="Input media file path inside $HOME.",
    )
    output_path: str = Field(
        min_length=1,
        max_length=512,
        description="Output file path inside $HOME (will never overwrite existing files).",
    )
    preset: MediaPreset = Field(
        description=(
            "Curated conversion preset: extract_audio_mp3, extract_audio_wav, "
            "compress_mp4, to_gif, or to_webp."
        ),
    )


class ConvertMediaTool(BaseTool):
    """Convert media files inside $HOME using safe, curated ffmpeg presets (Tier-2)."""

    name = "convert_media"
    description = (
        "Convert an audio/video file inside $HOME using a curated ffmpeg preset "
        "(never overwrites existing files)."
    )
    tier = PermissionTier.DESTRUCTIVE
    args_model = ConvertMediaArgs
    required_binaries = ("ffmpeg",)

    def __init__(
        self,
        *,
        runner: CommandRunner = run_exec,
        home: Path | None = None,
    ) -> None:
        self._runner = runner
        self._home = home

    async def execute(self, args: BaseModel) -> ToolResult:
        parsed = (
            args if isinstance(args, ConvertMediaArgs) else ConvertMediaArgs.model_validate(args)
        )
        try:
            resolved_input = resolve_home_path(parsed.input_path, home=self._home)
            resolved_output = resolve_home_path(parsed.output_path, home=self._home)
        except ValueError as exc:
            return ToolResult(call_id="", name=self.name, ok=False, content=str(exc))

        if not resolved_input.is_file():
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Input file does not exist: {resolved_input}",
            )
        if resolved_input == resolved_output:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="Output path must be different from input path.",
            )

        preset_args = _PRESET_ARGS[parsed.preset]
        argv: tuple[str, ...] = (
            "ffmpeg",
            "-n",
            "-i",
            str(resolved_input),
            *preset_args,
            str(resolved_output),
        )

        try:
            res = await self._runner(argv, None, _FFMPEG_TIMEOUT_SEC)
        except TimeoutError:
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content="ffmpeg timed out after 60 seconds.",
            )

        if res.returncode != 0:
            err = truncate_output(res.stderr.strip() or f"exit code {res.returncode}", 1000)
            return ToolResult(
                call_id="",
                name=self.name,
                ok=False,
                content=f"Media conversion failed: {err}",
            )

        return ToolResult(
            call_id="",
            name=self.name,
            ok=True,
            content=f"Converted {resolved_input.name} -> {resolved_output} ({parsed.preset}).",
            metadata={"output_path": str(resolved_output), "preset": parsed.preset},
        )
