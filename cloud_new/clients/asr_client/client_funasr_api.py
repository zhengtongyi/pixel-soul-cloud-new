from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib import error, request

from .audio_input import materialize_wav_file, validate_audio_source
from .errors import (
    ASR_CLIENT_CLOSED,
    ASR_INVALID_CONFIG,
    ASR_PARSE_ERROR,
    ASR_PROVIDER_BUSY,
    ASR_PROVIDER_ERROR,
    ASR_PROVIDER_TIMEOUT,
    AsrInputError,
    AsrProviderError,
    AsrTimeoutError,
)
from .time_utils import now_ms
from .types import AsrProviderInfo, AsrRequest, AsrResult, AsrSegment, AsrTiming


@dataclass(frozen=True)
class FunAsrApiAsrConfig:
    base_url: str = "http://127.0.0.1:8001"
    model: str = "fun-asr-nano"
    language: str | None = "zh"
    timeout_s: float = 120.0
    max_queue_size: int = 2


@dataclass
class _AsrJob:
    request: AsrRequest
    future: asyncio.Future[AsrResult]
    enqueued_at_ms: int


@dataclass(frozen=True)
class _StopJob:
    pass


class FunAsrApiAsrClient:
    provider = "funasr_api"

    def __init__(self, config: FunAsrApiAsrConfig | None = None) -> None:
        self.config = config or FunAsrApiAsrConfig()
        self._validate_config()
        self._queue: asyncio.Queue[_AsrJob | _StopJob] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._closing = False

    async def transcribe(self, request_data: AsrRequest) -> AsrResult:
        if self._closing:
            raise AsrProviderError(
                ASR_CLIENT_CLOSED,
                "funasr_api ASR client is closing",
                provider=self.provider,
            )

        validate_audio_source(request_data, provider=self.provider)
        self._ensure_worker()

        loop = asyncio.get_running_loop()
        future: asyncio.Future[AsrResult] = loop.create_future()
        job = _AsrJob(request=request_data, future=future, enqueued_at_ms=now_ms())

        assert self._queue is not None
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull as exc:
            raise AsrProviderError(
                ASR_PROVIDER_BUSY,
                "funasr_api ASR queue is full",
                provider=self.provider,
            ) from exc

        try:
            return await future
        except asyncio.CancelledError:
            future.cancel()
            raise

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        self._closing = True
        if self._queue is None or self._worker_task is None or self._worker_task.done():
            return

        try:
            if drain:
                await asyncio.wait_for(self._queue.join(), timeout=timeout_s)
                await asyncio.sleep(0)
            else:
                self._fail_pending_jobs()
            await self._queue.put(_StopJob())
            await asyncio.wait_for(self._worker_task, timeout=timeout_s)
        except asyncio.TimeoutError:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            raise

    def _validate_config(self) -> None:
        if not self.config.base_url.strip():
            raise AsrInputError(ASR_INVALID_CONFIG, "funasr_api base_url must be configured", provider=self.provider)
        if not self.config.model.strip():
            raise AsrInputError(ASR_INVALID_CONFIG, "funasr_api model must be configured", provider=self.provider)
        if self.config.timeout_s <= 0:
            raise AsrInputError(ASR_INVALID_CONFIG, "funasr_api timeout_s must be > 0", provider=self.provider)
        if self.config.max_queue_size < 1:
            raise AsrInputError(ASR_INVALID_CONFIG, "funasr_api max_queue_size must be >= 1", provider=self.provider)

    def _ensure_worker(self) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self.config.max_queue_size)
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop())

    async def _worker_loop(self) -> None:
        assert self._queue is not None
        while True:
            job = await self._queue.get()
            try:
                if isinstance(job, _StopJob):
                    break
                if job.future.cancelled():
                    continue
                result = await asyncio.to_thread(self._transcribe_sync, job)
                if not job.future.cancelled():
                    job.future.set_result(result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not job.future.cancelled():
                    job.future.set_exception(exc)
            finally:
                self._queue.task_done()

    def _transcribe_sync(self, job: _AsrJob) -> AsrResult:
        request_data = job.request
        prepare_started_at_ms = now_ms()
        with materialize_wav_file(request_data, provider=self.provider) as audio_path:
            audio_prepare_ms = now_ms() - prepare_started_at_ms
            provider_started_at_ms = now_ms()
            payload = self._post_audio(audio_path)
        provider_ended_at_ms = now_ms()

        transcript = _extract_text(payload)
        provider_latency_ms = provider_ended_at_ms - provider_started_at_ms
        return AsrResult(
            transcript=transcript.strip(),
            segments=_extract_segments(payload),
            confidence=None,
            timing=AsrTiming(
                started_at_ms=job.enqueued_at_ms,
                ended_at_ms=provider_ended_at_ms,
                latency_ms=provider_ended_at_ms - job.enqueued_at_ms,
                provider_latency_ms=provider_latency_ms,
            ),
            provider_info=AsrProviderInfo(
                provider=self.provider,
                model=self.config.model,
                request_id=None,
                raw={
                    "trace_id": request_data.trace_id,
                    "queue_wait_ms": prepare_started_at_ms - job.enqueued_at_ms,
                    "audio_prepare_ms": audio_prepare_ms,
                    "provider_latency_ms": provider_latency_ms,
                    "server_elapsed_ms": payload.get("elapsed_ms"),
                    "language": payload.get("language"),
                    "bytes_len": payload.get("bytes_len"),
                    "endpoint": self._transcribe_url(),
                },
            ),
        )

    def _post_audio(self, audio_path: Path) -> dict[str, object]:
        fields = {"model": self.config.model, "language": self.config.language}
        data, content_type = _multipart_body(file_field="file", file_path=audio_path, fields=fields)
        req = request.Request(
            self._transcribe_url(),
            data=data,
            headers={"Content-Type": content_type, "Accept": "application/json"},
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=self.config.timeout_s) as resp:
                body = resp.read()
        except TimeoutError as exc:
            raise AsrTimeoutError(ASR_PROVIDER_TIMEOUT, "Fun-ASR API request timed out", provider=self.provider) from exc
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise AsrProviderError(
                ASR_PROVIDER_ERROR,
                f"Fun-ASR API request failed: {exc.code} {body[:500]}",
                provider=self.provider,
            ) from exc
        except OSError as exc:
            raise AsrProviderError(ASR_PROVIDER_ERROR, f"Fun-ASR API request failed: {exc}", provider=self.provider) from exc

        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AsrProviderError(ASR_PARSE_ERROR, "Fun-ASR API returned invalid JSON", provider=self.provider) from exc
        if not isinstance(parsed, dict):
            raise AsrProviderError(ASR_PARSE_ERROR, "Fun-ASR API response must be a JSON object", provider=self.provider)
        if "error" in parsed:
            raise AsrProviderError(ASR_PROVIDER_ERROR, str(parsed["error"]), provider=self.provider, raw=parsed)
        return parsed

    def _transcribe_url(self) -> str:
        return self.config.base_url.rstrip("/") + "/v1/audio/transcriptions"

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
                        AsrProviderError(
                            ASR_CLIENT_CLOSED,
                            "funasr_api ASR client is closing",
                            provider=self.provider,
                        )
                    )
            finally:
                self._queue.task_done()


