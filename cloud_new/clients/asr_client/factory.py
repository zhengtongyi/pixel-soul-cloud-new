from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .base import AsrClient
from .errors import ASR_UNSUPPORTED_PROVIDER, AsrInputError
from .client_funasr_api import FunAsrApiAsrClient, FunAsrApiAsrConfig
from .client_qwen3_api import Qwen3ApiAsrClient, Qwen3ApiAsrConfig
from .client_qwen3_local import Qwen3LocalAsrClient, Qwen3LocalAsrConfig


@dataclass(frozen=True)
class AsrClientConfig:
    provider: str = "qwen3_api"
    url: str | None = None
    model: str | None = None
    model_path: str | None = None
    language: str | None = None
    device_map: str | None = None
    dtype: str | None = None
    max_new_tokens: int | None = None
    max_queue_size: int | None = None
    timeout_s: float | None = None
    streaming_enabled: bool | None = None


def create_asr_client(config: AsrClientConfig | None = None) -> AsrClient:
    config = config or AsrClientConfig()
    provider = config.provider.strip().lower()
    if provider in {"qwen3_local", "qwen3-local", "local_qwen3", "local-qwen3-asr", "qwen3-asr-local"}:
        default_config = Qwen3LocalAsrConfig()
        return Qwen3LocalAsrClient(
            Qwen3LocalAsrConfig(
                model_path=config.model_path or config.model,
                device_map=config.device_map or default_config.device_map,
                dtype=config.dtype or default_config.dtype,
                language=config.language,
                max_new_tokens=config.max_new_tokens or default_config.max_new_tokens,
                max_queue_size=config.max_queue_size or default_config.max_queue_size,
            )
        )
    if provider in {"qwen3_api", "qwen3-api", "qwen3_asr_api", "qwen3-asr-api"}:
        default_config = Qwen3ApiAsrConfig()
        return Qwen3ApiAsrClient(
            Qwen3ApiAsrConfig(
                base_url=config.url or default_config.base_url,
                language=config.language,
                model=config.model or default_config.model,
                timeout_s=config.timeout_s if config.timeout_s is not None else default_config.timeout_s,
                max_queue_size=config.max_queue_size or default_config.max_queue_size,
            )
        )
    if provider in {"funasr_api", "funasr-api", "fun_asr_api", "fun-asr-api"}:
        default_config = FunAsrApiAsrConfig()
        return FunAsrApiAsrClient(
            FunAsrApiAsrConfig(
                base_url=config.url or default_config.base_url,
                model=config.model or default_config.model,
                language=config.language if config.language is not None else default_config.language,
                timeout_s=config.timeout_s if config.timeout_s is not None else default_config.timeout_s,
                max_queue_size=config.max_queue_size or default_config.max_queue_size,
            )
        )
    raise AsrInputError(
        ASR_UNSUPPORTED_PROVIDER,
        f"unsupported ASR provider: {config.provider}",
        provider=config.provider,
    )


def create_asr_client_from_config_file(path: str | Path | None = None) -> AsrClient:
    from .config import load_asr_client_config

    return create_asr_client(load_asr_client_config(path))
