from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from cloud_new.app.device_session import (
    DeviceAudioConfig,
    DeviceSession,
    DeviceWebSocketTransport,
    StreamingAsrEvent,
    StreamingAsrMetadata,
    StreamingAsrSessionFactory,
)
from cloud_new.app.gateway import DeviceSessionFactory, Gateway, StartupHook
from cloud_new.audio import create_input_audio_enhancer
from cloud_new.clients.agent_client import AgentClient, create_agent_client_from_config_file
from cloud_new.clients.asr_client import (
    ASR_PROVIDER_BUSY,
    AsrClient,
    AsrClientConfig,
    AsrError,
    Qwen3ApiAsrConfig,
    Qwen3StreamingApiAsrClient,
    Qwen3StreamingApiAsrConfig,
    create_asr_client_from_config_file,
    load_asr_client_config,
)
from cloud_new.clients.llm_client import LlmClient, create_llm_client, create_llm_client_from_config_file
from cloud_new.clients.llm_client.config import CONFIG_ENV as LLM_CONFIG_ENV
from cloud_new.clients.tts_client import TtsClient, create_tts_client_from_config_file
from cloud_new.pipeline.control_intent_classifier import ControlIntentClassifier
from cloud_new.pipeline.local_control_intent_classifier import LocalMiniLmControlIntentClassifier
from cloud_new.pipeline import PipelineError, VoicePipeline, VoicePipelineConfig


_DEFAULT_GATEWAY_IDLE_TIMEOUT_S = 45.0
_UNSET_CONTROL_INTENT_CLASSIFIER = object()


class _UnsetIdleTimeout:
    pass


_UNSET_IDLE_TIMEOUT = _UnsetIdleTimeout()


def create_device_session_factory(
    *,
    asr_client: AsrClient,
    agent_client: AgentClient,
    tts_client: TtsClient,
    llm_client: LlmClient | None = None,
    pipeline_config: VoicePipelineConfig | None = None,
    streaming_asr_factory: StreamingAsrSessionFactory | None = None,
    control_intent_classifier: ControlIntentClassifier | None | object = _UNSET_CONTROL_INTENT_CLASSIFIER,
    voice_stop_output_enabled: bool | None = None,
) -> DeviceSessionFactory:
    """创建 Gateway 需要的 session factory；每个设备连接独立 VoicePipeline。"""
    if control_intent_classifier is _UNSET_CONTROL_INTENT_CLASSIFIER:
        control_intent_classifier = _create_control_intent_classifier(llm_client)
    resolved_voice_stop_output_enabled = (
        _env_enabled_default("PIXEL_SOUL_ENABLE_VOICE_STOP_OUTPUT", False)
        if voice_stop_output_enabled is None
        else voice_stop_output_enabled
    )

    def factory(
        *,
        device_id: str,
        transport: DeviceWebSocketTransport,
        audio_config: DeviceAudioConfig,
        idle_timeout_s: float | None,
    ) -> DeviceSession:
        # provider client 复用，pipeline cancel 状态按 DeviceSession 隔离。
        pipeline = VoicePipeline(
            asr_client=asr_client,
            agent_client=agent_client,
            tts_client=tts_client,
            config=_pipeline_config_for_audio(pipeline_config, audio_config),
        )
        return DeviceSession(
            device_id=device_id,
            pipeline=pipeline,
            transport=transport,
            audio_config=audio_config,
            idle_timeout_s=idle_timeout_s,
            streaming_asr_factory=streaming_asr_factory,
            input_audio_enhancer_factory=create_input_audio_enhancer,
            control_intent_classifier=control_intent_classifier,
            voice_stop_output_enabled=resolved_voice_stop_output_enabled,
        )

    return factory


def _pipeline_config_for_audio(
    pipeline_config: VoicePipelineConfig | None,
    audio_config: DeviceAudioConfig,
) -> VoicePipelineConfig:
    base_config = pipeline_config or VoicePipelineConfig()
    return replace(
        base_config,
        target_audio_format=audio_config.output.format,
        target_sample_rate=audio_config.output.sample_rate,
        target_channels=audio_config.output.channels,
        target_gain_db=audio_config.output.gain_db,
    )


