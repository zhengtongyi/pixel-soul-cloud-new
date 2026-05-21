from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from urllib import error, parse, request

from .errors import (
    ASR_INVALID_CONFIG,
    ASR_PARSE_ERROR,
    ASR_PROVIDER_ERROR,
    ASR_PROVIDER_TIMEOUT,
    AsrError,
    AsrInputError,
    AsrProviderError,
    AsrTimeoutError,
)


@dataclass(frozen=True)
class Qwen3StreamingApiAsrConfig:
    base_url: str = "http://127.0.0.1:8001"
    language: str | None = None
    timeout_s: float = 120.0


class Qwen3StreamingApiAsrClient:
    """Qwen3-ASR streaming wrapper 的最小 HTTP client。"""

    provider = "qwen3_streaming_api"

    def __init__(self, config: Qwen3StreamingApiAsrConfig | None = None) -> None:
        self.config = config or Qwen3StreamingApiAsrConfig()
        self._validate_config()

    async def start(self) -> dict[str, object]:
        return await asyncio.to_thread(self._request_json, "POST", self._start_url(), None, None)

    async def send_chunk(self, *, session_id: str, pcm: bytes, audio_format: str) -> dict[str, object]:
        if not session_id:
            raise AsrInputError(ASR_INVALID_CONFIG, "streaming ASR session_id is required", provider=self.provider)
        if not pcm:
            return {"session_id": session_id, "text": "", "final": False}
        url = self._chunk_url(session_id=session_id, audio_format=audio_format)
        return await asyncio.to_thread(self._request_json, "POST", url, pcm, "application/octet-stream")

    async def finish(self, *, session_id: str) -> dict[str, object]:
        if not session_id:
            raise AsrInputError(ASR_INVALID_CONFIG, "streaming ASR session_id is required", provider=self.provider)
        return await asyncio.to_thread(self._request_json, "POST", self._finish_url(session_id), None, None)

    async def cancel(self, *, session_id: str) -> None:
        if not session_id:
            return
        try:
            await asyncio.to_thread(self._request_json, "DELETE", self._cancel_url(session_id), None, None)
        except AsrError:
            # cancel 是 best-effort 清理；设备断连时不应因为 provider 已清理而放大错误。
            return

    def _validate_config(self) -> None:
        if not self.config.base_url.strip():
            raise AsrInputError(ASR_INVALID_CONFIG, "qwen3 streaming ASR base_url must be configured", provider=self.provider)
        if self.config.timeout_s <= 0:
            raise AsrInputError(ASR_INVALID_CONFIG, "qwen3 streaming ASR timeout_s must be > 0", provider=self.provider)

    def _request_json(self, method: str, url: str, body: bytes | None, content_type: str | None) -> dict[str, object]:
        headers = {"Accept": "application/json"}
        if content_type is not None:
            headers["Content-Type"] = content_type
        req = request.Request(url, data=body, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=self.config.timeout_s) as resp:
                raw = resp.read()
        except TimeoutError as exc:
            raise AsrTimeoutError(ASR_PROVIDER_TIMEOUT, "Qwen3 streaming ASR request timed out", provider=self.provider) from exc
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise AsrProviderError(
                ASR_PROVIDER_ERROR,
                f"Qwen3 streaming ASR request failed: {exc.code} {detail[:500]}",
                provider=self.provider,
            ) from exc
        except OSError as exc:
            raise AsrProviderError(ASR_PROVIDER_ERROR, f"Qwen3 streaming ASR request failed: {exc}", provider=self.provider) from exc

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AsrProviderError(ASR_PARSE_ERROR, "Qwen3 streaming ASR returned invalid JSON", provider=self.provider) from exc
        if not isinstance(payload, dict):
            raise AsrProviderError(ASR_PARSE_ERROR, "Qwen3 streaming ASR response must be a JSON object", provider=self.provider)
        return payload

    def _start_url(self) -> str:
        params = {"language": self.config.language} if self.config.language else {}
        return _url_with_query(self._base_url() + "/v1/audio/streaming/start", params)

    def _chunk_url(self, *, session_id: str, audio_format: str) -> str:
        return _url_with_query(
            self._base_url() + "/v1/audio/streaming/chunk",
            {"session_id": session_id, "audio_format": audio_format},
        )

    def _finish_url(self, session_id: str) -> str:
        return _url_with_query(self._base_url() + "/v1/audio/streaming/finish", {"session_id": session_id})

    def _cancel_url(self, session_id: str) -> str:
        return self._base_url() + "/v1/audio/streaming/session/" + parse.quote(session_id, safe="")

    def _base_url(self) -> str:
        return self.config.base_url.rstrip("/")


def _url_with_query(url: str, params: dict[str, str | None]) -> str:
    query = {key: value for key, value in params.items() if value is not None}
    if not query:
        return url
    return url + "?" + parse.urlencode(query)
