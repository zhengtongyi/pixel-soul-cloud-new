from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .base import LlmClient
from .client_openai import OpenAILlmClient, OpenAILlmConfig
from .errors import LLM_UNSUPPORTED_PROVIDER, LlmClientError


@dataclass(frozen=True)
class LlmClientConfig:
    provider: str = "openai_chat"
    url: str | None = None
    model: str | None = None
    api_key_env: str | None = None
    timeout_s: float | None = None
    temperature: float | None = None
    max_tokens: int | None = None


def create_llm_client(config: LlmClientConfig | None = None) -> LlmClient:
    config = config or LlmClientConfig()
    provider = config.provider.strip().lower()
    if provider in {"openai_chat", "openai-chat", "openai_llm", "openai-llm", "hermes", "hermes_openai_chat", "hermes-openai-chat"}:
        default_config = OpenAILlmConfig()
        return OpenAILlmClient(
            OpenAILlmConfig(
                base_url=config.url if config.url is not None else default_config.base_url,
                model=config.model if config.model is not None else default_config.model,
                api_key_env=config.api_key_env if config.api_key_env is not None else default_config.api_key_env,
                timeout_s=config.timeout_s if config.timeout_s is not None else default_config.timeout_s,
                temperature=config.temperature if config.temperature is not None else default_config.temperature,
                max_tokens=config.max_tokens if config.max_tokens is not None else default_config.max_tokens,
            )
        )
    raise LlmClientError(LLM_UNSUPPORTED_PROVIDER, f"unsupported LLM provider: {config.provider}", provider=config.provider)


def create_llm_client_from_config_file(path: str | Path | None = None) -> LlmClient:
    from .config import load_llm_client_config

    return create_llm_client(load_llm_client_config(path))
