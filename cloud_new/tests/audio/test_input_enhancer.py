from __future__ import annotations

import asyncio
import audioop
import math
import os
import shutil
import unittest
from unittest.mock import patch

from cloud_new.audio import (
    BypassInputAudioEnhancer,
    FfmpegInputAudioEnhancer,
    InputEnhancerConfig,
    create_input_audio_enhancer,
)


class InputEnhancerTests(unittest.IsolatedAsyncioTestCase):
    async def test_factory_defaults_to_ffmpeg_and_can_be_disabled(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PIXEL_SOUL_INPUT_ENHANCER_PROVIDER", None)
            enabled = create_input_audio_enhancer(AudioConfig())
        try:
            self.assertIsInstance(enabled, FfmpegInputAudioEnhancer)
        finally:
            await enabled.close()

        with patch.dict(os.environ, {"PIXEL_SOUL_INPUT_ENHANCER_PROVIDER": "off"}):
            disabled = create_input_audio_enhancer(AudioConfig())
        try:
            self.assertIsInstance(disabled, BypassInputAudioEnhancer)
        finally:
            await disabled.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for input enhancer tests")
    async def test_ffmpeg_enhancer_outputs_pcm_s16le(self) -> None:
        enhancer = FfmpegInputAudioEnhancer(InputEnhancerConfig(provider="ffmpeg"))
        try:
            result = await enhancer.accept_audio(sine_pcm(amplitude=600, duration_ms=1000))
        finally:
            await enhancer.close()

        self.assertGreater(len(result.pcm), 0)
        self.assertEqual(len(result.pcm) % 2, 0)
        self.assertIsNone(result.metrics.bypass_reason)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for input enhancer tests")
    async def test_low_volume_pcm_rms_increases(self) -> None:
        raw = sine_pcm(amplitude=500, duration_ms=1000)
        enhancer = FfmpegInputAudioEnhancer(InputEnhancerConfig(provider="ffmpeg"))
        try:
            result = await enhancer.accept_audio(raw)
        finally:
            await enhancer.close()

        self.assertGreater(audioop.rms(result.pcm, 2), audioop.rms(raw, 2))
        self.assertGreater(result.metrics.gain_db, 1.0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for input enhancer tests")
    async def test_high_peak_pcm_is_limited_below_minus_3_dbfs(self) -> None:
        enhancer = FfmpegInputAudioEnhancer(InputEnhancerConfig(provider="ffmpeg"))
        try:
            result = await enhancer.accept_audio(sine_pcm(amplitude=32000, duration_ms=1000))
        finally:
            await enhancer.close()

        self.assertLessEqual(audioop.max(result.pcm, 2), 23200)
        self.assertEqual(result.metrics.clip_count, 0)

    async def test_missing_ffmpeg_bypasses_original_pcm(self) -> None:
        raw = sine_pcm(amplitude=500, duration_ms=250)
        enhancer = FfmpegInputAudioEnhancer(
            InputEnhancerConfig(provider="ffmpeg", ffmpeg_path="ffmpeg-not-installed-for-pixel-soul-tests")
        )
        try:
            with self.assertLogs("cloud_new.audio.input_enhancer", level="WARNING") as logs:
                result = await enhancer.accept_audio(raw)
        finally:
            await enhancer.close()

        self.assertEqual(result.pcm, raw)
        self.assertEqual(result.metrics.bypass_reason, "ffmpeg_failed")
        self.assertTrue(any("input enhancer failed; bypassing raw PCM" in message for message in logs.output))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for input enhancer tests")
    async def test_close_exits_ffmpeg_subprocess(self) -> None:
        enhancer = FfmpegInputAudioEnhancer(InputEnhancerConfig(provider="ffmpeg"))
        result = await enhancer.accept_audio(sine_pcm(amplitude=500, duration_ms=1000))
        self.assertGreater(len(result.pcm), 0)

        process = enhancer._process  # type: ignore[attr-defined]
        self.assertIsNotNone(process)
        await enhancer.close()

        assert process is not None
        await asyncio.wait_for(process.wait(), timeout=1.0)
        self.assertIsNotNone(process.returncode)


def sine_pcm(*, amplitude: int, duration_ms: int, sample_rate: int = 16000, hz: float = 440.0) -> bytes:
    frames = int(sample_rate * duration_ms / 1000)
    samples = []
    for index in range(frames):
        value = int(amplitude * math.sin(2.0 * math.pi * hz * index / sample_rate))
        samples.append(value.to_bytes(2, "little", signed=True))
    return b"".join(samples)


class AudioConfig:
    format = "pcm_s16le"
    sample_rate = 16000
    channels = 1
    bits_per_sample = 16
