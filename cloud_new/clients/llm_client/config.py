from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .errors import LLM_INVALID_CONFIG, LlmClientError
from .factory import LlmClientConfig


CONFIG_ENV = "PIXEL_SOUL_LLM_CONFIG"
CONFIG_NAME = "llm_client.config.json"
EXAMPLE_CONFIG_NAME = "llm_client.config.example.json"


def load_llm_client_config(path: str | Path | None = None) -> LlmClientConfig:
    config_path = _resolve_config_path(path)
    payload = _load_json(config_path)
    if not isinstance(payload, dict):
        raise LlmClientError(LLM_INVALID_CONFIG, "LLM config must be a JSON object", provider="config")

    provider = str(payload.get("default_provider") or "openai_chat").strip()
    providers = payload.get("providers")
    if isinstance(providers, dict):
        if provider not in providers:
            raise LlmClientError(LLM_INVALID_CONFIG, f"LLM default provider is not configured: {provider}", provider="config")
        provider_payload = providers.get(provider) or {}
        if not isinstance(provider_payload, dict):
            raise LlmClientError(LLM_INVALID_CONFIG, f"LLM provider config must be an object: {provider}", provider=provider)
    else:
        provider_payload = payload

    return LlmClientConfig(
        provider=provider,
        url=_optional_str(provider_payload.get("url")),
        model=_optional_str(provider_payload.get("model")),
        api_key_env=_optional_str(provider_payload.get("api_key_env")),
        timeout_s=_optional_float(provider_payload.get("timeout_s")),
        temperature=_optional_float(provider_payload.get("temperature")),
        max_tokens=_optional_int(provider_payload.get("max_tokens")),
    )


def _resolve_config_path(path: str | Path | None) -> Path:
    if path is not None:
        return Path(path)

    env_path = os.environ.get(CONFIG_ENV)
    if env_path:
        return Path(env_path)

    package_dir = Path(__file__).resolve().parent
    config_path = package_dir / CONFIG_NAME
    if config_path.exists():
        return config_path
    return package_dir / EXAMPLE_CONFIG_NAME


def _load_json(path: Path) -> Any:
    if not path.is_file():
        raise LlmClientError(LLM_INVALID_CONFIG, f"LLM config file not found: {path}", provider="config")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LlmClientError(
            LLM_INVALID_CONFIG,
            f"LLM config is not valid JSON: {path}",
            provider="config",
            raw={"error": str(exc)},
        ) from exc


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise LlmClientError(LLM_INVALID_CONFIG, f"LLM config float field is invalid: {value}", provider="config") from exc


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise LlmClientError(LLM_INVALID_CONFIG, f"LLM config integer field is invalid: {value}", provider="config") from exc
