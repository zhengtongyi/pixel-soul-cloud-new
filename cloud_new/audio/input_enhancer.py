from __future__ import annotations

import asyncio
import audioop
import logging
import math
import os
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


_LOG = logging.getLogger(__name__)

_DEFAULT_FILTER = "speechnorm=e=6.0:c=2.0:r=0.0005:f=0.0005:t=0.005,alimiter=limit=0.707:level=0"
_DEFAULT_PROVIDER = "ffmpeg"


@dataclass(frozen=True)
class InputEnhanceMetrics:
    raw_rms_dbfs: float
    processed_rms_dbfs: float
    raw_peak_dbfs: float
    processed_peak_dbfs: float
    gain_db: float
    clip_count: int
    bypass_reason: str | None = None


@dataclass(frozen=True)
class InputEnhanceResult:
    pcm: bytes
    metrics: InputEnhanceMetrics


@dataclass(frozen=True)
class InputEnhancerConfig:
    provider: str = _DEFAULT_PROVIDER
    audio_format: str = "pcm_s16le"
    sample_rate: int = 16000
    channels: int = 1
    bits_per_sample: int = 16
    filter_chain: str = _DEFAULT_FILTER
    enable_afftdn: bool = False
    ffmpeg_path: str = "ffmpeg"
    min_buffer_ms: int = 200
    read_timeout_s: float = 1.0
    read_idle_timeout_s: float = 0.02
    dump_dir: str | None = None


class InputAudioEnhancer(Protocol):
    async def accept_audio(self, pcm: bytes) -> InputEnhanceResult: ...

    async def close(self) -> None: ...


class BypassInputAudioEnhancer:
    def __init__(self, *, reason: str | None = None) -> None:
        self.reason = reason

    async def accept_audio(self, pcm: bytes) -> InputEnhanceResult:
        return InputEnhanceResult(pcm=pcm, metrics=_metrics(pcm, pcm, bypass_reason=self.reason))

    async def close(self) -> None:
        return None


