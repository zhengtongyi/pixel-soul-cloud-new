from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path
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
from .types import TtsAudioRef, TtsProviderInfo, TtsRequest, TtsResult, TtsTiming
from .validation import validate_audio_ref, validate_tts_request


_LOG = logging.getLogger(__name__)
_WARMUP_TEXT = "你好"


@dataclass(frozen=True)
class CosyVoicePreset:
    voice_id: str
    prompt_text: str | None = None
    prompt_wav_path: str | None = None


@dataclass(frozen=True)
class CosyVoiceApiTtsConfig:
    base_url: str = "http://127.0.0.1:50000"
    default_voice_id: str | None = None
    default_format: str = "wav"
    model: str | None = "CosyVoice"
    max_text_chars: int | None = 200
    max_queue_size: int = 1
    timeout_s: float = 240.0
    warmup_interval_s: float = 10.0
    voices: dict[str, CosyVoicePreset] = field(default_factory=dict)


@dataclass
class _TtsJob:
    request: TtsRequest
    future: asyncio.Future[TtsResult]
    enqueued_at_ms: int


@dataclass(frozen=True)
class _StopJob:
    pass


class CosyVoiceApiTtsClient:
    provider = "cosyvoice_api"

    def __init__(self, config: CosyVoiceApiTtsConfig | None = None) -> None:
        self.config = config or CosyVoiceApiTtsConfig()
        self._validate_config()
        self._queue: asyncio.Queue[_TtsJob | _StopJob] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._warmup_task: asyncio.Task[None] | None = None
        self._request_lock = asyncio.Lock()
        self._closing = False
        self._last_provider_job_at_ms = now_ms() - int(self.config.warmup_interval_s * 1000)

    async def synthesize(self, request_obj: TtsRequest) -> TtsResult:
        if self._closing:
            raise TtsProviderError(
                TTS_CLIENT_CLOSED,
                "cosyvoice_api TTS client is closing",
                provider=self.provider,
            )

        validate_tts_request(request_obj, provider=self.provider, max_text_chars=self.config.max_text_chars)
        self._ensure_worker()

        loop = asyncio.get_running_loop()
        future: asyncio.Future[TtsResult] = loop.create_future()
        job = _TtsJob(request=request_obj, future=future, enqueued_at_ms=now_ms())

        assert self._queue is not None
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull as exc:
            raise TtsProviderError(
                TTS_PROVIDER_BUSY,
                "cosyvoice_api TTS queue is full",
                provider=self.provider,
            ) from exc

        try:
            return await future
        except asyncio.CancelledError:
            future.cancel()
            raise

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        self._closing = True
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._warmup_task
        if self._queue is None or self._worker_task is None or self._worker_task.done():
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
        if not self._closing:
            self._ensure_worker()

    def _validate_config(self) -> None:
        if not self.config.base_url.strip():
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api base_url must be configured", provider=self.provider)
        if self.config.default_format.strip().lower() != "wav":
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api only supports wav output", provider=self.provider)
        if self.config.max_queue_size < 1:
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api max_queue_size must be >= 1", provider=self.provider)
        if self.config.timeout_s <= 0:
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api timeout_s must be > 0", provider=self.provider)
        if self.config.warmup_interval_s < 0:
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api warmup_interval_s must be >= 0", provider=self.provider)
        for voice_id, preset in self.config.voices.items():
            if voice_id != preset.voice_id:
                raise TtsInputError(TTS_INVALID_CONFIG, f"invalid CosyVoice preset id: {voice_id}", provider=self.provider)
            if preset.prompt_wav_path and not Path(preset.prompt_wav_path).is_file():
                raise TtsInputError(
                    TTS_INVALID_CONFIG,
                    f"CosyVoice prompt_wav_path not found: {preset.prompt_wav_path}",
                    provider=self.provider,
                )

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
            interval_ms = int(self.config.warmup_interval_s * 1000)
            elapsed_ms = now_ms() - self._last_provider_job_at_ms
            await asyncio.sleep(max((interval_ms - elapsed_ms) / 1000, 0.1))
            if self._closing or now_ms() - self._last_provider_job_at_ms < interval_ms:
                continue
            await self._try_warmup_once()

    async def _try_warmup_once(self) -> None:
        # 保温是低优先级后台任务，真实请求或队列有活时直接跳过。
        if self._request_lock.locked() or (self._queue is not None and not self._queue.empty()):
            return
        async with self._request_lock:
            if self._queue is not None and not self._queue.empty():
                return
            loop = asyncio.get_running_loop()
            job = _TtsJob(
                request=TtsRequest(text=_WARMUP_TEXT, trace_id="cosyvoice_warmup"),
                future=loop.create_future(),
                enqueued_at_ms=now_ms(),
            )
            started_at_ms = now_ms()
            try:
                result = await asyncio.to_thread(self._run_provider_job_sync, job)
            except Exception as exc:
                _LOG.warning("cosyvoice_api warmup failed: %s", exc)
                return
            _LOG.info(
                "cosyvoice_api warmup done elapsed_ms=%s provider_latency_ms=%s bytes_len=%s",
                now_ms() - started_at_ms,
                result.timing.provider_latency_ms,
                len(result.audio.bytes_data or b""),
            )

    def _run_provider_job_sync(self, job: _TtsJob) -> TtsResult:
        try:
            return self._synthesize_sync(job)
        finally:
            self._last_provider_job_at_ms = now_ms()

    def _synthesize_sync(self, job: _TtsJob) -> TtsResult:
        request_obj = job.request
        preset = self._resolve_preset(request_obj)
        provider_started_at_ms = now_ms()
        audio_bytes, response_headers = self._post_tts(request_obj, preset)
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
                model=self.config.model,
                voice_id=preset.voice_id if preset is not None else self.config.default_voice_id,
                request_id=None,
                raw={
                    "trace_id": request_obj.trace_id,
                    "queue_wait_ms": provider_started_at_ms - job.enqueued_at_ms,
                    "endpoint": self._tts_url(),
                    "server_elapsed_ms": response_headers.get("x-elapsed-ms"),
                    "sample_rate": response_headers.get("x-sample-rate"),
                    "response_content_type": response_headers.get("content-type"),
                    "bytes_len": len(audio_bytes),
                },
            ),
        )

    def _resolve_preset(self, request_obj: TtsRequest) -> CosyVoicePreset | None:
        voice_id = request_obj.voice.voice_id or self.config.default_voice_id
        if voice_id is None:
            return None
        preset = self.config.voices.get(voice_id)
        if preset is None:
            raise TtsInputError(TTS_INVALID_CONFIG, f"CosyVoice voice preset not found: {voice_id}", provider=self.provider)
        return preset

    def _post_tts(self, request_obj: TtsRequest, preset: CosyVoicePreset | None) -> tuple[bytes, dict[str, str]]:
        prompt_text = request_obj.voice.prompt_text or (preset.prompt_text if preset is not None else None)
        prompt_wav_path = Path(preset.prompt_wav_path) if preset is not None and preset.prompt_wav_path else None
        data, content_type = _multipart_body(
            fields={"text": request_obj.text.strip(), "prompt_text": prompt_text},
            file_field="prompt_wav",
            file_path=prompt_wav_path,
        )
        req = request.Request(
            self._tts_url(),
            data=data,
            headers={"Content-Type": content_type, "Accept": "audio/wav, application/json"},
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=self.config.timeout_s) as resp:
                headers = {key.lower(): value for key, value in resp.headers.items()}
                body = resp.read()
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise TtsProviderError(
                TTS_PROVIDER_ERROR,
                f"CosyVoice API request failed: {exc.code} {_error_message(body)}",
                provider=self.provider,
            ) from exc
        except OSError as exc:
            raise TtsProviderError(TTS_PROVIDER_ERROR, f"CosyVoice API request failed: {exc}", provider=self.provider) from exc

        if not body:
            raise TtsProviderError(TTS_PROVIDER_ERROR, "CosyVoice API returned empty response", provider=self.provider)
        if _is_json_response(headers.get("content-type"), body):
            raise TtsProviderError(
                TTS_PROVIDER_ERROR,
                f"CosyVoice API returned JSON instead of audio: {_error_message(body.decode('utf-8', errors='replace'))}",
                provider=self.provider,
            )
        return body, headers

    def _build_audio_ref(self, audio_bytes: bytes, request_obj: TtsRequest) -> TtsAudioRef:
        if request_obj.output.mode == "file":
            assert request_obj.output.output_dir is not None
            output_dir = Path(request_obj.output.output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / f"tts_{uuid.uuid4().hex}.wav"
            output_path.write_bytes(audio_bytes)
            return TtsAudioRef(path=str(output_path), format="wav", mime_type="audio/wav")
        return TtsAudioRef(bytes_data=audio_bytes, format="wav", mime_type="audio/wav")

    def _tts_url(self) -> str:
        return self.config.base_url.rstrip("/") + "/v1/audio/speech"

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
                            "cosyvoice_api TTS client is closing",
                            provider=self.provider,
                        )
                    )
            finally:
                self._queue.task_done()


def _multipart_body(
    *,
    fields: dict[str, str | None],
    file_field: str,
    file_path: Path | None,
) -> tuple[bytes, str]:
    boundary = "----PixelSoul" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )
    if file_path is not None:
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'.encode("ascii"),
                b"Content-Type: audio/wav\r\n\r\n",
                file_path.read_bytes(),
                b"\r\n",
            ]
        )
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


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