def create_gateway(
    *,
    asr_client: AsrClient,
    agent_client: AgentClient,
    tts_client: TtsClient,
    llm_client: LlmClient | None = None,
    pipeline_config: VoicePipelineConfig | None = None,
    streaming_asr_factory: StreamingAsrSessionFactory | None = None,
    idle_timeout_s: float | None | _UnsetIdleTimeout = _UNSET_IDLE_TIMEOUT,
    startup_hooks: list[StartupHook] | None = None,
) -> Gateway:
    resolved_llm_client = llm_client or create_llm_client()
    control_intent_classifier = _create_control_intent_classifier(resolved_llm_client)
    return Gateway(
        device_session_factory=create_device_session_factory(
            asr_client=asr_client,
            agent_client=agent_client,
            tts_client=tts_client,
            llm_client=resolved_llm_client,
            pipeline_config=pipeline_config,
            streaming_asr_factory=streaming_asr_factory,
            control_intent_classifier=control_intent_classifier,
        ),
        idle_timeout_s=_resolve_idle_timeout(idle_timeout_s),
        startup_hooks=[*_client_startup_hooks(agent_client, tts_client, control_intent_classifier), *(startup_hooks or [])],
    )


def create_gateway_from_config_files(
    *,
    asr_config_path: str | Path | None = None,
    agent_config_path: str | Path | None = None,
    llm_config_path: str | Path | None = None,
    tts_config_path: str | Path | None = None,
    pipeline_config: VoicePipelineConfig | None = None,
    idle_timeout_s: float | None | _UnsetIdleTimeout = _UNSET_IDLE_TIMEOUT,
) -> Gateway:
    asr_client = create_asr_client_from_config_file(asr_config_path)
    agent_client = create_agent_client_from_config_file(agent_config_path)
    llm_client = create_llm_client_from_config_file(_resolve_llm_config_path(llm_config_path, agent_config_path))
    tts_client = create_tts_client_from_config_file(tts_config_path)
    streaming_asr_factory = _create_streaming_asr_factory_from_config_file(asr_config_path)
    return create_gateway(
        asr_client=asr_client,
        agent_client=agent_client,
        tts_client=tts_client,
        llm_client=llm_client,
        pipeline_config=pipeline_config,
        streaming_asr_factory=streaming_asr_factory,
        idle_timeout_s=idle_timeout_s,
    )


def _resolve_idle_timeout(value: float | None | _UnsetIdleTimeout) -> float | None:
    if isinstance(value, _UnsetIdleTimeout):
        return _DEFAULT_GATEWAY_IDLE_TIMEOUT_S
    return value


def _resolve_llm_config_path(
    llm_config_path: str | Path | None,
    agent_config_path: str | Path | None,
) -> str | Path | None:
    if llm_config_path is not None:
        return llm_config_path
    if os.environ.get(LLM_CONFIG_ENV):
        return None
    return agent_config_path


def _client_startup_hooks(*clients: object) -> list[StartupHook]:
    hooks: list[StartupHook] = []
    for client in clients:
        starter = getattr(client, "start_background_tasks", None)
        if callable(starter):
            hooks.append(starter)
    return hooks


