from __future__ import annotations

import asyncio
import os
import unittest
import wave
from pathlib import Path
from typing import Callable

from cloud_new.app import DeviceAudioConfig, DeviceAudioStreamConfig, DeviceSession
from cloud_new.audio.endpoint_detector import AudioEndpointDecision
from cloud_new.clients.agent_client import create_agent_client_from_config_file, load_agent_client_config
from cloud_new.clients.asr_client import create_asr_client_from_config_file, load_asr_client_config
from cloud_new.clients.tts_client import create_tts_client_from_config_file, load_tts_client_config
from cloud_new.pipeline import VoicePipeline, VoicePipelineConfig


REAL_SMOKE_ENV = "PIXEL_SOUL_SESSION_REAL_SMOKE"
MAIN_WAV_ENV = "PIXEL_SOUL_ASR_SMOKE_WAV"
CLIENT_ID = "real-smoke-device"


def _real_smoke_enabled() -> bool:
    return os.environ.get(REAL_SMOKE_ENV) == "1"


class DeviceSessionRealSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        if not _real_smoke_enabled():
            self.skipTest(f"set {REAL_SMOKE_ENV}=1 to run real ai-session smoke")

    async def test_real_audio_turn_uses_ai_session_ws1_path(self) -> None:
        audio_path = audio_path_from_env(MAIN_WAV_ENV)
        audio_config = audio_config_from_path(audio_path)
        bundle = await RealSessionBundle.create(audio_config=audio_config)
        running: asyncio.Task[None] | None = None

        try:
            running = asyncio.create_task(bundle.session.run(session_start_payload(audio_config=audio_config)))
            session_id = await wait_for_session_start_ack(bundle.transport)

            bundle.transport.push_binary(audio_path.read_bytes())
            await wait_until(
                lambda: bundle.transport.has_json_type("turn_done") or bool(bundle.transport.error_codes()),
                timeout_s=120.0,
            )

            self.assertEqual(bundle.transport.error_codes(), [])
            self.assertTrue(bundle.transport.has_json_type("turn_new"))
            self.assertTrue(bundle.transport.has_json_type("output_text"))
            self.assertTrue(bundle.transport.has_json_type("turn_done"))
            self.assertTrue(bundle.transport.binary)
            self.assertFalse(any(payload.get("type") == "event" for payload in bundle.transport.json))

            bundle.transport.push_json({"type": "session_close", "session_id": session_id, "reason": "client_request"})
            await wait_until(lambda: running is not None and running.done(), timeout_s=30.0)
        finally:
            await bundle.close(running if running is not None and not running.done() else None)


class RealSessionBundle:
    def __init__(
        self,
        *,
        session: DeviceSession,
        transport: RecordingTransport,
        asr_client: object,
        agent_client: object,
        tts_client: object,
    ) -> None:
        self.session = session
        self.transport = transport
        self._clients = [asr_client, agent_client, tts_client]

    @classmethod
    async def create(cls, *, audio_config: DeviceAudioConfig) -> RealSessionBundle:
        _require_real_configs()
        asr_client = create_asr_client_from_config_file()
        agent_client = create_agent_client_from_config_file()
        tts_client = create_tts_client_from_config_file()
        pipeline = VoicePipeline(
            asr_client=asr_client,
            agent_client=agent_client,
            tts_client=tts_client,
            config=VoicePipelineConfig(
                target_audio_format=audio_config.output.format,
                target_sample_rate=audio_config.output.sample_rate,
                target_channels=audio_config.output.channels,
            ),
        )
        transport = RecordingTransport()
        session = DeviceSession(
            device_id=CLIENT_ID,
            pipeline=pipeline,
            transport=transport,
            audio_config=audio_config,
            endpoint_detector_factory=OneShotEndpointDetectorFactory(),
        )
        return cls(
            session=session,
            transport=transport,
            asr_client=asr_client,
            agent_client=agent_client,
            tts_client=tts_client,
        )

    async def close(self, running: asyncio.Task[None] | None = None) -> None:
        await self.session.close()
        if running is not None:
            await running
        for client in self._clients:
            close = getattr(client, "close", None)
            if close is None:
                continue
            result = close()
            if hasattr(result, "__await__"):
                await result


