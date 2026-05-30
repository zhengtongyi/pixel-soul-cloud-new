from __future__ import annotations

import asyncio
import unittest

from cloud_new.clients.llm_client import LlmClientError, LlmRequest, LlmResponse
from cloud_new.clients.llm_client.errors import LLM_PROVIDER_TIMEOUT
from cloud_new.pipeline.control_intent_classifier import (
    CONTROL_PROBE_TIMEOUT_S,
    ControlIntentClassifier,
    parse_control_probe_reply,
)


class ControlIntentClassifierParserTests(unittest.TestCase):
    def test_valid_control_results_are_accepted(self) -> None:
        cases = [
            ('{"route":"control","control_id":"stop_output","text":"停止播放"}', "stop_output", "停止播放"),
            ('{"route":"control","control_id":"end_session","text":"结束会话"}', "end_session", "结束会话"),
            ('{"route":"control","control_id":"volume_up","text":"音量增大"}', "volume_up", "音量增大"),
            ('{"route":"control","control_id":"volume_down","text":"音量减小"}', "volume_down", "音量减小"),
        ]

        for payload, control_id, text in cases:
            with self.subTest(payload=payload):
                result = parse_control_probe_reply(payload)

                self.assertEqual(result.route, "control")
                self.assertEqual(result.control_id, control_id)
                self.assertEqual(result.text, text)

    def test_normal_and_uncertain_fallback_to_normal(self) -> None:
        for payload in [
            '{"route":"normal","control_id":null,"text":null}',
            '{"route":"uncertain","control_id":null,"text":null}',
        ]:
            with self.subTest(payload=payload):
                result = parse_control_probe_reply(payload)

                self.assertEqual(result.route, "normal")
                self.assertIsNone(result.control_id)
                self.assertIsNone(result.text)

    def test_invalid_or_untrusted_payload_fallbacks_to_normal(self) -> None:
        cases = [
            "not-json",
            '```json\n{"route":"control","control_id":"stop_output","text":"停止播放"}\n```',
            '{"route":"control","control_id":"reboot","text":"重启"}',
            '{"route":"control","control_id":"stop_output","text":"结束会话"}',
            '{"control_id":"stop_output","text":"停止播放"}',
        ]

        for payload in cases:
            with self.subTest(payload=payload):
                result = parse_control_probe_reply(payload)

                self.assertEqual(result.route, "normal")
                self.assertIsNone(result.control_id)
                self.assertIsNotNone(result.reason)


class ControlIntentClassifierCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_classifier_uses_llm_complete_with_openai_messages(self) -> None:
        llm_client = FakeLlmClient(reply='{"route":"control","control_id":"stop_output","text":"停止播放"}')
        classifier = ControlIntentClassifier(llm_client=llm_client)

        result = await classifier.classify(
            user_text="你先别说了",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.route, "control")
        self.assertEqual(len(llm_client.complete_requests), 1)
        request = llm_client.complete_requests[0]
        self.assertEqual(request.timeout_s, CONTROL_PROBE_TIMEOUT_S)
        self.assertEqual(request.trace_id, "trace_001")
        self.assertEqual(request.messages[0].role, "system")
        self.assertIn("JSON", request.messages[0].content)
        self.assertEqual(request.messages[1].role, "user")
        self.assertEqual(request.messages[1].content, "你先别说了")

    async def test_provider_error_and_timeout_fallback_to_normal(self) -> None:
        for exc in [LlmClientError("provider_error", "provider failed"), asyncio.TimeoutError()]:
            with self.subTest(exc=type(exc).__name__):
                classifier = ControlIntentClassifier(llm_client=FakeLlmClient(error=exc))

                result = await classifier.classify(
                    user_text="请你停一下",
                    device_id="device_001",
                    session_id="sess_001",
                    turn_id="turn_001",
                    trace_id=None,
                )

                self.assertEqual(result.route, "normal")
                self.assertIsNone(result.control_id)
                self.assertIsNotNone(result.reason)

    async def test_llm_provider_timeout_preserves_timeout_reason(self) -> None:
        classifier = ControlIntentClassifier(
            llm_client=FakeLlmClient(error=LlmClientError(LLM_PROVIDER_TIMEOUT, "llm request timed out"))
        )

        result = await classifier.classify(
            user_text="please stop for a moment",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id=None,
        )

        self.assertEqual(result.route, "normal")
        self.assertEqual(result.reason, "provider_timeout")


class FakeLlmClient:
    def __init__(self, *, reply: str = '{"route":"normal","control_id":null,"text":null}', error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.complete_requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.complete_requests.append(request)
        if self.error is not None:
            raise self.error
        return LlmResponse(text=self.reply, raw={})

    async def close(self) -> None:
        return None


if __name__ == "__main__":
    unittest.main()
