from __future__ import annotations

import asyncio
import unittest

from cloud_new.clients.llm_client import LlmClientError, LlmRequest, LlmResponse
from cloud_new.clients.llm_client.errors import LLM_PROVIDER_TIMEOUT
from cloud_new.pipeline.control_intent_classifier import (
    CONTROL_PROBE_TIMEOUT_S,
    ControlIntentClassifier,
    ControlProbeResult,
    parse_control_probe_reply,
)


class ControlIntentClassifierParserTests(unittest.TestCase):
    def test_valid_four_class_results_are_accepted(self) -> None:
        cases = [
            ('{"intent":"normal","control_action":null,"confidence":0.93}', "normal", None, None),
            ('{"intent":"stop_output","control_action":null,"confidence":0.94}', "stop_output", "stop_output", None),
            ('{"intent":"end_session","control_action":null,"confidence":0.95}', "end_session", "end_session", None),
            ('{"intent":"control","control_action":"volume_up","confidence":0.96}', "control", "volume_up", "volume_up"),
            ('{"intent":"control","control_action":"volume_down","confidence":0.97}', "control", "volume_down", "volume_down"),
        ]

        for payload, intent, control_id, control_action in cases:
            with self.subTest(payload=payload):
                result = parse_control_probe_reply(payload)

                self.assertEqual(result.intent, intent)
                self.assertEqual(result.control_id, control_id)
                self.assertEqual(result.control_action, control_action)
                self.assertEqual(result.confidence, json_confidence(payload))

    def test_invalid_or_untrusted_payload_fallbacks_to_normal(self) -> None:
        cases = [
            "not-json",
            '```json\n{"intent":"stop_output","control_action":null,"confidence":1}\n```',
            '{"intent":"reboot","control_action":null,"confidence":0.9}',
            '{"intent":"control","control_action":null,"confidence":0.9}',
            '{"intent":"stop_output","control_action":"volume_up","confidence":0.9}',
        ]

        for payload in cases:
            with self.subTest(payload=payload):
                result = parse_control_probe_reply(payload)

                self.assertEqual(result.intent, "normal")
                self.assertIsNone(result.control_id)
                self.assertIsNotNone(result.reason)

    def test_legacy_llm_payload_is_still_accepted(self) -> None:
        result = parse_control_probe_reply('{"route":"control","control_id":"stop_output","text":"停止播放"}')

        self.assertEqual(result.intent, "stop_output")
        self.assertEqual(result.control_id, "stop_output")


class ControlIntentClassifierCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_classifier_high_confidence_short_circuits_llm(self) -> None:
        llm_client = FakeLlmClient()
        classifier = ControlIntentClassifier(
            llm_client=llm_client,
            local_provider=FakeLocalProvider(
                ControlProbeResult(
                    route="control",
                    control_id="end_session",
                    text="结束会话",
                    intent="end_session",
                    confidence=0.91,
                )
            ),
        )

        result = await classifier.classify(
            user_text="bye bye。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "end_session")
        self.assertEqual(result.control_id, "end_session")
        self.assertEqual(llm_client.complete_requests, [])

    async def test_local_classifier_low_confidence_defaults_to_normal_without_llm(self) -> None:
        llm_client = FakeLlmClient(reply='{"intent":"stop_output","control_action":null,"confidence":0.99}')
        classifier = ControlIntentClassifier(
            llm_client=llm_client,
            local_provider=FakeLocalProvider(
                ControlProbeResult(
                    route="control",
                    control_id="stop_output",
                    text="停止播放",
                    intent="stop_output",
                    confidence=0.74,
                )
            ),
        )

        result = await classifier.classify(
            user_text="先停一下。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "normal")
        self.assertEqual(result.reason, "local_low_confidence")
        self.assertEqual(result.confidence, 0.74)
        self.assertEqual(llm_client.complete_requests, [])

    async def test_local_classifier_known_asr_short_error_defaults_to_normal(self) -> None:
        llm_client = FakeLlmClient(reply='{"intent":"control","control_action":"previous","confidence":0.99}')
        classifier = ControlIntentClassifier(
            llm_client=llm_client,
            local_provider=FakeLocalProvider(
                ControlProbeResult(
                    route="control",
                    control_id="previous",
                    text="上一首",
                    intent="control",
                    control_action="previous",
                    confidence=0.91,
                )
            ),
            fallback_llm=True,
        )

        result = await classifier.classify(
            user_text="照。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "normal")
        self.assertEqual(result.reason, "asr_hard_negative")
        self.assertEqual(result.confidence, 0.91)
        self.assertEqual(llm_client.complete_requests, [])

    async def test_local_classifier_short_ambiguous_control_text_defaults_to_normal(self) -> None:
        llm_client = FakeLlmClient(reply='{"intent":"control","control_action":"previous","confidence":0.99}')
        classifier = ControlIntentClassifier(
            llm_client=llm_client,
            local_provider=FakeLocalProvider(
                ControlProbeResult(
                    route="control",
                    control_id="previous",
                    text="上一首",
                    intent="control",
                    control_action="previous",
                    confidence=0.95,
                )
            ),
            fallback_llm=True,
        )

        result = await classifier.classify(
            user_text="上。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "normal")
        self.assertEqual(result.reason, "short_control_text")
        self.assertEqual(llm_client.complete_requests, [])

    async def test_local_classifier_clear_short_control_text_is_allowed(self) -> None:
        classifier = ControlIntentClassifier(
            llm_client=FakeLlmClient(),
            local_provider=FakeLocalProvider(
                ControlProbeResult(
                    route="control",
                    control_id="pause",
                    text="暂停",
                    intent="control",
                    control_action="pause",
                    confidence=0.95,
                )
            ),
        )

        result = await classifier.classify(
            user_text="暂停。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "control")
        self.assertEqual(result.control_action, "pause")

    async def test_local_classifier_control_action_uses_stricter_confidence(self) -> None:
        classifier = ControlIntentClassifier(
            llm_client=FakeLlmClient(),
            local_provider=FakeLocalProvider(
                ControlProbeResult(
                    route="control",
                    control_id="next",
                    text="下一首",
                    intent="control",
                    control_action="next",
                    confidence=0.80,
                )
            ),
        )

        result = await classifier.classify(
            user_text="下一首。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "normal")
        self.assertEqual(result.reason, "local_low_confidence")
        self.assertEqual(result.confidence, 0.80)

    async def test_local_classifier_error_defaults_to_normal_without_llm(self) -> None:
        llm_client = FakeLlmClient(reply='{"intent":"end_session","control_action":null,"confidence":0.99}')
        classifier = ControlIntentClassifier(
            llm_client=llm_client,
            local_provider=FakeLocalProvider(error=RuntimeError("model missing")),
        )

        result = await classifier.classify(
            user_text="拜拜。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "normal")
        self.assertEqual(result.reason, "model_error")
        self.assertEqual(llm_client.complete_requests, [])

    async def test_local_classifier_low_confidence_can_explicitly_fallback_to_llm(self) -> None:
        llm_client = FakeLlmClient(reply='{"intent":"stop_output","control_action":null,"confidence":0.99}')
        classifier = ControlIntentClassifier(
            llm_client=llm_client,
            local_provider=FakeLocalProvider(
                ControlProbeResult(
                    route="control",
                    control_id="stop_output",
                    text="停止播放",
                    intent="stop_output",
                    confidence=0.40,
                )
            ),
            fallback_llm=True,
        )

        result = await classifier.classify(
            user_text="先停一下。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "stop_output")
        self.assertEqual(len(llm_client.complete_requests), 1)

    async def test_classifier_uses_llm_complete_with_openai_messages(self) -> None:
        llm_client = FakeLlmClient(reply='{"intent":"control","control_action":"volume_down","confidence":0.99}')
        classifier = ControlIntentClassifier(llm_client=llm_client)

        result = await classifier.classify(
            user_text="声音小一点。",
            device_id="device_001",
            session_id="sess_001",
            turn_id="turn_001",
            trace_id="trace_001",
        )

        self.assertEqual(result.intent, "control")
        self.assertEqual(result.control_id, "volume_down")
        request = llm_client.complete_requests[0]
        self.assertEqual(request.timeout_s, CONTROL_PROBE_TIMEOUT_S)
        self.assertEqual(request.trace_id, "trace_001")
        self.assertEqual(request.messages[0].role, "system")
        self.assertIn("intent", request.messages[0].content)
        self.assertEqual(request.messages[1].role, "user")
        self.assertEqual(request.messages[1].content, "声音小一点。")

    async def test_provider_error_and_timeout_fallback_to_normal(self) -> None:
        for exc in [LlmClientError("provider_error", "provider failed"), asyncio.TimeoutError()]:
            with self.subTest(exc=type(exc).__name__):
                classifier = ControlIntentClassifier(llm_client=FakeLlmClient(error=exc))

                result = await classifier.classify(
                    user_text="请你停一下。",
                    device_id="device_001",
                    session_id="sess_001",
                    turn_id="turn_001",
                    trace_id=None,
                )

                self.assertEqual(result.intent, "normal")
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

        self.assertEqual(result.intent, "normal")
        self.assertEqual(result.reason, "provider_timeout")


class FakeLocalProvider:
    def __init__(self, result: ControlProbeResult | None = None, *, error: Exception | None = None) -> None:
        self.result = result
        self.error = error

    def classify(self, user_text: str) -> ControlProbeResult:
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


class FakeLlmClient:
    def __init__(
        self,
        *,
        reply: str = '{"intent":"normal","control_action":null,"confidence":0.99}',
        error: Exception | None = None,
    ) -> None:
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


def json_confidence(payload: str) -> float | None:
    if '"confidence":0.93' in payload:
        return 0.93
    if '"confidence":0.94' in payload:
        return 0.94
    if '"confidence":0.95' in payload:
        return 0.95
    if '"confidence":0.96' in payload:
        return 0.96
    if '"confidence":0.97' in payload:
        return 0.97
    return None


if __name__ == "__main__":
    unittest.main()