def _multipart_body(*, file_field: str, file_path: Path, fields: dict[str, str | None]) -> tuple[bytes, str]:
    boundary = "----PixelSoul" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"),
                str(value).encode("utf-8"),
                b"\r\n",
            ]
        )
    chunks.extend(
        [
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'.encode("ascii"),
            b"Content-Type: audio/wav\r\n\r\n",
            file_path.read_bytes(),
            b"\r\n",
            f"--{boundary}--\r\n",
        ]
    )
    return b"".join(chunk if isinstance(chunk, bytes) else chunk.encode("ascii") for chunk in chunks), f"multipart/form-data; boundary={boundary}"


def _extract_text(payload: dict[str, object]) -> str:
    text = payload.get("text")
    if isinstance(text, str):
        return text

    result = payload.get("result")
    extracted = _text_from_result(result)
    if extracted:
        return extracted

    segments_text = "".join(segment.text for segment in _extract_segments(payload)).strip()
    if segments_text:
        return segments_text
    raise AsrProviderError(ASR_PARSE_ERROR, "Fun-ASR API response missing text", provider=FunAsrApiAsrClient.provider)


def _text_from_result(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        text = value.get("text")
        return text.strip() if isinstance(text, str) else ""
    if isinstance(value, list):
        parts = [_text_from_result(item) for item in value]
        return "".join(part for part in parts if part).strip()
    return ""


def _extract_segments(payload: dict[str, object]) -> list[AsrSegment]:
    value = payload.get("segments")
    if not isinstance(value, list):
        value = payload.get("result") if isinstance(payload.get("result"), list) else []
    segments: list[AsrSegment] = []
    for item in value:
        if isinstance(item, str):
            text = item.strip()
            if text:
                segments.append(AsrSegment(text=text))
            continue
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        segments.append(
            AsrSegment(
                text=text.strip(),
                start_ms=_optional_int(item.get("start_ms", item.get("start"))),
                end_ms=_optional_int(item.get("end_ms", item.get("end"))),
                confidence=_optional_float(item.get("confidence")),
            )
        )
    return segments


def _optional_int(value: object) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _optional_float(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    return None
