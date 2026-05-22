from __future__ import annotations

import asyncio
import contextlib
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass

from cloud_new.clients.tts_client.errors import TTS_INVALID_CONFIG, TTS_OUTPUT_EMPTY, TTS_PROVIDER_ERROR, TtsInputError, TtsProviderError

from .audio_normalizer import NormalizedAudio


@dataclass(frozen=True)
class StreamingPcmResampler:
    """用单个 FFmpeg 进程连续处理一句话内的 raw PCM chunk，避免 chunk 边界失真。"""

    source_sample_rate: int = 32000
    target_sample_rate: int = 16000
    source_channels: int = 1
    target_channels: int = 1
    gain_db: int = 0
    read_size: int = 4096
    ffmpeg_path: str = "ffmpeg"

    async def resample(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[NormalizedAudio]:
        self._validate()
        ffmpeg = _resolve_ffmpeg(self.ffmpeg_path)
        process = await asyncio.create_subprocess_exec(
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(self.source_sample_rate),
            "-ac",
            str(self.source_channels),
            "-i",
            "pipe:0",
            "-af",
            self._audio_filter(),
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ar",
            str(self.target_sample_rate),
            "-ac",
            str(self.target_channels),
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None

        writer = asyncio.create_task(self._write_input(process.stdin, chunks))
        stderr_reader = asyncio.create_task(process.stderr.read())
        produced = 0
        try:
            while True:
                data = await process.stdout.read(self.read_size)
                if not data:
                    break
                produced += len(data)
                yield NormalizedAudio(
                    bytes_data=data,
                    format="pcm_s16le",
                    sample_rate=self.target_sample_rate,
                    channels=self.target_channels,
                    bit_depth=16,
                    source_format="pcm_s16le",
                    source_sample_rate=self.source_sample_rate,
                    source_channels=self.source_channels,
                    source_bit_depth=16,
                )

            await writer
            returncode = await process.wait()
            stderr = (await stderr_reader).decode("utf-8", errors="replace").strip()
            if returncode != 0:
                raise TtsProviderError(TTS_PROVIDER_ERROR, f"ffmpeg libsoxr streaming resample failed: {stderr}")
            if produced == 0:
                raise TtsProviderError(TTS_OUTPUT_EMPTY, "ffmpeg produced empty streaming PCM audio")
        finally:
            if not writer.done():
                writer.cancel()
            if not stderr_reader.done():
                stderr_reader.cancel()
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=1)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()

    async def _write_input(self, stdin: asyncio.StreamWriter, chunks: AsyncIterator[bytes]) -> None:
        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                if len(chunk) % 2 != 0:
                    raise TtsInputError(TTS_INVALID_CONFIG, "PCM s16le streaming chunk byte length must be even")
                stdin.write(chunk)
                await stdin.drain()
        finally:
            stdin.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await stdin.wait_closed()

    def _validate(self) -> None:
        if self.source_sample_rate <= 0 or self.target_sample_rate <= 0:
            raise TtsInputError(TTS_INVALID_CONFIG, "streaming resampler sample rates must be positive")
        if self.source_channels != 1 or self.target_channels != 1:
            raise TtsInputError(TTS_INVALID_CONFIG, "streaming resampler only supports mono PCM")
        if type(self.gain_db) is not int or self.gain_db < -24 or self.gain_db > 24:
            raise TtsInputError(TTS_INVALID_CONFIG, "gain_db must be an integer from -24 to 24")
        if self.read_size <= 0:
            raise TtsInputError(TTS_INVALID_CONFIG, "streaming resampler read_size must be positive")

    def _audio_filter(self) -> str:
        filters = [f"aresample={self.target_sample_rate}:resampler=soxr"]
        if self.gain_db > 0:
            filters.insert(0, f"volume={self.gain_db}dB")
            filters.append("alimiter=limit=0.98")
        elif self.gain_db < 0:
            filters.insert(0, f"volume={self.gain_db}dB")
        return ",".join(filters)


def _resolve_ffmpeg(ffmpeg_path: str) -> str:
    resolved = shutil.which(ffmpeg_path)
    if resolved:
        return resolved
    raise TtsProviderError(
        TTS_PROVIDER_ERROR,
        "ffmpeg is required for streaming PCM resampling; install ffmpeg built with libsoxr support",
    )