class RecordingTransport:
    def __init__(self) -> None:
        self.json: list[dict[str, object]] = []
        self.binary: list[bytes] = []
        self.closed = False
        self._frames_in: asyncio.Queue[dict[str, object] | bytes | None] = asyncio.Queue()

    def push_json(self, payload: dict[str, object]) -> None:
        self._frames_in.put_nowait(payload)

    def push_binary(self, payload: bytes) -> None:
        self._frames_in.put_nowait(payload)

    async def recv_frame(self, timeout_s: float | None = None) -> dict[str, object] | bytes:
        if timeout_s is None:
            payload = await self._frames_in.get()
        else:
            payload = await asyncio.wait_for(self._frames_in.get(), timeout=timeout_s)
        if payload is None:
            raise EOFError("websocket closed")
        return payload

    async def recv_json(self, timeout_s: float | None = None) -> dict[str, object]:
        payload = await self.recv_frame(timeout_s=timeout_s)
        if not isinstance(payload, dict):
            raise ConnectionError("JSON frame must be text")
        return payload

    async def recv_binary(self) -> bytes:
        payload = await self.recv_frame()
        if not isinstance(payload, bytes):
            raise ConnectionError("audio frame must be binary")
        return payload

    async def send_json(self, payload: dict[str, object]) -> None:
        self.json.append(payload)

    async def send_binary(self, payload: bytes) -> None:
        self.binary.append(payload)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._frames_in.put_nowait(None)

    def has_json_type(self, message_type: str) -> bool:
        return any(payload.get("type") == message_type for payload in self.json)

    def error_codes(self) -> list[object]:
        return [payload["code"] for payload in self.json if payload.get("type") == "error"]


class OneShotEndpointDetectorFactory:
    def __call__(self, config: DeviceAudioStreamConfig) -> "OneShotEndpointDetector":
        return OneShotEndpointDetector()


class OneShotEndpointDetector:
    def __init__(self) -> None:
        self.seen_audio = False

    def accept_audio(self, pcm: bytes) -> AudioEndpointDecision:
        if self.seen_audio:
            return AudioEndpointDecision()
        self.seen_audio = True
        return AudioEndpointDecision(is_speech=True, endpoint=True)

    def reset_for_next_utterance(self) -> None:
        self.seen_audio = False

    def close(self) -> None:
        pass


def _require_real_configs() -> None:
    asr_config = load_asr_client_config()
    agent_config = load_agent_client_config()
    tts_config = load_tts_client_config()
    if asr_config.provider.strip().lower() in {"mock", "mock_asr", "mock-asr"}:
        raise unittest.SkipTest("ASR config must use a real provider")
    if agent_config.provider.strip().lower() in {"mock", "mock_agent", "mock-agent"}:
        raise unittest.SkipTest("Agent config must use a real provider")
    if tts_config.provider.strip().lower() in {"mock", "mock_tts", "mock-tts"}:
        raise unittest.SkipTest("TTS config must use a real provider")


def session_start_payload(*, audio_config: DeviceAudioConfig) -> dict[str, object]:
    return {
        "type": "session_start",
        "protocol_version": "ai-session-ws/1",
        "client_id": CLIENT_ID,
        "trace_id": "real-start",
        "input_media_config": _media_config_json(audio_config.input),
        "output_media_config": _media_config_json(audio_config.output),
    }


def _media_config_json(config: DeviceAudioStreamConfig) -> dict[str, object]:
    return {
        "media_type": "audio",
        "format": config.format,
        "sample_rate": config.sample_rate,
        "channels": config.channels,
        "bits_per_sample": config.bits_per_sample,
    }


def audio_config_from_path(path: Path) -> DeviceAudioConfig:
    output = DeviceAudioStreamConfig(
        format="pcm_s16le",
        sample_rate=int(os.environ.get("PIXEL_SOUL_SESSION_OUTPUT_SAMPLE_RATE", "16000")),
        channels=1,
        bits_per_sample=16,
    )
    if path.suffix.lower() == ".pcm":
        return DeviceAudioConfig(
            input=DeviceAudioStreamConfig(
                format="pcm_s16le",
                sample_rate=int(os.environ.get("PIXEL_SOUL_SESSION_PCM_SAMPLE_RATE", "24000")),
                channels=int(os.environ.get("PIXEL_SOUL_SESSION_PCM_CHANNELS", "1")),
                bits_per_sample=int(os.environ.get("PIXEL_SOUL_SESSION_PCM_BITS", "16")),
            ),
            output=output,
        )
    with wave.open(str(path), "rb") as wav:
        return DeviceAudioConfig(
            input=DeviceAudioStreamConfig(
                format="wav",
                sample_rate=wav.getframerate(),
                channels=wav.getnchannels(),
                bits_per_sample=wav.getsampwidth() * 8,
            ),
            output=output,
        )


def audio_path_from_env(env_name: str) -> Path:
    raw_path = os.environ.get(env_name)
    if not raw_path:
        raise unittest.SkipTest(f"{env_name} is required for real session smoke")
    path = Path(raw_path)
    if not path.is_file():
        raise AssertionError(f"smoke audio not found: {path}")
    return path


async def wait_for_session_start_ack(transport: RecordingTransport) -> str:
    await wait_until(lambda: transport.has_json_type("session_start_ack"))
    ack = next(payload for payload in transport.json if payload.get("type") == "session_start_ack")
    return str(ack["session_id"])


async def wait_until(predicate: Callable[[], bool], *, timeout_s: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition was not reached before timeout")


if __name__ == "__main__":
    unittest.main()
