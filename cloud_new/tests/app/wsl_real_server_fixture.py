from __future__ import annotations

import argparse
import asyncio
import json
import socket
from collections.abc import AsyncIterator
from contextlib import suppress

from cloud_new.app.device_session import DeviceAudioConfig, DeviceSession, DeviceWebSocketTransport, StreamingAsrEvent, StreamingAsrMetadata
from cloud_new.app.gateway import Gateway
from cloud_new.app.server import run_server
from cloud_new.clients.agent_client import AgentProviderInfo, AgentRequest, AgentResult, AgentStreamEvent, AgentTiming
from cloud_new.clients.asr_client import AsrProviderInfo, AsrRequest, AsrResult, AsrTiming
from cloud_new.clients.llm_client import LlmMessage, LlmRequest, LlmResponse
from cloud_new.clients.tts_client import TtsAudioRef, TtsProviderInfo, TtsRequest, TtsResult, TtsTiming
from cloud_new.pipeline.control_intent_classifier import ControlIntentClassifier
from cloud_new.pipeline.voice_pipeline import PipelineError, VoicePipeline, VoicePipelineConfig


LONG_STOP_TEXT = (
    "\u6211\u4e0d\u662f\u8981\u8ba8\u8bba\u505c\u6b62\u8fd9\u4e2a\u8bcd\u7684\u542b\u4e49\uff0c"
    "\u4f60\u73b0\u5728\u5148\u522b\u7ee7\u7eed\u8bf4\u4e86\uff0c\u505c\u4e00\u4e0b\uff0c"
    "\u540e\u9762\u6211\u518d\u95ee\u4f60\u3002"
)


def build_gateway(*, idle_timeout_s: float, gap_final_timeout_s: float) -> Gateway:
    asr_client = ScriptedAsrClient()
    agent_client = ScriptedAgentClient()
    tts_client = ScriptedTtsClient()
    llm_client = ScriptedLlmClient()
    streaming_asr_factory = ScriptedStreamingAsrFactory()
    classifier = ControlIntentClassifier(llm_client=llm_client, timeout_s=1.0)

    def session_factory(
        *,
        device_id: str,
        transport: DeviceWebSocketTransport,
        audio_config: DeviceAudioConfig,
        idle_timeout_s: float | None,
    ) -> DeviceSession:
        pipeline = VoicePipeline(
            asr_client=asr_client,
            agent_client=agent_client,
            tts_client=tts_client,
            config=VoicePipelineConfig(
                target_audio_format=audio_config.output.format,
                target_sample_rate=audio_config.output.sample_rate,
                target_channels=audio_config.output.channels,
                target_gain_db=audio_config.output.gain_db,
                max_sentence_chars=20,
            ),
        )
        return DeviceSession(
            device_id=device_id,
            pipeline=pipeline,
            transport=transport,
            audio_config=audio_config,
            idle_timeout_s=idle_timeout_s,
            input_audio_gap_final_timeout_s=gap_final_timeout_s,
            streaming_asr_factory=streaming_asr_factory,
            control_intent_classifier=classifier,
        )

    return Gateway(device_session_factory=session_factory, idle_timeout_s=idle_timeout_s)


class ScriptedStreamingAsrFactory:
    def __call__(self, metadata: StreamingAsrMetadata) -> "ScriptedStreamingAsrSession":
        return ScriptedStreamingAsrSession()


class ScriptedStreamingAsrSession:
    async def accept_audio(self, pcm: bytes) -> list[StreamingAsrEvent]:
        if pcm.startswith(b"NOFINAL"):
            return []
        if pcm.startswith(b"NOISE"):
            raise PipelineError("audio_noise_transcript", "scripted noise")
        return [StreamingAsrEvent(event_type="final", text=_transcript_for_pcm(pcm))]

    async def finish(self, *, reason: str | None) -> list[StreamingAsrEvent]:
        return []

    async def close(self) -> None:
        return None


def _transcript_for_pcm(pcm: bytes) -> str:
    if pcm.startswith(b"STOP"):
        return "stop"
    if pcm.startswith(b"LLM_STOP"):
        return LONG_STOP_TEXT
    if pcm.startswith(b"END"):
        return "bye"
    if pcm.startswith(b"BUSY"):
        return "busy"
    return "hello"


class ScriptedAsrClient:
    async def transcribe(self, request: AsrRequest) -> AsrResult:
        return AsrResult(
            transcript="hello",
            segments=[],
            confidence=1.0,
            timing=AsrTiming(started_at_ms=0, ended_at_ms=1, latency_ms=1),
            provider_info=AsrProviderInfo(provider="scripted"),
        )


class ScriptedAgentClient:
    async def run(self, request: AgentRequest) -> AgentResult:
        return AgentResult(
            text="server reply.",
            timing=AgentTiming(started_at_ms=0, ended_at_ms=1, latency_ms=1),
            provider_info=AgentProviderInfo(provider="scripted"),
        )

    async def stream(self, request: AgentRequest) -> AsyncIterator[AgentStreamEvent]:
        if request.user_text == "busy":
            yield AgentStreamEvent(event_type="delta", delta="blocking reply")
        else:
            yield AgentStreamEvent(event_type="delta", delta="server reply")
        yield AgentStreamEvent(event_type="done", full_text="server reply")

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        return None


class ScriptedTtsClient:
    async def synthesize(self, request: TtsRequest) -> TtsResult:
        if request.text.startswith("blocking"):
            await asyncio.Future()
        return TtsResult(
            audio=TtsAudioRef(
                bytes_data=b"\x00\x00\x01\x00",
                format="pcm_s16le",
                sample_rate=16000,
                channels=1,
                bit_depth=16,
            ),
            timing=TtsTiming(started_at_ms=0, ended_at_ms=1, latency_ms=1),
            provider_info=TtsProviderInfo(provider="scripted"),
        )

    async def stream_synthesize(self, request: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        result = await self.synthesize(request)
        yield result.audio

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        return None


class ScriptedLlmClient:
    async def complete(self, request: LlmRequest) -> LlmResponse:
        user_text = _last_user_text(request.messages)
        if user_text == LONG_STOP_TEXT:
            return LlmResponse(
                text='{"route":"control","control_id":"stop_output","text":"\\u505c\\u6b62\\u64ad\\u653e"}',
                raw={},
            )
        return LlmResponse(text='{"route":"normal","control_id":null,"text":null}', raw={})

    async def close(self) -> None:
        return None


def _last_user_text(messages: list[LlmMessage]) -> str:
    for message in reversed(messages):
        if message.role == "user":
            return message.content
    return ""


async def main_async() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--idle-timeout-s", type=float, default=0.35)
    parser.add_argument("--gap-final-timeout-s", type=float, default=0.05)
    args = parser.parse_args()

    gateway = build_gateway(idle_timeout_s=args.idle_timeout_s, gap_final_timeout_s=args.gap_final_timeout_s)
    server_task = asyncio.create_task(run_server(gateway, host=args.host, port=args.port))
    await _wait_until_port_ready(args.port)
    print(json.dumps({"event": "ready", "host": args.host, "port": args.port}), flush=True)
    with suppress(asyncio.CancelledError):
        await server_task


async def _wait_until_port_ready(port: int, *, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            await asyncio.sleep(0.05)
    raise RuntimeError(f"server port {port} is not ready")


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
