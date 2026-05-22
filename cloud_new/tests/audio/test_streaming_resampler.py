from __future__ import annotations

import math
import shutil
import subprocess
import unittest
from collections.abc import AsyncIterator

from cloud_new.audio import StreamingPcmResampler
from cloud_new.clients.tts_client import TTS_PROVIDER_ERROR, TtsProviderError


class StreamingPcmResamplerTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for streaming resampler tests")
    async def test_streaming_resampler_matches_single_ffmpeg_pass_across_chunks(self) -> None:
        pcm = sine_pcm(sample_rate=32000, seconds=0.4)
        chunks = split_bytes(pcm, [682, 1730, 318, 4000, 126])

        resampler = StreamingPcmResampler(source_sample_rate=32000, target_sample_rate=16000)
        streamed = [chunk async for chunk in resampler.resample(aiter_bytes(chunks))]
        joined = b"".join(chunk.bytes_data for chunk in streamed)

        self.assertEqual(joined, ffmpeg_resample_once(pcm, source_rate=32000, target_rate=16000))
        self.assertGreater(len(streamed), 0)
        self.assertEqual(streamed[0].format, "pcm_s16le")
        self.assertEqual(streamed[0].sample_rate, 16000)
        self.assertEqual(streamed[0].channels, 1)
        self.assertEqual(streamed[0].bit_depth, 16)

    async def test_streaming_resampler_fails_clearly_when_ffmpeg_is_missing(self) -> None:
        with self.assertRaises(TtsProviderError) as caught:
            resampler = StreamingPcmResampler(
                source_sample_rate=32000,
                target_sample_rate=16000,
                ffmpeg_path="ffmpeg-not-installed-for-pixel-soul-tests",
            )
            [chunk async for chunk in resampler.resample(aiter_bytes([b"\x00\x00" * 320]))]

        self.assertEqual(caught.exception.code, TTS_PROVIDER_ERROR)
        self.assertIn("ffmpeg is required", caught.exception.message)
        self.assertIn("libsoxr", caught.exception.message)


async def aiter_bytes(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def sine_pcm(*, sample_rate: int, seconds: float) -> bytes:
    samples = int(sample_rate * seconds)
    pcm = bytearray()
    for index in range(samples):
        value = int(math.sin(2 * math.pi * 440 * index / sample_rate) * 12000)
        pcm.extend(value.to_bytes(2, "little", signed=True))
    return bytes(pcm)


def split_bytes(data: bytes, sizes: list[int]) -> list[bytes]:
    chunks: list[bytes] = []
    offset = 0
    size_index = 0
    while offset < len(data):
        size = sizes[size_index % len(sizes)]
        if size % 2:
            size += 1
        chunks.append(data[offset : offset + size])
        offset += size
        size_index += 1
    return chunks


def ffmpeg_resample_once(pcm: bytes, *, source_rate: int, target_rate: int) -> bytes:
    completed = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(source_rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-af",
            f"aresample={target_rate}:resampler=soxr",
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ar",
            str(target_rate),
            "-ac",
            "1",
            "pipe:1",
        ],
        input=pcm,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return completed.stdout


if __name__ == "__main__":
    unittest.main()
