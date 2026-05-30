from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import error, parse, request as http_request

from .errors import (
    LLM_INVALID_CONFIG,
    LLM_INVALID_REQUEST,
    LLM_PROVIDER_BAD_RESPONSE,
    LLM_PROVIDER_HTTP_ERROR,
    LLM_PROVIDER_TIMEOUT,
    LlmClientError,
)
from .types import LlmMessage, LlmRequest, LlmResponse


LLM_ENV_PATH = Path(__file__).resolve().parents[2] / "configs" / "agent.env"
UrlOpen = Callable[..., Any]


@dataclass(frozen=True)
class OpenAILlmConfig:
    base_url: str = "http://127.0.0.1:8645/v1/chat/completions"
    model: str = "deepseek-v4-flash"
    api_key_env: str | None = "API_SERVER_KEY"
    timeout_s: float = 5.0
    temperature: float = 0.0
    max_tokens: int = 120


class OpenAILlmClient:
    provider = "openai_llm"

    def __init__(self, config: OpenAILlmConfig | None = None, *, opener: UrlOpen | None = None) -> None:
        self.config = config or OpenAILlmConfig()
        self._opener = opener or http_request.urlopen
        self._validate_config()

    async def complete(self, request: LlmRequest) -> LlmResponse:
        _validate_request(request, provider=self.provider)
        return await asyncio.to_thread(self._complete_sync, request)

    async def close(self) -> None:
        return None

    def _validate_config(self) -> None:
        if not self.config.base_url.strip():
            raise LlmClientError(LLM_INVALID_CONFIG, "llm base_url must be configured", provider=self.provider)
        parsed = parse.urlparse(self.config.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise LlmClientError(LLM_INVALID_CONFIG, f"llm base_url must be http(s): {self.config.base_url}", provider=self.provider)
        if not self.config.model.strip():
            raise LlmClientError(LLM_INVALID_CONFIG, "llm model must be configured", provider=self.provider)
        if self.config.timeout_s <= 0:
            raise LlmClientError(LLM_INVALID_CONFIG, "llm timeout_s must be > 0", provider=self.provider)
        if self.config.max_tokens <= 0:
            raise LlmClientError(LLM_INVALID_CONFIG, "llm max_tokens must be > 0", provider=self.provider)

    def _complete_sync(self, request_obj: LlmRequest) -> LlmResponse:
        payload, headers = self._build_payload_and_headers(request_obj)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = http_request.Request(self.config.base_url, data=body, headers=headers, method="POST")
        try:
            with self._opener(req, timeout=_effective_timeout_s(request_obj, self.config.timeout_s)) as resp:
                raw_response = resp.read()
                response = json.loads(raw_response.decode("utf-8"))
        except error.HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            raise LlmClientError(
                LLM_PROVIDER_HTTP_ERROR,
                f"llm request failed: {exc.code} {_error_message(message)}",
                provider=self.provider,
                raw={"status": exc.code},
            ) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise LlmClientError(LLM_PROVIDER_TIMEOUT, "llm request timed out", provider=self.provider) from exc
        except OSError as exc:
            raise LlmClientError(LLM_PROVIDER_HTTP_ERROR, f"llm request failed: {exc}", provider=self.provider) from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LlmClientError(LLM_PROVIDER_BAD_RESPONSE, "llm response is not valid JSON", provider=self.provider) from exc

        if not isinstance(response, dict):
            raise LlmClientError(LLM_PROVIDER_BAD_RESPONSE, "llm response must be a JSON object", provider=self.provider, raw=response)
        text = _extract_choice_message_content(response)
        if not text:
            raise LlmClientError(LLM_PROVIDER_BAD_RESPONSE, "llm response missing choices[0].message.content", provider=self.provider, raw=response)
        return LlmResponse(text=text, raw=response)

    def _build_payload_and_headers(self, request_obj: LlmRequest) -> tuple[dict[str, Any], dict[str, str]]:
        headers = {"Content-Type": "application/json"}
        api_key = _resolve_api_key(self.config.api_key_env)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": request_obj.model or self.config.model,
            "messages": [{"role": message.role, "content": message.content} for message in request_obj.messages],
            "stream": False,
        }
        temperature = request_obj.temperature if request_obj.temperature is not None else self.config.temperature
        max_tokens = request_obj.max_tokens if request_obj.max_tokens is not None else self.config.max_tokens
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return payload, headers


def _validate_request(request_obj: LlmRequest, *, provider: str) -> None:
    if not request_obj.messages:
        raise LlmClientError(LLM_INVALID_REQUEST, "llm request messages must not be empty", provider=provider)
    for message in request_obj.messages:
        if message.role not in {"system", "user", "assistant"}:
            raise LlmClientError(LLM_INVALID_REQUEST, f"llm message role is invalid: {message.role}", provider=provider)
        if not message.content.strip():
            raise LlmClientError(LLM_INVALID_REQUEST, "llm message content must not be empty", provider=provider)
    if request_obj.timeout_s is not None and request_obj.timeout_s <= 0:
        raise LlmClientError(LLM_INVALID_REQUEST, "llm request timeout_s must be > 0", provider=provider)
    if request_obj.max_tokens is not None and request_obj.max_tokens <= 0:
        raise LlmClientError(LLM_INVALID_REQUEST, "llm request max_tokens must be > 0", provider=provider)


def _effective_timeout_s(request_obj: LlmRequest, default_timeout_s: float) -> float:
    return request_obj.timeout_s if request_obj.timeout_s is not None else default_timeout_s


def _resolve_api_key(api_key_env: str | None) -> str | None:
    if not api_key_env:
        return None
    value = os.environ.get(api_key_env)
    if value:
        return value
    try:
        for line in LLM_ENV_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{api_key_env}="):
                return line.split("=", 1)[1].strip() or None
    except FileNotFoundError:
        return None
    return None


def _extract_choice_message_content(payload: dict[str, Any]) -> str | None:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    return None


def _error_message(message: str) -> str:
    text = message.strip()
    if len(text) > 200:
        return text[:200]
    return text