def _create_control_intent_classifier(llm_client: LlmClient | None) -> ControlIntentClassifier | None:
    if llm_client is None:
        return None
    provider = os.environ.get("PIXEL_SOUL_CONTROL_CLASSIFIER_PROVIDER", "local_minilm").strip().lower()
    if provider in {"", "off", "none", "false", "0"}:
        return None
    if provider in {"llm", "llm_client", "remote_llm"}:
        return ControlIntentClassifier(llm_client=llm_client)
    if provider in {"local_minilm", "minilm", "local"}:
        return ControlIntentClassifier(
            llm_client=llm_client,
            local_provider=LocalMiniLmControlIntentClassifier.from_env(),
            confidence_threshold=_env_float("PIXEL_SOUL_LOCAL_CLASSIFIER_CONFIDENCE_THRESHOLD", 0.75),
            fallback_llm=_env_enabled_default("PIXEL_SOUL_LOCAL_CLASSIFIER_FALLBACK_LLM", False),
        )
    return ControlIntentClassifier(llm_client=llm_client)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_enabled_default(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _create_streaming_asr_factory_from_config_file(path: str | Path | None) -> StreamingAsrSessionFactory | None:
    config = load_asr_client_config(path)
    if not _asr_streaming_enabled(config):
        return None
    if not _is_qwen3_api_provider(config):
        raise PipelineError("asr_failed", f"streaming ASR requires qwen3_api provider, got {config.provider}")

    qwen3_default = Qwen3ApiAsrConfig()
    streaming_default = Qwen3StreamingApiAsrConfig()
    client = Qwen3StreamingApiAsrClient(
        Qwen3StreamingApiAsrConfig(
            base_url=config.url or qwen3_default.base_url,
            language=config.language,
            timeout_s=config.timeout_s if config.timeout_s is not None else streaming_default.timeout_s,
        )
    )

    def factory(metadata: StreamingAsrMetadata) -> _Qwen3StreamingAsrSession:
        return _Qwen3StreamingAsrSession(client=client, metadata=metadata)

    return factory


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _asr_streaming_enabled(config: AsrClientConfig) -> bool:
    if config.streaming_enabled is not None:
        return config.streaming_enabled
    return _env_enabled("PIXEL_SOUL_ASR_STREAMING")


def _is_qwen3_api_provider(config: AsrClientConfig) -> bool:
    return config.provider.strip().lower() in {"qwen3_api", "qwen3-api", "qwen3_asr_api", "qwen3-asr-api"}


class _Qwen3StreamingAsrSession:
    """DeviceSession streaming 协议到 Qwen3-ASR HTTP streaming wrapper 的适配。"""

    def __init__(self, *, client: Qwen3StreamingApiAsrClient, metadata: StreamingAsrMetadata) -> None:
        self._client = client
        self._metadata = metadata
        self._provider_session_id: str | None = None
        self._last_partial_text = ""

    async def accept_audio(self, pcm: bytes) -> list[StreamingAsrEvent]:
        try:
            await self._ensure_started()
            assert self._provider_session_id is not None
            payload = await self._client.send_chunk(
                session_id=self._provider_session_id,
                pcm=pcm,
                audio_format=self._metadata.upload.audio_format,
            )
        except AsrError as exc:
            raise _pipeline_error_from_asr(exc) from exc
        return self._events_from_payload(payload, force_final=False)

    async def finish(self, *, reason: str | None) -> list[StreamingAsrEvent]:
        if self._provider_session_id is None:
            return []
        try:
            payload = await self._client.finish(session_id=self._provider_session_id)
            self._provider_session_id = None
        except AsrError as exc:
            raise _pipeline_error_from_asr(exc) from exc
        return self._events_from_payload(payload, force_final=True)

    async def close(self) -> None:
        if self._provider_session_id is None:
            return
        session_id = self._provider_session_id
        self._provider_session_id = None
        await self._client.cancel(session_id=session_id)

    async def _ensure_started(self) -> None:
        if self._provider_session_id is not None:
            return
        payload = await self._client.start()
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise PipelineError("asr_failed", "streaming ASR start response missing session_id")
        self._provider_session_id = session_id

    def _events_from_payload(self, payload: dict[str, object], *, force_final: bool) -> list[StreamingAsrEvent]:
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return []

        stripped = text.strip()
        if force_final or payload.get("final") is True:
            return [StreamingAsrEvent(event_type="final", text=stripped)]
        if stripped == self._last_partial_text:
            return []
        self._last_partial_text = stripped
        return [StreamingAsrEvent(event_type="partial", text=stripped)]


def _pipeline_error_from_asr(exc: AsrError) -> PipelineError:
    code = ASR_PROVIDER_BUSY if exc.code == ASR_PROVIDER_BUSY else "asr_failed"
    return PipelineError(code, exc.message)
