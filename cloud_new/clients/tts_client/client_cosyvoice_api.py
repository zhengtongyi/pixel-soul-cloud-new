from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import error, request
from urllib.parse import urljoin

from .errors import TTS_CLIENT_CLOSED, TTS_INVALID_CONFIG, TTS_PROVIDER_ERROR, TtsInputError, TtsProviderError
from .time_utils import now_ms
from .types import TtsAudioRef, TtsProviderInfo, TtsRequest, TtsResult, TtsTiming
from .validation import validate_audio_ref, validate_tts_request


_STREAM_READ_SIZE = 65536


@dataclass(frozen=True)
class CosyVoiceVoicePreset:
    voice_id: str
    prompt_audio_path: str | None = None
    prompt_audio_url: str | None = None
    prompt_text: str | None = None
    speaker: str | None = None


@dataclass(frozen=True)
class CosyVoiceApiTtsConfig:
    base_url: str = "http://127.0.0.1:9881"
    endpoint_path: str = "/tts"
    provider_mode: str = "streaming"
    default_voice_id: str | None = None
    default_format: str = "wav"
    default_text_language: str = "zh"
    max_text_chars: int | None = 200
    max_queue_size: int = 1
    timeout_s: float = 240.0
    voices: dict[str, CosyVoiceVoicePreset] = field(default_factory=dict)


