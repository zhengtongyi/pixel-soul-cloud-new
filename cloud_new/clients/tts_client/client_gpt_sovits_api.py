from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import error, request

from .errors import (
    TTS_CLIENT_CLOSED,
    TTS_INVALID_CONFIG,
    TTS_PROVIDER_BUSY,
    TTS_PROVIDER_ERROR,
    TtsInputError,
    TtsProviderError,
)
from .time_utils import now_ms
from .types import TtsAudioRef, TtsOutputConfig, TtsProviderInfo, TtsRequest, TtsResult, TtsTiming
from .validation import validate_audio_ref, validate_tts_request


_LOG = logging.getLogger(__name__)
_STREAM_READ_SIZE = 65536
_WARMUP_TEXT = "1"


@dataclass(frozen=True)
class GptSovitsVoicePreset:
    voice_id: str
    refer_wav_path: str
    prompt_text: str
    prompt_language: str = "zh"


@dataclass(frozen=True)
class GptSovitsApiTtsConfig:
    base_url: str = "http://127.0.0.1:9880"
    gpt_path: str = "GPT_SoVITS/pretrained_models/s1v3.ckpt"
    sovits_path: str = "GPT_SoVITS/pretrained_models/v2Pro/s2Gv2ProPlus.pth"
    model_version: str = "v2ProPlus"
    default_voice_id: str | None = None
    default_text_language: str = "zh"
    top_k: int = 15
    top_p: float = 1.0
    temperature: float = 1.0
    speed: float = 1.0
    cut_punc: str = ""
    sample_steps: int = 32
    if_sr: bool = False
    default_format: str = "wav"
    max_text_chars: int | None = 200
    max_queue_size: int = 1
    timeout_s: float = 240.0
    warmup_interval_s: float = 10.0
    warmup_text: str = _WARMUP_TEXT
    voices: dict[str, GptSovitsVoicePreset] = field(default_factory=dict)


@dataclass
class _TtsJob:
    request: TtsRequest
    future: asyncio.Future[TtsResult]
    enqueued_at_ms: int


@dataclass(frozen=True)
class _StopJob:
    pass