class FfmpegInputAudioEnhancer:
    """Streaming input PCM enhancer backed by one long-lived FFmpeg process."""

    def __init__(self, config: InputEnhancerConfig) -> None:
        self.config = config
        self._process: asyncio.subprocess.Process | None = None
        self._input_buffer = bytearray()
        self._failed_reason: str | None = None
        self._dump_raw = None
        self._dump_processed = None
        self._min_buffer_bytes = _bytes_for_ms(
            sample_rate=config.sample_rate,
            channels=config.channels,
            bits_per_sample=config.bits_per_sample,
            duration_ms=config.min_buffer_ms,
        )
        self._unsupported_reason = _unsupported_reason(config)
        self._dump_base = _dump_base(config.dump_dir)

    async def accept_audio(self, pcm: bytes) -> InputEnhanceResult:
        if self._unsupported_reason is not None:
            return InputEnhanceResult(pcm=pcm, metrics=_metrics(pcm, pcm, bypass_reason=self._unsupported_reason))
        if self._failed_reason is not None:
            return InputEnhanceResult(pcm=pcm, metrics=_metrics(pcm, pcm, bypass_reason=self._failed_reason))
        if not pcm:
            return InputEnhanceResult(pcm=pcm, metrics=_metrics(pcm, pcm, bypass_reason="empty"))

        self._dump("raw", pcm)
        self._input_buffer.extend(pcm)
        if len(self._input_buffer) < self._min_buffer_bytes:
            return InputEnhanceResult(pcm=b"", metrics=_metrics(bytes(self._input_buffer), b"", bypass_reason="buffering"))

        payload = bytes(self._input_buffer)
        self._input_buffer.clear()
        try:
            await self._ensure_process()
            assert self._process is not None and self._process.stdin is not None
            self._process.stdin.write(payload)
            await self._process.stdin.drain()
            processed = await self._read_available(expected_bytes=len(payload))
        except Exception as exc:
            self._failed_reason = "ffmpeg_failed"
            _LOG.warning("input enhancer failed; bypassing raw PCM: %s", exc)
            await self.close()
            return InputEnhanceResult(pcm=payload, metrics=_metrics(payload, payload, bypass_reason=self._failed_reason))

        if not processed:
            return InputEnhanceResult(pcm=b"", metrics=_metrics(payload, b"", bypass_reason="ffmpeg_buffering"))
        self._dump("processed", processed)
        return InputEnhanceResult(pcm=processed, metrics=_metrics(payload, processed))

    async def close(self) -> None:
        process = self._process
        self._process = None
        if process is not None:
            with suppress(Exception):
                if process.stdin is not None:
                    process.stdin.close()
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
        for handle in (self._dump_raw, self._dump_processed):
            if handle is not None:
                handle.close()
        self._dump_raw = None
        self._dump_processed = None

    async def _ensure_process(self) -> None:
        if self._process is not None and self._process.returncode is None:
            return
        ffmpeg = shutil.which(self.config.ffmpeg_path)
        if not ffmpeg:
            raise FileNotFoundError(f"ffmpeg not found: {self.config.ffmpeg_path}")
        filter_chain = self._filter_chain()
        self._process = await asyncio.create_subprocess_exec(
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(self.config.sample_rate),
            "-ac",
            str(self.config.channels),
            "-i",
            "pipe:0",
            "-af",
            filter_chain,
            "-f",
            "s16le",
            "-ar",
            str(self.config.sample_rate),
            "-ac",
            str(self.config.channels),
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def _read_available(self, *, expected_bytes: int) -> bytes:
        assert self._process is not None and self._process.stdout is not None
        chunks: list[bytes] = []
        remaining = max(1, expected_bytes)
        timeout = self.config.read_timeout_s
        while remaining > 0:
            try:
                chunk = await asyncio.wait_for(
                    self._process.stdout.read(min(4096, remaining)),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            timeout = self.config.read_idle_timeout_s
        return b"".join(chunks)

    def _filter_chain(self) -> str:
        base_filter = self.config.filter_chain.strip() or _DEFAULT_FILTER
        if self.config.enable_afftdn:
            return f"afftdn=nr=8:nf=-45,{base_filter}"
        return base_filter

    def _dump(self, kind: str, pcm: bytes) -> None:
        if self._dump_base is None:
            return
        handle_attr = "_dump_raw" if kind == "raw" else "_dump_processed"
        handle = getattr(self, handle_attr)
        if handle is None:
            path = self._dump_base.with_name(f"{self._dump_base.name}_{kind}.pcm")
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("ab")
            setattr(self, handle_attr, handle)
        handle.write(pcm)
        handle.flush()


def create_input_audio_enhancer(config: object) -> InputAudioEnhancer:
    enhancer_config = InputEnhancerConfig(
        provider=os.environ.get("PIXEL_SOUL_INPUT_ENHANCER_PROVIDER", _DEFAULT_PROVIDER).strip().lower(),
        audio_format=str(getattr(config, "format", "pcm_s16le")),
        sample_rate=int(getattr(config, "sample_rate")),
        channels=int(getattr(config, "channels")),
        bits_per_sample=int(getattr(config, "bits_per_sample")),
        filter_chain=os.environ.get("PIXEL_SOUL_INPUT_ENHANCER_FILTER", _DEFAULT_FILTER),
        enable_afftdn=_env_enabled("PIXEL_SOUL_INPUT_ENHANCER_ENABLE_AFFTDN"),
        dump_dir=os.environ.get("PIXEL_SOUL_INPUT_ENHANCER_DUMP_DIR") or None,
    )
    if enhancer_config.provider in {"", "off", "none", "false", "0"}:
        return BypassInputAudioEnhancer(reason="disabled")
    if enhancer_config.provider != "ffmpeg":
        return BypassInputAudioEnhancer(reason=f"unsupported_provider:{enhancer_config.provider}")
    return FfmpegInputAudioEnhancer(enhancer_config)


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _unsupported_reason(config: InputEnhancerConfig) -> str | None:
    if config.audio_format != "pcm_s16le":
        return "unsupported_format"
    if config.channels != 1:
        return "unsupported_channels"
    if config.bits_per_sample != 16:
        return "unsupported_bits"
    if config.sample_rate <= 0:
        return "unsupported_sample_rate"
    return None


def _metrics(raw: bytes, processed: bytes, *, bypass_reason: str | None = None) -> InputEnhanceMetrics:
    raw_rms_dbfs = _rms_dbfs(raw)
    processed_rms_dbfs = _rms_dbfs(processed)
    return InputEnhanceMetrics(
        raw_rms_dbfs=raw_rms_dbfs,
        processed_rms_dbfs=processed_rms_dbfs,
        raw_peak_dbfs=_peak_dbfs(raw),
        processed_peak_dbfs=_peak_dbfs(processed),
        gain_db=_gain_db(raw_rms_dbfs, processed_rms_dbfs),
        clip_count=_clip_count(processed),
        bypass_reason=bypass_reason,
    )


def _rms_dbfs(pcm: bytes) -> float:
    if len(pcm) < 2:
        return -120.0
    rms = audioop.rms(pcm[: len(pcm) - (len(pcm) % 2)], 2)
    if rms <= 0:
        return -120.0
    return 20.0 * math.log10(rms / 32768.0)


def _peak_dbfs(pcm: bytes) -> float:
    if len(pcm) < 2:
        return -120.0
    peak = audioop.max(pcm[: len(pcm) - (len(pcm) % 2)], 2)
    if peak <= 0:
        return -120.0
    return 20.0 * math.log10(peak / 32768.0)


def _gain_db(raw_rms_dbfs: float, processed_rms_dbfs: float) -> float:
    if raw_rms_dbfs <= -119.0 or processed_rms_dbfs <= -119.0:
        return 0.0
    return processed_rms_dbfs - raw_rms_dbfs


def _clip_count(pcm: bytes) -> int:
    if len(pcm) < 2:
        return 0
    clipped = 0
    data = pcm[: len(pcm) - (len(pcm) % 2)]
    for index in range(0, len(data), 2):
        sample = int.from_bytes(data[index : index + 2], "little", signed=True)
        if sample <= -32768 or sample >= 32767:
            clipped += 1
    return clipped


def _bytes_for_ms(*, sample_rate: int, channels: int, bits_per_sample: int, duration_ms: int) -> int:
    frame_bytes = max(1, channels * max(1, bits_per_sample // 8))
    target = int(max(1, sample_rate) * frame_bytes * max(1, duration_ms) / 1000)
    return max(frame_bytes, target - (target % frame_bytes))


def _dump_base(dump_dir: str | None) -> Path | None:
    if not dump_dir:
        return None
    return Path(dump_dir) / f"input_enhancer_{int(time.time() * 1000)}"
