from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from cloud_new.app import DeviceAudioConfig, DeviceAudioStreamConfig, DeviceSession, Gateway
from cloud_new.app.factory import (
    _create_control_intent_classifier,
    create_device_session_factory,
    create_gateway,
    create_gateway_from_config_files,
)
from cloud_new.clients.asr_client import AsrClientConfig
from cloud_new.pipeline import VoicePipelineConfig


class AppFactoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_device_session_factory_creates_session_with_independent_pipeline(self) -> None:
        asr_client = object()
        agent_client = object()
        tts_client = object()
        llm_client = object()
        session_factory = create_device_session_factory(
            asr_client=asr_client,
            agent_client=agent_client,
            tts_client=tts_client,
            llm_client=llm_client,
            pipeline_config=VoicePipelineConfig(max_sentence_chars=80),
        )

        first = session_factory(
            device_id="device_aabbccddeeff",
            transport=FakeGatewayWebSocket([]),
            audio_config=DeviceAudioConfig(),
            idle_timeout_s=1.0,
        )
        second = session_factory(
            device_id="device_001122334455",
            transport=FakeGatewayWebSocket([]),
            audio_config=DeviceAudioConfig(
                input=DeviceAudioStreamConfig(format="wav"),
                output=DeviceAudioStreamConfig(sample_rate=24000, gain_db=6),
            ),
            idle_timeout_s=2.0,
        )

        self.assertIsInstance(first, DeviceSession)
        self.assertIsInstance(second, DeviceSession)
        self.assertIsNot(first._pipeline, second._pipeline)
        self.assertIs(first._pipeline._asr_client, asr_client)
        self.assertIs(second._pipeline._asr_client, asr_client)
        self.assertIs(first._pipeline._agent_client, agent_client)
        self.assertIs(first._pipeline._tts_client, tts_client)
        self.assertIs(first._control_intent_classifier._llm_client, llm_client)
        self.assertEqual(first._control_intent_classifier._confidence_threshold, 0.75)
        self.assertFalse(first._control_intent_classifier._fallback_llm)
        self.assertFalse(first._voice_stop_output_enabled)
        self.assertEqual(first.audio_config.input.format, "pcm_s16le")
        self.assertEqual(second.audio_config.input.format, "wav")
        self.assertEqual(second._pipeline._config.target_sample_rate, 24000)
        self.assertEqual(second._pipeline._config.target_gain_db, 6)

    async def test_device_session_factory_can_enable_voice_stop_output_for_legacy_devices(self) -> None:
        with patch.dict("os.environ", {"PIXEL_SOUL_ENABLE_VOICE_STOP_OUTPUT": "true"}, clear=True):
            session_factory = create_device_session_factory(
                asr_client=object(),
                agent_client=object(),
                tts_client=object(),
                llm_client=object(),
            )

        session = session_factory(
            device_id="device_aabbccddeeff",
            transport=FakeGatewayWebSocket([]),
            audio_config=DeviceAudioConfig(),
            idle_timeout_s=1.0,
        )

        self.assertTrue(session._voice_stop_output_enabled)

    async def test_control_classifier_defaults_to_local_threshold_without_llm_fallback(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            classifier = _create_control_intent_classifier(object())

        self.assertIsNotNone(classifier)
        self.assertIsNotNone(classifier._local_provider)
        self.assertEqual(classifier._confidence_threshold, 0.75)
        self.assertFalse(classifier._fallback_llm)

    async def test_control_classifier_env_can_explicitly_enable_llm_fallback(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "PIXEL_SOUL_LOCAL_CLASSIFIER_CONFIDENCE_THRESHOLD": "0.60",
                "PIXEL_SOUL_LOCAL_CLASSIFIER_FALLBACK_LLM": "true",
            },
            clear=True,
        ):
            classifier = _create_control_intent_classifier(object())

        self.assertIsNotNone(classifier)
        self.assertEqual(classifier._confidence_threshold, 0.60)
        self.assertTrue(classifier._fallback_llm)

    async def test_create_gateway_handles_session_start_with_factory_session(self) -> None:
        gateway = create_gateway(asr_client=object(), agent_client=object(), tts_client=object(), idle_timeout_s=0.01)
        ws = FakeGatewayWebSocket([session_start_payload()])

        await gateway.handle_device_ws(ws)

        self.assertIsInstance(gateway, Gateway)
        self.assertEqual(ws.sent_json[0]["type"], "session_start_ack")
        self.assertEqual(ws.sent_json[0]["client_id"], "device_aabbccddeeff")
        self.assertTrue(ws.closed)
        self.assertEqual(gateway.sessions, {})

    async def test_gateway_start_runs_startup_hooks_once(self) -> None:
        calls: list[str] = []
        with patch.dict("os.environ", {"PIXEL_SOUL_CONTROL_CLASSIFIER_PROVIDER": "off"}):
            gateway = create_gateway(
                asr_client=object(),
                agent_client=object(),
                tts_client=object(),
                startup_hooks=[lambda: calls.append("started")],
            )

        await gateway.start()
        await gateway.start()

        self.assertEqual(calls, ["started"])

    async def test_create_gateway_startup_hooks_include_agent_and_tts_clients(self) -> None:
        agent_client = StartableClient("agent")
        tts_client = StartableClient("tts")
        with patch.dict("os.environ", {"PIXEL_SOUL_CONTROL_CLASSIFIER_PROVIDER": "off"}):
            gateway = create_gateway(asr_client=object(), agent_client=agent_client, tts_client=tts_client)

        await gateway.start()

        self.assertEqual(agent_client.calls, ["agent"])
        self.assertEqual(tts_client.calls, ["tts"])

    async def test_create_gateway_startup_hooks_include_control_classifier(self) -> None:
        classifier = StartableClient("classifier")
        with patch("cloud_new.app.factory._create_control_intent_classifier", return_value=classifier):
            gateway = create_gateway(asr_client=object(), agent_client=object(), tts_client=object())

        await gateway.start()

        self.assertEqual(classifier.calls, ["classifier"])

    async def test_create_gateway_defaults_idle_timeout_to_45_seconds(self) -> None:
        gateway = create_gateway(asr_client=object(), agent_client=object(), tts_client=object())

        self.assertEqual(gateway._idle_timeout_s, 45.0)

    async def test_create_gateway_allows_explicit_none_idle_timeout(self) -> None:
        gateway = create_gateway(asr_client=object(), agent_client=object(), tts_client=object(), idle_timeout_s=None)

        self.assertIsNone(gateway._idle_timeout_s)

    async def test_create_gateway_from_config_files_uses_existing_client_factories(self) -> None:
        asr_client = object()
        agent_client = object()
        tts_client = object()
        asr_path = Path("asr.json")
        agent_path = Path("agent.json")
        tts_path = Path("tts.json")

        with (
            patch("cloud_new.app.factory.create_asr_client_from_config_file", return_value=asr_client) as create_asr,
            patch("cloud_new.app.factory.create_agent_client_from_config_file", return_value=agent_client) as create_agent,
            patch("cloud_new.app.factory.create_llm_client_from_config_file", return_value=object()) as create_llm,
            patch("cloud_new.app.factory.create_tts_client_from_config_file", return_value=tts_client) as create_tts,
            patch(
                "cloud_new.app.factory.load_asr_client_config",
                return_value=AsrClientConfig(provider="qwen3_api", streaming_enabled=False),
            ),
        ):
            gateway = create_gateway_from_config_files(
                asr_config_path=asr_path,
                agent_config_path=agent_path,
                tts_config_path=tts_path,
                pipeline_config=VoicePipelineConfig(max_sentence_chars=12),
                idle_timeout_s=3.0,
            )

        create_asr.assert_called_once_with(asr_path)
        create_agent.assert_called_once_with(agent_path)
        create_llm.assert_called_once_with(agent_path)
        create_tts.assert_called_once_with(tts_path)
        self.assertIsInstance(gateway, Gateway)

        session = gateway._device_session_factory(
            device_id="device_aabbccddeeff",
            transport=FakeGatewayWebSocket([]),
            audio_config=DeviceAudioConfig(),
            idle_timeout_s=3.0,
        )
        self.assertIs(session._pipeline._asr_client, asr_client)
        self.assertIs(session._pipeline._agent_client, agent_client)
        self.assertIs(session._pipeline._tts_client, tts_client)

    async def test_create_gateway_from_config_files_prefers_explicit_llm_config_path(self) -> None:
        asr_client = object()
        agent_client = object()
        tts_client = object()
        agent_path = Path("agent.json")
        llm_path = Path("llm.json")

        with (
            patch("cloud_new.app.factory.create_asr_client_from_config_file", return_value=asr_client),
            patch("cloud_new.app.factory.create_agent_client_from_config_file", return_value=agent_client),
            patch("cloud_new.app.factory.create_llm_client_from_config_file", return_value=object()) as create_llm,
            patch("cloud_new.app.factory.create_tts_client_from_config_file", return_value=tts_client),
        ):
            create_gateway_from_config_files(agent_config_path=agent_path, llm_config_path=llm_path)

        create_llm.assert_called_once_with(llm_path)

    async def test_create_gateway_from_config_files_prefers_llm_config_env_over_agent_fallback(self) -> None:
        agent_path = Path("agent.json")

        with (
            patch.dict("os.environ", {"PIXEL_SOUL_LLM_CONFIG": "llm-env.json"}),
            patch("cloud_new.app.factory.create_asr_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_agent_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_llm_client_from_config_file", return_value=object()) as create_llm,
            patch("cloud_new.app.factory.create_tts_client_from_config_file", return_value=object()),
        ):
            create_gateway_from_config_files(agent_config_path=agent_path)

        create_llm.assert_called_once_with(None)

    async def test_create_gateway_from_config_files_defaults_idle_timeout_to_45_seconds(self) -> None:
        with (
            patch("cloud_new.app.factory.create_asr_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_agent_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_llm_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_tts_client_from_config_file", return_value=object()),
        ):
            gateway = create_gateway_from_config_files()

        self.assertEqual(gateway._idle_timeout_s, 45.0)

    async def test_create_gateway_from_config_files_allows_explicit_none_idle_timeout(self) -> None:
        with (
            patch("cloud_new.app.factory.create_asr_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_agent_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_llm_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_tts_client_from_config_file", return_value=object()),
        ):
            gateway = create_gateway_from_config_files(idle_timeout_s=None)

        self.assertIsNone(gateway._idle_timeout_s)

    async def test_create_gateway_from_config_files_enables_streaming_asr_factory(self) -> None:
        asr_client = object()
        agent_client = object()
        tts_client = object()
        streaming_client = object()

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("cloud_new.app.factory.create_asr_client_from_config_file", return_value=asr_client),
            patch("cloud_new.app.factory.create_agent_client_from_config_file", return_value=agent_client),
            patch("cloud_new.app.factory.create_llm_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_tts_client_from_config_file", return_value=tts_client),
            patch(
                "cloud_new.app.factory.load_asr_client_config",
                return_value=AsrClientConfig(
                    provider="qwen3_api",
                    url="http://127.0.0.1:8001",
                    timeout_s=5,
                    streaming_enabled=True,
                ),
            ),
            patch("cloud_new.app.factory.Qwen3StreamingApiAsrClient", return_value=streaming_client) as streaming_cls,
        ):
            gateway = create_gateway_from_config_files()

        session = gateway._device_session_factory(
            device_id="device_aabbccddeeff",
            transport=FakeGatewayWebSocket([]),
            audio_config=DeviceAudioConfig(),
            idle_timeout_s=3.0,
        )
        self.assertIsInstance(session, DeviceSession)
        self.assertIsNotNone(session._streaming_asr_factory)
        streaming_cls.assert_called_once()

    async def test_create_gateway_from_config_files_disables_streaming_asr_factory_from_config(self) -> None:
        with (
            patch.dict("os.environ", {"PIXEL_SOUL_ASR_STREAMING": "1"}),
            patch("cloud_new.app.factory.create_asr_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_agent_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_llm_client_from_config_file", return_value=object()),
            patch("cloud_new.app.factory.create_tts_client_from_config_file", return_value=object()),
            patch(
                "cloud_new.app.factory.load_asr_client_config",
                return_value=AsrClientConfig(provider="qwen3_api", streaming_enabled=False),
            ),
            patch("cloud_new.app.factory.Qwen3StreamingApiAsrClient") as streaming_cls,
        ):
            gateway = create_gateway_from_config_files()

        session = gateway._device_session_factory(
            device_id="device_aabbccddeeff",
            transport=FakeGatewayWebSocket([]),
            audio_config=DeviceAudioConfig(),
            idle_timeout_s=3.0,
        )
        self.assertIsInstance(session, DeviceSession)
        streaming_cls.assert_not_called()