class GptSovitsApiTtsClient:
    provider = "gpt_sovits_api"

    def __init__(self, config: GptSovitsApiTtsConfig | None = None) -> None:
        self.config = config or GptSovitsApiTtsConfig()
        self._validate_config()
        self._queue: asyncio.Queue[_TtsJob | _StopJob] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._warmup_task: asyncio.Task[None] | None = None
        self._closing = False
        self._request_lock = asyncio.Lock()
        self._request_in_progress = False
        self._activity_seen_since_last_tick = False

    async def synthesize(self, request_obj: TtsRequest) -> TtsResult:
        if self._closing:
            raise TtsProviderError(
                TTS_CLIENT_CLOSED,
                "gpt_sovits_api TTS client is closing",
                provider=self.provider,
            )

        validate_tts_request(request_obj, provider=self.provider, max_text_chars=self.config.max_text_chars)
        self._ensure_worker()
        self._mark_real_request_started()

        loop = asyncio.get_running_loop()
        future: asyncio.Future[TtsResult] = loop.create_future()
        job = _TtsJob(request=request_obj, future=future, enqueued_at_ms=now_ms())

        assert self._queue is not None
        try:
            try:
                self._queue.put_nowait(job)
            except asyncio.QueueFull as exc:
                raise TtsProviderError(
                    TTS_PROVIDER_BUSY,
                    "gpt_sovits_api TTS queue is full",
                    provider=self.provider,
                ) from exc
            return await future
        except asyncio.CancelledError:
            future.cancel()
            raise
        finally:
            self._mark_real_request_finished()

    async def stream_synthesize(self, request_obj: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        if self._closing:
            raise TtsProviderError(
                TTS_CLIENT_CLOSED,
                "gpt_sovits_api TTS client is closing",
                provider=self.provider,
            )

        validate_tts_request(request_obj, provider=self.provider, max_text_chars=self.config.max_text_chars)
        if request_obj.output.mode != "bytes":
            raise TtsInputError(TTS_INVALID_CONFIG, "stream_synthesize only supports bytes output", provider=self.provider)

        _voice_id, preset = self._select_voice_preset(request_obj)
        payload = self._build_streaming_payload(request_obj, preset)
        self._mark_real_request_started()

        # 一个句子只占用一个 provider 请求；上层可边收 raw PCM 边做连续重采样。
        async with self._request_lock:
            try:
                async for chunk in self._stream_audio_refs(payload):
                    yield chunk
            finally:
                self._mark_real_request_finished()

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        self._closing = True
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._warmup_task
        if self._queue is None or self._worker_task is None:
            return
        if self._worker_task.done():
            return

        try:
            if drain:
                await asyncio.wait_for(self._queue.join(), timeout=timeout_s)
            else:
                self._fail_pending_jobs()
            await self._queue.put(_StopJob())
            await asyncio.wait_for(self._worker_task, timeout=timeout_s)
        except asyncio.TimeoutError:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            raise

    def start_background_tasks(self) -> None:
        """在 server 进入 asyncio loop 后启动 worker 和保温任务。"""
        if self._closing:
            return
        self._ensure_worker()

    def _validate_config(self) -> None:
        if not self.config.base_url.strip():
            raise TtsInputError(TTS_INVALID_CONFIG, "gpt_sovits_api base_url must be configured", provider=self.provider)
        if not self.config.gpt_path.strip():
            raise TtsInputError(TTS_INVALID_CONFIG, "gpt_sovits_api gpt_path must be configured", provider=self.provider)
        if not self.config.sovits_path.strip():
            raise TtsInputError(TTS_INVALID_CONFIG, "gpt_sovits_api sovits_path must be configured", provider=self.provider)
        if self.config.max_queue_size < 1:
            raise TtsInputError(
                TTS_INVALID_CONFIG,
                "gpt_sovits_api max_queue_size must be >= 1",
                provider=self.provider,
            )
        if self.config.timeout_s <= 0:
            raise TtsInputError(
                TTS_INVALID_CONFIG,
                "gpt_sovits_api timeout_s must be > 0",
                provider=self.provider,
            )
        if self.config.warmup_interval_s < 0:
            raise TtsInputError(
                TTS_INVALID_CONFIG,
                "gpt_sovits_api warmup_interval_s must be >= 0",
                provider=self.provider,
            )
        if self.config.warmup_interval_s > 0 and not self.config.warmup_text.strip():
            raise TtsInputError(
                TTS_INVALID_CONFIG,
                "gpt_sovits_api warmup_text must be configured",
                provider=self.provider,
            )
        if not self.config.default_voice_id:
            raise TtsInputError(
                TTS_INVALID_CONFIG,
                "gpt_sovits_api default_voice_id must be configured",
                provider=self.provider,
            )
        if self.config.default_voice_id not in self.config.voices:
            raise TtsInputError(
                TTS_INVALID_CONFIG,
                f"default GPT-SoVITS voice preset not found: {self.config.default_voice_id}",
                provider=self.provider,
            )
        for voice_id, preset in self.config.voices.items():
            if not voice_id or voice_id != preset.voice_id:
                raise TtsInputError(
                    TTS_INVALID_CONFIG,
                    f"invalid GPT-SoVITS voice preset id: {voice_id}",
                    provider=self.provider,
                )
            if not preset.refer_wav_path.strip():
                raise TtsInputError(
                    TTS_INVALID_CONFIG,
                    f"GPT-SoVITS refer_wav_path must be configured: {voice_id}",
                    provider=self.provider,
                )
            if not preset.prompt_text.strip():
                raise TtsInputError(
                    TTS_INVALID_CONFIG,
                    f"GPT-SoVITS prompt_text must be configured: {voice_id}",
                    provider=self.provider,
                )
            if not preset.prompt_language.strip():
                raise TtsInputError(
                    TTS_INVALID_CONFIG,
                    f"GPT-SoVITS prompt_language must be configured: {voice_id}",
                    provider=self.provider,
                )

    def _mark_real_request_started(self) -> None:
        self._request_in_progress = True
        self._activity_seen_since_last_tick = True

    def _mark_real_request_finished(self) -> None:
        self._request_in_progress = False

    def _ensure_worker(self) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self.config.max_queue_size)
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop())
        if self.config.warmup_interval_s > 0 and (self._warmup_task is None or self._warmup_task.done()):
            self._warmup_task = asyncio.create_task(self._warmup_loop())

    async def _worker_loop(self) -> None:
        assert self._queue is not None
        while True:
            job = await self._queue.get()
            try:
                if isinstance(job, _StopJob):
                    break
                if job.future.cancelled():
                    continue

                async with self._request_lock:
                    result = await asyncio.to_thread(self._run_provider_job_sync, job)
                if not job.future.cancelled():
                    job.future.set_result(result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not job.future.cancelled():
                    job.future.set_exception(exc)
            finally:
                self._queue.task_done()

    async def _warmup_loop(self) -> None:
        while not self._closing:
            await asyncio.sleep(self.config.warmup_interval_s)
            if self._closing:
                return
            await self._try_warmup_once()

    async def _try_warmup_once(self) -> None:
        # 保温是低优先级后台作业：真实队列或正在执行的请求永远优先。
        if self._request_in_progress or self._request_lock.locked() or (self._queue is not None and not self._queue.empty()):
            return
        if self._activity_seen_since_last_tick:
            self._activity_seen_since_last_tick = False
            return
        async with self._request_lock:
            if self._queue is not None and not self._queue.empty():
                return
            started_at_ms = now_ms()
            try:
                bytes_len = await asyncio.to_thread(self._run_stream_warmup_sync)
            except Exception as exc:
                _LOG.warning("gpt_sovits_api warmup failed: %s", exc)
                return
            _LOG.info(
                "gpt_sovits_api streaming warmup done elapsed_ms=%s bytes_len=%s",
                now_ms() - started_at_ms,
                bytes_len,
            )

    def _run_stream_warmup_sync(self) -> int:
        request_obj = TtsRequest(
            text=self.config.warmup_text,
            output=TtsOutputConfig(mode="bytes", preferred_format="raw"),
            trace_id="gpt_sovits_warmup",
        )
        _voice_id, preset = self._select_voice_preset(request_obj)
        payload = self._build_payload(request_obj, preset)
        audio_bytes, _response_content_type = self._post_tts(payload)
        return len(audio_bytes)

    def _run_provider_job_sync(self, job: _TtsJob) -> TtsResult:
        return self._synthesize_sync(job)

    def _synthesize_sync(self, job: _TtsJob) -> TtsResult:
        request_obj = job.request
        voice_id, preset = self._select_voice_preset(request_obj)

        payload = self._build_payload(request_obj, preset)
        provider_started_at_ms = now_ms()
        audio_bytes, response_content_type = self._post_tts(payload)
        audio = self._build_audio_ref(audio_bytes, request_obj)
        validate_audio_ref(audio, provider=self.provider)
        provider_ended_at_ms = now_ms()

        return TtsResult(
            audio=audio,
            timing=TtsTiming(
                started_at_ms=job.enqueued_at_ms,
                ended_at_ms=provider_ended_at_ms,
                latency_ms=provider_ended_at_ms - job.enqueued_at_ms,
                provider_latency_ms=provider_ended_at_ms - provider_started_at_ms,
            ),
            provider_info=TtsProviderInfo(
                provider=self.provider,
                model=self.config.model_version,
                voice_id=voice_id,
                request_id=None,
                raw={
                    "trace_id": request_obj.trace_id,
                    "queue_wait_ms": provider_started_at_ms - job.enqueued_at_ms,
                    "base_url": self.config.base_url,
                    "gpt_path": self.config.gpt_path,
                    "sovits_path": self.config.sovits_path,
                    "request": payload,
                    "response_content_type": response_content_type,
                    "bytes_len": len(audio_bytes),
                },
            ),
        )

    def _build_payload(self, request_obj: TtsRequest, preset: GptSovitsVoicePreset) -> dict[str, Any]:
        preferred_format = (request_obj.output.preferred_format or self.config.default_format or "wav").strip().lower()
        media_type = "raw" if preferred_format in {"raw", "pcm", "pcm_s16le", "s16le"} else "wav"
        return {
            "text": request_obj.text.strip(),
            "text_lang": request_obj.voice.language or self.config.default_text_language,
            "ref_audio_path": _path_for_gpt_sovits_server(preset.refer_wav_path),
            "prompt_text": request_obj.voice.prompt_text or preset.prompt_text,
            "prompt_lang": preset.prompt_language,
            "top_k": self.config.top_k,
            "top_p": self.config.top_p,
            "temperature": self.config.temperature,
            "text_split_method": "cut5",
            "batch_size": 1,
            "media_type": media_type,
            "streaming_mode": False,
            "parallel_infer": True,
            "speed_factor": request_obj.voice.speed if request_obj.voice.speed is not None else self.config.speed,
            "sample_steps": self.config.sample_steps,
            "super_sampling": self.config.if_sr,
        }

    def _build_streaming_payload(self, request_obj: TtsRequest, preset: GptSovitsVoicePreset) -> dict[str, Any]:
        return {
            "text": request_obj.text.strip(),
            "text_lang": request_obj.voice.language or self.config.default_text_language,
            "ref_audio_path": _path_for_gpt_sovits_server(preset.refer_wav_path),
            "prompt_text": request_obj.voice.prompt_text or preset.prompt_text,
            "prompt_lang": preset.prompt_language,
            "text_split_method": "cut5",
            "batch_size": 1,
            "media_type": "raw",
            "streaming_mode": 3,
            "parallel_infer": False,
            "min_chunk_length": 16,
            "overlap_length": 2,
        }

    async def _stream_audio_refs(self, payload: dict[str, Any]) -> AsyncIterator[TtsAudioRef]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        stop_requested = threading.Event()

        def publish(item: bytes | Exception | None) -> None:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                return

        def worker() -> None:
            try:
                for data in self._iter_tts_stream_sync(payload, stop_requested):
                    publish(data)
            except Exception as exc:
                publish(exc)
            finally:
                publish(None)

        thread = threading.Thread(target=worker, name="gpt-sovits-tts-stream", daemon=True)
        thread.start()
        try:
            while True:
                item = await queue.get()
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                if not item:
                    continue
                yield TtsAudioRef(
                    bytes_data=item,
                    format="pcm_s16le",
                    mime_type="application/octet-stream",
                    sample_rate=32000,
                    channels=1,
                    bit_depth=16,
                )
        finally:
            stop_requested.set()
            if thread.is_alive():
                await asyncio.to_thread(thread.join, 1.0)

    def _iter_tts_stream_sync(self, payload: dict[str, Any], stop_requested: threading.Event) -> Iterator[bytes]:
        req = request.Request(
            self._tts_stream_url(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/octet-stream, audio/*, application/json"},
            method="POST",
        )
        chunks = 0
        try:
            with request.urlopen(req, timeout=self.config.timeout_s) as resp:
                content_type = resp.headers.get("Content-Type")
                if _is_json_response(content_type, b""):
                    data = resp.read()
                    raise TtsProviderError(
                        TTS_PROVIDER_ERROR,
                        f"GPT-SoVITS API returned JSON instead of audio: {_error_message(data.decode('utf-8', errors='replace'))}",
                        provider=self.provider,
                    )

                while not stop_requested.is_set():
                    read = resp.read1 if hasattr(resp, "read1") else resp.read
                    data = read(_STREAM_READ_SIZE)
                    if not data:
                        break
                    chunks += 1
                    yield data
        except error.HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            raise TtsProviderError(
                TTS_PROVIDER_ERROR,
                f"GPT-SoVITS API streaming request failed: {exc.code} {_error_message(message)}",
                provider=self.provider,
            ) from exc
        except OSError as exc:
            raise TtsProviderError(TTS_PROVIDER_ERROR, f"GPT-SoVITS API streaming request failed: {exc}", provider=self.provider) from exc

        if chunks == 0 and not stop_requested.is_set():
            raise TtsProviderError(TTS_PROVIDER_ERROR, "GPT-SoVITS API returned empty audio stream", provider=self.provider)

    def _post_tts(self, payload: dict[str, Any]) -> tuple[bytes, str | None]:
        req = request.Request(
            self._tts_url(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "audio/*, application/json"},
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=self.config.timeout_s) as resp:
                content_type = resp.headers.get("Content-Type")
                data = resp.read()
        except error.HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            raise TtsProviderError(
                TTS_PROVIDER_ERROR,
                f"GPT-SoVITS API request failed: {exc.code} {_error_message(message)}",
                provider=self.provider,
            ) from exc
        except OSError as exc:
            raise TtsProviderError(TTS_PROVIDER_ERROR, f"GPT-SoVITS API request failed: {exc}", provider=self.provider) from exc

        if not data:
            raise TtsProviderError(TTS_PROVIDER_ERROR, "GPT-SoVITS API returned empty response", provider=self.provider)
        if _is_json_response(content_type, data):
            raise TtsProviderError(
                TTS_PROVIDER_ERROR,
                f"GPT-SoVITS API returned JSON instead of audio: {_error_message(data.decode('utf-8', errors='replace'))}",
                provider=self.provider,
            )
        return data, content_type

    def _build_audio_ref(self, audio_bytes: bytes, request_obj: TtsRequest) -> TtsAudioRef:
        audio_format = (request_obj.output.preferred_format or self.config.default_format or "wav").strip().lower()
        if audio_format in {"pcm", "pcm_s16le", "s16le"}:
            audio_format = "raw"
        if request_obj.output.mode == "file":
            assert request_obj.output.output_dir is not None
            output_dir = Path(request_obj.output.output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)
            suffix = "." + audio_format if audio_format else ".wav"
            output_path = output_dir / f"tts_{uuid.uuid4().hex}{suffix}"
            output_path.write_bytes(audio_bytes)
            return TtsAudioRef(path=str(output_path), format=audio_format, mime_type=_audio_mime_type(audio_format))
        if audio_format == "raw":
            return TtsAudioRef(
                bytes_data=audio_bytes,
                format="raw",
                mime_type=_audio_mime_type(audio_format),
                sample_rate=32000,
                channels=1,
                bit_depth=16,
            )
        return TtsAudioRef(bytes_data=audio_bytes, format=audio_format, mime_type=_audio_mime_type(audio_format))

    def _tts_url(self) -> str:
        base_url = self.config.base_url.rstrip("/")
        if base_url.endswith("/tts"):
            return base_url
        return base_url + "/tts"

    def _tts_stream_url(self) -> str:
        base_url = self.config.base_url.rstrip("/")
        if base_url.endswith("/tts"):
            return base_url
        return base_url + "/tts"

    def _select_voice_preset(self, request_obj: TtsRequest) -> tuple[str, GptSovitsVoicePreset]:
        voice_id = request_obj.voice.voice_id or self.config.default_voice_id
        assert voice_id is not None
        preset = self.config.voices.get(voice_id)
        if preset is None:
            raise TtsInputError(TTS_INVALID_CONFIG, f"GPT-SoVITS voice preset not found: {voice_id}", provider=self.provider)
        return voice_id, preset

    def _fail_pending_jobs(self) -> None:
        assert self._queue is not None
        while True:
            try:
                job = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                if isinstance(job, _StopJob):
                    continue
                if not job.future.done():
                    job.future.set_exception(
                        TtsProviderError(
                            TTS_CLIENT_CLOSED,
                            "gpt_sovits_api TTS client is closing",
                            provider=self.provider,
                        )
                    )
            finally:
                self._queue.task_done()


def _path_for_gpt_sovits_server(path: str) -> str:
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", path)
    if match is None:
        return path
    drive = match.group(1).lower()
    rest = match.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def _audio_mime_type(audio_format: str) -> str:
    normalized = audio_format.strip().lower()
    if normalized == "wav":
        return "audio/wav"
    if normalized == "ogg":
        return "audio/ogg"
    if normalized == "aac":
        return "audio/aac"
    return f"audio/{normalized or 'wav'}"


def _is_json_response(content_type: str | None, data: bytes) -> bool:
    if content_type and "json" in content_type.lower():
        return True
    stripped = data.lstrip()
    return stripped.startswith(b"{") or stripped.startswith(b"[")


def _error_message(text: str) -> str:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:500]
    if isinstance(parsed, dict):
        message = parsed.get("message") or parsed.get("detail") or parsed.get("error")
        if message is not None:
            return str(message)
    return str(parsed)[:500]