class CosyVoiceApiTtsClient:
    provider = "cosyvoice_api"
    model = "CosyVoice"

    def __init__(self, config: CosyVoiceApiTtsConfig | None = None) -> None:
        self.config = config or CosyVoiceApiTtsConfig()
        self._validate_config()
        self._closing = False
        self._request_lock = asyncio.Lock()

    async def synthesize(self, request_obj: TtsRequest) -> TtsResult:
        if self._closing:
            raise TtsProviderError(TTS_CLIENT_CLOSED, "cosyvoice_api TTS client is closing", provider=self.provider)

        validate_tts_request(request_obj, provider=self.provider, max_text_chars=self.config.max_text_chars)
        if self.config.provider_mode == "streaming":
            started_at_ms = now_ms()
            chunks = [chunk async for chunk in self.stream_synthesize(request_obj)]
            audio_bytes = b"".join(chunk.bytes_data or b"" for chunk in chunks)
            audio = self._build_audio_ref(audio_bytes, request_obj)
            validate_audio_ref(audio, provider=self.provider)
            ended_at_ms = now_ms()
            return self._result(audio, request_obj, started_at_ms=started_at_ms, provider_started_at_ms=started_at_ms, ended_at_ms=ended_at_ms)

        async with self._request_lock:
            return await asyncio.to_thread(self._synthesize_sync, request_obj)

    async def stream_synthesize(self, request_obj: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        if self._closing:
            raise TtsProviderError(TTS_CLIENT_CLOSED, "cosyvoice_api TTS client is closing", provider=self.provider)

        validate_tts_request(request_obj, provider=self.provider, max_text_chars=self.config.max_text_chars)
        if request_obj.output.mode != "bytes":
            raise TtsInputError(TTS_INVALID_CONFIG, "stream_synthesize only supports bytes output", provider=self.provider)
        if self.config.provider_mode != "streaming":
            result = await self.synthesize(request_obj)
            yield result.audio
            return

        payload = self._build_payload(request_obj, stream=True)
        async with self._request_lock:
            async for chunk in self._stream_audio_refs(payload, request_obj):
                yield chunk

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        self._closing = True

    def _validate_config(self) -> None:
        if not self.config.base_url.strip():
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api base_url must be configured", provider=self.provider)
        if not self.config.endpoint_path.strip():
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api endpoint_path must be configured", provider=self.provider)
        if self.config.provider_mode not in {"streaming", "synthesize"}:
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api provider_mode must be streaming or synthesize", provider=self.provider)
        if self.config.max_queue_size < 1:
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api max_queue_size must be >= 1", provider=self.provider)
        if self.config.timeout_s <= 0:
            raise TtsInputError(TTS_INVALID_CONFIG, "cosyvoice_api timeout_s must be > 0", provider=self.provider)
        if self.config.default_voice_id and self.config.default_voice_id not in self.config.voices:
            raise TtsInputError(
                TTS_INVALID_CONFIG,
                f"default CosyVoice voice preset not found: {self.config.default_voice_id}",
                provider=self.provider,
            )

    def _synthesize_sync(self, request_obj: TtsRequest) -> TtsResult:
        started_at_ms = now_ms()
        provider_started_at_ms = now_ms()
        payload = self._build_payload(request_obj, stream=False)
        audio_bytes, _content_type = self._post_tts(payload)
        audio = self._build_audio_ref(audio_bytes, request_obj)
        validate_audio_ref(audio, provider=self.provider)
        ended_at_ms = now_ms()
        return self._result(audio, request_obj, started_at_ms=started_at_ms, provider_started_at_ms=provider_started_at_ms, ended_at_ms=ended_at_ms)

    def _result(
        self,
        audio: TtsAudioRef,
        request_obj: TtsRequest,
        *,
        started_at_ms: int,
        provider_started_at_ms: int,
        ended_at_ms: int,
    ) -> TtsResult:
        return TtsResult(
            audio=audio,
            timing=TtsTiming(
                started_at_ms=started_at_ms,
                ended_at_ms=ended_at_ms,
                latency_ms=ended_at_ms - started_at_ms,
                provider_latency_ms=ended_at_ms - provider_started_at_ms,
            ),
            provider_info=TtsProviderInfo(
                provider=self.provider,
                model=self.model,
                voice_id=request_obj.voice.voice_id or self.config.default_voice_id,
                request_id=None,
                raw={"trace_id": request_obj.trace_id, "base_url": self.config.base_url, "provider_mode": self.config.provider_mode},
            ),
        )

    def _build_payload(self, request_obj: TtsRequest, *, stream: bool) -> dict[str, Any]:
        preset = self._select_voice(request_obj)
        preferred_format = (request_obj.output.preferred_format or self.config.default_format or "wav").strip().lower()
        audio_format = "raw" if preferred_format in {"raw", "pcm", "pcm_s16le", "s16le"} else "wav"
        payload: dict[str, Any] = {
            "text": request_obj.text.strip(),
            "text_lang": request_obj.voice.language or self.config.default_text_language,
            "format": audio_format,
            "stream": stream,
        }
        speaker = request_obj.voice.speaker or (preset.speaker if preset else None)
        prompt_text = request_obj.voice.prompt_text or (preset.prompt_text if preset else None)
        if speaker:
            payload["speaker"] = speaker
        if prompt_text:
            payload["prompt_text"] = prompt_text
        if preset and preset.prompt_audio_path:
            payload["prompt_audio_path"] = preset.prompt_audio_path
        if preset and preset.prompt_audio_url:
            payload["prompt_audio_url"] = preset.prompt_audio_url
        return payload

    def _select_voice(self, request_obj: TtsRequest) -> CosyVoiceVoicePreset | None:
        voice_id = request_obj.voice.voice_id or self.config.default_voice_id
        if voice_id is None:
            return None
        preset = self.config.voices.get(voice_id)
        if preset is None:
            raise TtsInputError(TTS_INVALID_CONFIG, f"CosyVoice voice preset not found: {voice_id}", provider=self.provider)
        return preset

    async def _stream_audio_refs(self, payload: dict[str, Any], request_obj: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        stop_requested = threading.Event()

        def publish(item: bytes | Exception | None) -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def worker() -> None:
            try:
                for data in self._iter_tts_stream_sync(payload, stop_requested):
                    publish(data)
            except Exception as exc:
                publish(exc)
            finally:
                publish(None)

        thread = threading.Thread(target=worker, name="cosyvoice-tts-stream", daemon=True)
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
                yield TtsAudioRef(bytes_data=item, format=self._audio_format(request_obj), mime_type=_audio_mime_type(self._audio_format(request_obj)))
        finally:
            stop_requested.set()
            if thread.is_alive():
                await asyncio.to_thread(thread.join, 1.0)

    def _iter_tts_stream_sync(self, payload: dict[str, Any], stop_requested: threading.Event) -> Iterator[bytes]:
        req = self._http_request(payload, accept="application/octet-stream, audio/*, application/json")
        chunks = 0
        try:
            with request.urlopen(req, timeout=self.config.timeout_s) as resp:
                content_type = resp.headers.get("Content-Type")
                if _is_json_response(content_type, b""):
                    data = resp.read()
                    raise TtsProviderError(
                        TTS_PROVIDER_ERROR,
                        f"CosyVoice API returned JSON instead of audio: {_error_message(data.decode('utf-8', errors='replace'))}",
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
            raise TtsProviderError(TTS_PROVIDER_ERROR, f"CosyVoice API request failed: {exc.code} {_error_message(message)}", provider=self.provider) from exc
        except OSError as exc:
            raise TtsProviderError(TTS_PROVIDER_ERROR, f"CosyVoice API request failed: {exc}", provider=self.provider) from exc
        if chunks == 0 and not stop_requested.is_set():
            raise TtsProviderError(TTS_PROVIDER_ERROR, "CosyVoice API returned empty audio stream", provider=self.provider)

    def _post_tts(self, payload: dict[str, Any]) -> tuple[bytes, str | None]:
        try:
            with request.urlopen(self._http_request(payload, accept="audio/*, application/json"), timeout=self.config.timeout_s) as resp:
                content_type = resp.headers.get("Content-Type")
                data = resp.read()
        except error.HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            raise TtsProviderError(TTS_PROVIDER_ERROR, f"CosyVoice API request failed: {exc.code} {_error_message(message)}", provider=self.provider) from exc
        except OSError as exc:
            raise TtsProviderError(TTS_PROVIDER_ERROR, f"CosyVoice API request failed: {exc}", provider=self.provider) from exc
        if not data:
            raise TtsProviderError(TTS_PROVIDER_ERROR, "CosyVoice API returned empty response", provider=self.provider)
        if _is_json_response(content_type, data):
            raise TtsProviderError(
                TTS_PROVIDER_ERROR,
                f"CosyVoice API returned JSON instead of audio: {_error_message(data.decode('utf-8', errors='replace'))}",
                provider=self.provider,
            )
        return data, content_type

    def _http_request(self, payload: dict[str, Any], *, accept: str) -> request.Request:
        return request.Request(
            self._tts_url(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": accept},
            method="POST",
        )

    def _build_audio_ref(self, audio_bytes: bytes, request_obj: TtsRequest) -> TtsAudioRef:
        audio_format = self._audio_format(request_obj)
        if request_obj.output.mode == "file":
            output_dir = Path(request_obj.output.output_dir or ".")
            output_dir.mkdir(parents=True, exist_ok=True)
            path = output_dir / f"cosyvoice_{uuid.uuid4().hex}.{audio_format}"
            path.write_bytes(audio_bytes)
            return TtsAudioRef(path=str(path), format=audio_format, mime_type=_audio_mime_type(audio_format))
        return TtsAudioRef(bytes_data=audio_bytes, format=audio_format, mime_type=_audio_mime_type(audio_format))

    def _audio_format(self, request_obj: TtsRequest) -> str:
        preferred_format = (request_obj.output.preferred_format or self.config.default_format or "wav").strip().lower()
        return "raw" if preferred_format in {"raw", "pcm", "pcm_s16le", "s16le"} else "wav"

    def _tts_url(self) -> str:
        base_url = self.config.base_url.rstrip("/") + "/"
        endpoint = self.config.endpoint_path.lstrip("/")
        return urljoin(base_url, endpoint)


def _audio_mime_type(audio_format: str) -> str:
    if audio_format == "wav":
        return "audio/wav"
    return "application/octet-stream"


def _is_json_response(content_type: str | None, data: bytes) -> bool:
    if content_type and "json" in content_type.lower():
        return True
    stripped = data.lstrip()
    return stripped.startswith(b"{") or stripped.startswith(b"[")


def _error_message(payload: str) -> str:
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return payload.strip()
    if isinstance(parsed, dict):
        for key in ("message", "detail", "error"):
            value = parsed.get(key)
            if value:
                return str(value)
    return payload.strip()