class FakeGatewayWebSocket:
    def __init__(self, incoming_json: list[object]) -> None:
        self.incoming_json = incoming_json
        self.sent_json: list[dict[str, object]] = []
        self.sent_binary: list[bytes] = []
        self.closed = False

    async def recv_json(self, timeout_s: float | None = None) -> object:
        if not self.incoming_json:
            raise EOFError("no more json")
        return self.incoming_json.pop(0)

    async def recv_frame(self, timeout_s: float | None = None) -> object:
        return await self.recv_json(timeout_s=timeout_s)

    async def recv_binary(self) -> bytes:
        return b""

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent_json.append(payload)

    async def send_binary(self, payload: bytes) -> None:
        self.sent_binary.append(payload)

    async def close(self) -> None:
        self.closed = True


class StartableClient:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[str] = []

    def start_background_tasks(self) -> None:
        self.calls.append(self.name)


def session_start_payload() -> dict[str, object]:
    return {
        "type": "session_start",
        "protocol_version": "ai-session-ws/1",
        "client_id": "device_aabbccddeeff",
        "input_media_config": {
            "media_type": "audio",
            "format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
            "bits_per_sample": 16,
        },
        "output_media_config": {
            "media_type": "audio",
            "format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
            "bits_per_sample": 16,
        },
    }


if __name__ == "__main__":
    unittest.main()
