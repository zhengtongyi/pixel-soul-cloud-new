from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

from cloud_new.app import DeviceAudioConfig, DeviceSession, Gateway
from cloud_new.app.device_session import _DEFAULT_ASR_TEXT_TIMEOUT_S
from cloud_new.app.protocol_errors import ProtocolFrameError
from cloud_new.app.server import _idle_timeout_from_env
from cloud_new.app.device_session import StreamingAsrEvent
from cloud_new.audio.endpoint_detector import AudioEndpointDecision
from cloud_new.pipeline.voice_pipeline import PipelineError
from cloud_new.tests.app.test_device_session import (
    BlockingTextPipeline,
    FakeEndpointDetector,
    FakeEndpointDetectorFactory,
    FakePipeline,
    FakeStreamingAsrFactory,
    FakeStreamingAsrSession,
    FakeTransport,
    audio_chunk,
    wait_until,
)


class AiSessionProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_accepts_session_start_and_binds_client_id(self) -> None:
        factory = FakeSessionFactory()
        ws = FakeGatewayWebSocket([session_start_payload(client_id="client_001")])
        gateway = Gateway(device_session_factory=factory)

        await gateway.handle_device_ws(ws)

        self.assertEqual(factory.created_device_ids, ["client_001"])
        self.assertEqual(factory.sessions[0].run_payloads[0]["type"], "session_start")
        self.assertEqual(factory.sessions[0].audio_config.input.sample_rate, 16000)
        self.assertEqual(factory.sessions[0].audio_config.output.sample_rate, 16000)

    async def test_gateway_rejects_old_connect_first_frame_with_protocol_close(self) -> None:
        factory = FakeSessionFactory()
        ws = FakeGatewayWebSocket(
            [
                {
                    "type": "connect",
                    "device_id": "device_aabbccddeeff",
                    "input_audio_config": legacy_audio_config(),
                    "output_audio_config": legacy_audio_config(),
                }
            ]
        )
        gateway = Gateway(device_session_factory=factory)

        await gateway.handle_device_ws(ws)

        self.assertEqual(factory.sessions, [])
        self.assertEqual(
            ws.sent_json,
            [
                {
                    "type": "error",
                    "code": "expected_session_start",
                    "message": "first message must be session_start",
                    "retryable": False,
                    "scope": "connection",
                },
                {
                    "type": "session_close",
                    "reason": "protocol_error",
                },
            ],
        )
        self.assertTrue(ws.closed)

    async def test_gateway_rejects_missing_client_id_as_invalid_session_start(self) -> None:
        factory = FakeSessionFactory()
        payload = session_start_payload(client_id="client_001")
        payload.pop("client_id")
        ws = FakeGatewayWebSocket([payload])
        gateway = Gateway(device_session_factory=factory)

        await gateway.handle_device_ws(ws)

        self.assertEqual(factory.sessions, [])
        self.assertEqual(ws.sent_json[0]["code"], "invalid_session_start")
        self.assertFalse(ws.sent_json[0]["retryable"])
        self.assertEqual(ws.sent_json[0]["scope"], "connection")
        self.assertEqual(ws.sent_json[1]["type"], "session_close")
        self.assertEqual(ws.sent_json[1]["reason"], "protocol_error")
        self.assertNotIn("session_id", ws.sent_json[1])
        self.assertTrue(ws.closed)

    async def test_gateway_protocol_frame_error_closes_without_session_id(self) -> None:
        factory = FakeSessionFactory()
        ws = ProtocolErrorGatewayWebSocket(ProtocolFrameError("invalid_json", "JSON frame is invalid"))
        gateway = Gateway(device_session_factory=factory)

        await gateway.handle_device_ws(ws)

        self.assertEqual(factory.sessions, [])
        self.assertEqual(ws.sent_json[0]["type"], "error")
        self.assertEqual(ws.sent_json[0]["code"], "invalid_json")
        self.assertEqual(ws.sent_json[0]["scope"], "connection")
        self.assertEqual(ws.sent_json[1], {"type": "session_close", "reason": "protocol_error"})
        self.assertTrue(ws.closed)

    async def test_gateway_session_create_failed_does_not_leak_exception_details(self) -> None:
        exception_message = "secret token abc, endpoint https://internal.example, C:\\private\\path"
        factory = FailingSessionFactory(RuntimeError(exception_message))
        ws = FakeGatewayWebSocket([session_start_payload(client_id="client_001")])
        gateway = Gateway(device_session_factory=factory)

        with self.assertLogs("cloud_new.app.gateway", level="ERROR") as logs:
            await gateway.handle_device_ws(ws)

        self.assertEqual(
            ws.sent_json,
            [
                {
                    "type": "error",
                    "code": "session_create_failed",
                    "message": "session create failed",
                    "retryable": False,
                    "scope": "connection",
                },
                {
                    "type": "session_close",
                    "reason": "protocol_error",
                },
            ],
        )
        self.assertTrue(any("failed to create device session" in message for message in logs.output))
        serialized = str(ws.sent_json)
        for forbidden in ["secret", "token", "endpoint", "internal.example", "C:\\private", exception_message]:
            self.assertNotIn(forbidden, serialized)
        self.assertTrue(ws.closed)

    async def test_session_start_sends_ack_and_starts_session(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="client_001", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001", trace_id="start")))

        await wait_until(lambda: len(transport.json) >= 1)

        ack = transport.json[0]
        self.assertEqual(ack["type"], "session_start_ack")
        self.assertTrue(ack["accepted"])
        self.assertEqual(ack["client_id"], "client_001")
        self.assertEqual(ack["trace_id"], "start")
        self.assertIsInstance(ack["session_id"], str)
        self.assertEqual(session.snapshot().active_session_id, ack["session_id"])
        self.assertNotIn("connect_ack", [payload.get("type") for payload in transport.json])
        self.assertNotIn("hello_ack", [payload.get("type") for payload in transport.json])
        await close_session(session, running)

    async def test_wake_start_is_accepted_without_ack_or_turn(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(wake_chunks=[audio_chunk(kind="wake_greeting", text="unused")])
        session = DeviceSession(device_id="client_001", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)
        session_id = str(transport.json[0]["session_id"])

        transport.push_json(
            {
                "type": "wake_start",
                "session_id": session_id,
                "trace_id": "wake",
                "reason": "wake_word",
                "cold_start_warmup": True,
            }
        )
        await asyncio.sleep(0.05)

        self.assertEqual(len(transport.json), 1)
        self.assertEqual(pipeline.wake_calls, 0)
        self.assertEqual(session.snapshot().current_turn_id, None)
        self.assertEqual(transport.binary, [])
        await close_session(session, running)

    async def test_ai_session_rejects_old_active_messages_with_protocol_close(self) -> None:
        old_messages: list[dict[str, object]] = [
            {"type": "hello"},
            {"type": "audio"},
            {"type": "audio_stream_start"},
            {"type": "audio_stream_end"},
            {"type": "cancel"},
            {"type": "end"},
            {"type": "connect"},
            {"type": "connect_ack"},
            {"type": "hello_ack"},
            {"type": "session_ended"},
            {"type": "disconnect"},
            {"type": "asr_partial"},
            {"type": "asr_final"},
            {"type": "turn_cancelled"},
            {"type": "reply_text"},
            {"type": "ping"},
            {"type": "pong"},
        ]
        for message in old_messages:
            with self.subTest(message_type=message["type"]):
                transport = FakeTransport()
                session = DeviceSession(device_id="client_001", pipeline=FakePipeline(), transport=transport)
                running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
                await wait_until(lambda: len(transport.json) >= 1)
                session_id = str(transport.json[0]["session_id"])

                payload = {**message, "session_id": session_id, "trace_id": "old"}
                transport.push_json(payload)
                await wait_until(lambda: running.done())

                errors = [payload for payload in transport.json if payload.get("type") == "error"]
                closes = [payload for payload in transport.json if payload.get("type") == "session_close"]
                self.assertEqual([payload.get("code") for payload in errors], ["unsupported_message_type"])
                self.assertEqual(errors[0]["scope"], "connection")
                self.assertEqual(errors[0]["session_id"], session_id)
                self.assertEqual([payload.get("reason") for payload in closes], ["protocol_error"])
                self.assertEqual(closes[0]["session_id"], session_id)
                self.assertTrue(transport.closed)
                await running

    async def test_direct_binary_pcm_creates_turn_new_output_text_and_turn_done(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(text_chunks=[audio_chunk(kind="reply", text="ok")])
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello")]
        )
        detector = FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])
        session = DeviceSession(
            device_id="client_001",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: any(payload.get("type") == "turn_done" for payload in transport.json))

        message_types = [payload.get("type") for payload in transport.json]
        self.assertIn("turn_new", message_types)
        self.assertIn("output_text", message_types)
        self.assertIn("turn_done", message_types)
        self.assertNotIn("error", message_types)
        self.assertFalse(any(payload.get("event") == "asr_final" for payload in transport.json))
        turn_new = next(payload for payload in transport.json if payload.get("type") == "turn_new")
        output_text = next(payload for payload in transport.json if payload.get("type") == "output_text")
        turn_done = next(payload for payload in transport.json if payload.get("type") == "turn_done")
        self.assertEqual(turn_new["data"]["text"], "hello")
        self.assertEqual(output_text["text"], "ok")
        self.assertEqual(output_text["turn_id"], turn_new["turn_id"])
        self.assertEqual(turn_done["turn_id"], turn_new["turn_id"])
        self.assertEqual(transport.binary, [b"\x00\x00"])
        await close_session(session, running)

    async def test_ai_session_does_not_emit_asr_partial_for_streaming_input(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(
            accept_events=[[StreamingAsrEvent(event_type="partial", text="hel")]]
        )
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(),
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([FakeEndpointDetector([AudioEndpointDecision(endpoint=False)])]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await asyncio.sleep(0.05)

        self.assertEqual([payload.get("type") for payload in transport.json], ["session_start_ack"])
        await close_session(session, running)

    async def test_empty_transcript_does_not_emit_turn_done_and_later_pcm_can_start_turn(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(text_chunks=[audio_chunk(kind="reply", text="ok")])
        stream_session = FakeStreamingAsrSession(
            finish_error=PipelineError("audio_empty_transcript", "ASR returned empty transcript")
        )
        second_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello")]
        )
        detector = FakeEndpointDetector([AudioEndpointDecision(endpoint=True), AudioEndpointDecision(endpoint=True)])
        session = DeviceSession(
            device_id="client_001",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, second_stream, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: stream_session.finish_reasons == ["server_vad_endpoint"])
        await asyncio.sleep(0.05)

        self.assertEqual([payload.get("type") for payload in transport.json], ["session_start_ack"])
        self.assertEqual(session.snapshot().active_session_id, transport.json[0]["session_id"])

        transport.push_binary(b"\x02\x00")
        await wait_until(lambda: any(payload.get("type") == "turn_new" for payload in transport.json))
        await wait_until(lambda: any(payload.get("type") == "turn_done" for payload in transport.json))

        message_types = [payload.get("type") for payload in transport.json]
        self.assertEqual(message_types.count("turn_new"), 1)
        self.assertEqual(message_types.count("turn_done"), 1)
        self.assertEqual(second_stream.finish_reasons, ["server_vad_endpoint"])
        self.assertEqual(pipeline.text_calls, 1)
        await close_session(session, running)

    async def test_no_final_endpoint_does_not_emit_turn_or_turn_done(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(finish_events=[])
        detector = FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(text_chunks=[audio_chunk(kind="reply", text="unused")]),
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: stream_session.finish_reasons == ["server_vad_endpoint"])
        await asyncio.sleep(0.05)

        self.assertEqual([payload.get("type") for payload in transport.json], ["session_start_ack"])
        self.assertEqual(session.snapshot().active_session_id, transport.json[0]["session_id"])
        self.assertEqual(session.snapshot().current_turn_id, None)
        await close_session(session, running)

    async def test_noise_transcript_does_not_emit_turn_done(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(
            finish_error=PipelineError("audio_noise_transcript", "ASR returned noise")
        )
        detector = FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(text_chunks=[audio_chunk(kind="reply", text="unused")]),
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: stream_session.finish_reasons == ["server_vad_endpoint"])
        await asyncio.sleep(0.05)

        self.assertEqual([payload.get("type") for payload in transport.json], ["session_start_ack"])
        self.assertEqual(session.snapshot().active_session_id, transport.json[0]["session_id"])
        await close_session(session, running)

    async def test_no_voice_timeout_sends_session_close(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession()
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(),
            transport=transport,
            asr_text_timeout_s=0.01,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([FakeEndpointDetector([AudioEndpointDecision(endpoint=False)])]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: running.done())

        closes = [payload for payload in transport.json if payload.get("type") == "session_close"]
        self.assertEqual([payload.get("reason") for payload in closes], ["no_voice_timeout"])
        self.assertEqual(closes[0]["session_id"], transport.json[0]["session_id"])
        self.assertTrue(transport.closed)

    async def test_no_final_endpoint_does_not_reset_no_voice_timeout(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(finish_events=[])
        second_stream = FakeStreamingAsrSession(finish_events=[])
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(),
            transport=transport,
            audio_stream_idle_timeout_s=None,
            asr_text_timeout_s=0.08,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, second_stream, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory(
                [
                    FakeEndpointDetector(
                        [
                            AudioEndpointDecision(endpoint=True),
                            AudioEndpointDecision(endpoint=True),
                        ]
                    )
                ]
            ),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        try:
            await wait_until(lambda: len(transport.json) >= 1)

            transport.push_binary(b"\x01\x00")
            await wait_until(lambda: stream_session.finish_reasons == ["server_vad_endpoint"])
            await asyncio.sleep(0.05)
            transport.push_binary(b"\x02\x00")
            await wait_until(lambda: running.done(), timeout_s=0.06)

            closes = [payload for payload in transport.json if payload.get("type") == "session_close"]
            self.assertEqual([payload.get("reason") for payload in closes], ["no_voice_timeout"])
            self.assertEqual(closes[0]["session_id"], transport.json[0]["session_id"])
        finally:
            await close_session(session, running)

    async def test_ignorable_asr_error_does_not_reset_no_voice_timeout(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(
            finish_error=PipelineError("audio_noise_transcript", "ASR returned noise")
        )
        second_stream = FakeStreamingAsrSession(finish_events=[])
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(),
            transport=transport,
            audio_stream_idle_timeout_s=None,
            asr_text_timeout_s=0.08,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, second_stream, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory(
                [
                    FakeEndpointDetector(
                        [
                            AudioEndpointDecision(endpoint=True),
                            AudioEndpointDecision(endpoint=True),
                        ]
                    )
                ]
            ),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        try:
            await wait_until(lambda: len(transport.json) >= 1)

            transport.push_binary(b"\x01\x00")
            await wait_until(lambda: stream_session.finish_reasons == ["server_vad_endpoint"])
            await asyncio.sleep(0.05)
            transport.push_binary(b"\x02\x00")
            await wait_until(lambda: running.done(), timeout_s=0.06)

            closes = [payload for payload in transport.json if payload.get("type") == "session_close"]
            self.assertEqual([payload.get("reason") for payload in closes], ["no_voice_timeout"])
            self.assertEqual(closes[0]["session_id"], transport.json[0]["session_id"])
        finally:
            await close_session(session, running)

    async def test_valid_final_resets_no_voice_timeout_for_next_input_window(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(text_chunks=[audio_chunk(kind="reply", text="ok")])
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello")],
            finish_delay_s=0.05,
        )
        session = DeviceSession(
            device_id="client_001",
            pipeline=pipeline,
            transport=transport,
            asr_text_timeout_s=0.12,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: any(payload.get("type") == "turn_done" for payload in transport.json))
        await asyncio.sleep(0.08)

        self.assertFalse(running.done())
        self.assertFalse(any(payload.get("reason") == "no_voice_timeout" for payload in transport.json))
        await close_session(session, running)

    async def test_turn_queue_full_sends_server_busy_without_turn_new(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello")]
        )
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(text_chunks=[audio_chunk(kind="reply", text="unused")]),
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])]),
        )
        session._voice_jobs = RejectingVoiceQueue()  # type: ignore[assignment]
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: any(payload.get("code") == "server_busy" for payload in transport.json))
        await asyncio.sleep(0.05)

        message_types = [payload.get("type") for payload in transport.json]
        error = next(payload for payload in transport.json if payload.get("code") == "server_busy")
        self.assertEqual(error["type"], "error")
        self.assertTrue(error["retryable"])
        self.assertEqual(error["scope"], "session")
        self.assertNotIn("turn_id", error)
        self.assertNotIn("turn_new", message_types)
        self.assertNotIn("turn_done", message_types)
        self.assertFalse(transport.closed)
        self.assertEqual(session.snapshot().active_session_id, transport.json[0]["session_id"])
        self.assertIsNone(session.snapshot().current_turn_id)
        await close_session(session, running)

    async def test_turn_replacement_discards_old_output_without_turn_cancelled(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextWithReplyPipeline(transcript="unused")
        first_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello one")]
        )
        second_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello two")]
        )
        session = DeviceSession(
            device_id="client_001",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([first_stream, second_stream, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory(
                [
                    FakeEndpointDetector(
                        [
                            AudioEndpointDecision(endpoint=True),
                            AudioEndpointDecision(endpoint=True),
                        ]
                    ),
                ]
            ),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        transport.push_binary(b"\x02\x00")
        await wait_until(lambda: len([payload for payload in transport.json if payload.get("type") == "turn_new"]) == 2)
        pipeline.release.set()
        await wait_until(lambda: any(payload.get("type") == "turn_done" for payload in transport.json))

        turn_new_messages = [payload for payload in transport.json if payload.get("type") == "turn_new"]
        output_texts = [payload for payload in transport.json if payload.get("type") == "output_text"]
        turn_done = next(payload for payload in transport.json if payload.get("type") == "turn_done")
        self.assertEqual(turn_new_messages[0]["data"]["text"], "hello one")
        self.assertEqual(turn_new_messages[1]["data"]["text"], "hello two")
        self.assertEqual(len(output_texts), 1)
        self.assertEqual(output_texts[0]["turn_id"], turn_new_messages[1]["turn_id"])
        self.assertEqual(turn_done["turn_id"], turn_new_messages[1]["turn_id"])
        self.assertFalse(any(payload.get("event") == "turn_cancelled" for payload in transport.json))
        await close_session(session, running)

    async def test_control_text_does_not_emit_device_control_event(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="暂停")]
        )
        detector = FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(),
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: any(payload.get("type") == "turn_done" for payload in transport.json))

        self.assertFalse(any(payload.get("event") == "device_control" for payload in transport.json))
        self.assertFalse(any(payload.get("type") == "event" for payload in transport.json))
        await close_session(session, running)

    async def test_voice_end_session_sends_session_close_and_closes(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="bye")]
        )
        detector = FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])
        session = DeviceSession(
            device_id="client_001",
            pipeline=FakePipeline(),
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: running.done())

        closes = [payload for payload in transport.json if payload.get("type") == "session_close"]
        self.assertEqual([payload.get("reason") for payload in closes], ["client_request"])
        self.assertEqual(closes[0]["session_id"], transport.json[0]["session_id"])
        self.assertTrue(transport.closed)

    async def test_session_close_from_client_closes_without_disconnect(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="client_001", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)
        session_id = str(transport.json[0]["session_id"])

        transport.push_json({"type": "session_close", "session_id": session_id, "reason": "client_request"})
        await wait_until(lambda: running.done())

        self.assertTrue(transport.closed)
        self.assertIsNone(session.snapshot().active_session_id)
        self.assertNotIn("disconnect", [payload.get("type") for payload in transport.json])
        await running

    async def test_session_close_session_id_mismatch_keeps_session_active(self) -> None:
        cases: list[dict[str, object]] = [
            {"type": "session_close", "reason": "client_request"},
            {"type": "session_close", "session_id": "", "reason": "client_request"},
            {"type": "session_close", "session_id": "sess_other", "reason": "client_request"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                transport = FakeTransport()
                pipeline = FakePipeline()
                session = DeviceSession(device_id="client_001", pipeline=pipeline, transport=transport)
                running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
                await wait_until(lambda: len(transport.json) >= 1)
                session_id = str(transport.json[0]["session_id"])

                transport.push_json(payload)
                await wait_until(lambda: any(item.get("code") == "session_id_mismatch" for item in transport.json))
                await asyncio.sleep(0.05)

                errors = [item for item in transport.json if item.get("type") == "error"]
                closes = [item for item in transport.json if item.get("type") == "session_close"]
                self.assertEqual([item.get("code") for item in errors], ["session_id_mismatch"])
                self.assertEqual(errors[0]["scope"], "session")
                self.assertEqual(errors[0]["session_id"], session_id)
                self.assertEqual(closes, [])
                self.assertFalse(transport.closed)
                self.assertEqual(session.snapshot().active_session_id, session_id)
                await close_session(session, running)

    async def test_post_session_protocol_frame_error_closes_with_active_session_id(self) -> None:
        for code, message in [
            ("invalid_json", "JSON frame is invalid"),
            ("invalid_json", "JSON frame must be an object"),
            ("invalid_frame_type", "WebSocket frame must be text JSON or binary audio"),
        ]:
            with self.subTest(message=message):
                transport = ProtocolErrorTransport(ProtocolFrameError(code, message))
                session = DeviceSession(device_id="client_001", pipeline=FakePipeline(), transport=transport)
                running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
                await wait_until(lambda: running.done())
                await running

                session_id = str(transport.json[0]["session_id"])
                errors = [item for item in transport.json if item.get("type") == "error"]
                closes = [item for item in transport.json if item.get("type") == "session_close"]
                self.assertEqual([item.get("code") for item in errors], [code])
                self.assertEqual(errors[0]["scope"], "connection")
                self.assertEqual(errors[0]["session_id"], session_id)
                self.assertEqual([item.get("reason") for item in closes], ["protocol_error"])
                self.assertEqual(closes[0]["session_id"], session_id)
                self.assertTrue(transport.closed)

    async def test_input_audio_idle_timeout_sends_session_close(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="client_001", pipeline=FakePipeline(), transport=transport, idle_timeout_s=0.01)
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))

        await wait_until(lambda: running.done())

        closes = [payload for payload in transport.json if payload.get("type") == "session_close"]
        self.assertEqual([payload.get("reason") for payload in closes], ["input_audio_idle_timeout"])
        self.assertEqual(closes[0]["session_id"], transport.json[0]["session_id"])
        self.assertTrue(transport.closed)

    async def test_wake_start_busy_uses_server_busy_without_closing_session(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello")]
        )
        detector = FakeEndpointDetector([AudioEndpointDecision(endpoint=True)])
        session = DeviceSession(
            device_id="client_001",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(session_start_payload(client_id="client_001")))
        await wait_until(lambda: len(transport.json) >= 1)
        session_id = str(transport.json[0]["session_id"])

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        transport.push_json({"type": "wake_start", "session_id": session_id, "cold_start_warmup": True})
        await wait_until(lambda: any(payload.get("code") == "server_busy" for payload in transport.json))

        error = next(payload for payload in transport.json if payload.get("code") == "server_busy")
        self.assertEqual(error["type"], "error")
        self.assertTrue(error["retryable"])
        self.assertEqual(error["scope"], "session")
        self.assertFalse(transport.closed)
        await close_session(session, running)

    def test_default_timeouts_are_45_seconds(self) -> None:
        self.assertEqual(_DEFAULT_ASR_TEXT_TIMEOUT_S, 45.0)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_idle_timeout_from_env(), 45.0)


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


class ProtocolErrorGatewayWebSocket(FakeGatewayWebSocket):
    def __init__(self, error: ProtocolFrameError) -> None:
        super().__init__([])
        self.error = error

    async def recv_json(self, timeout_s: float | None = None) -> object:
        raise self.error


class FakeSessionFactory:
    def __init__(self) -> None:
        self.sessions: list[FakeSession] = []

    @property
    def created_device_ids(self) -> list[str]:
        return [session.device_id for session in self.sessions]

    def __call__(
        self,
        *,
        device_id: str,
        transport: FakeGatewayWebSocket,
        audio_config: DeviceAudioConfig,
        idle_timeout_s: float | None,
    ) -> "FakeSession":
        session = FakeSession(device_id=device_id, audio_config=audio_config)
        self.sessions.append(session)
        return session


class FailingSessionFactory:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def __call__(
        self,
        *,
        device_id: str,
        transport: FakeGatewayWebSocket,
        audio_config: DeviceAudioConfig,
        idle_timeout_s: float | None,
    ) -> "FakeSession":
        raise self.exc


class FakeSession:
    def __init__(self, *, device_id: str, audio_config: DeviceAudioConfig) -> None:
        self.device_id = device_id
        self.audio_config = audio_config
        self.run_payloads: list[dict[str, object]] = []
        self.closed = False

    async def run(self, payload: dict[str, object]) -> None:
        self.run_payloads.append(payload)

    async def close(self, *, reason: str | None = None) -> None:
        self.closed = True


class ProtocolErrorTransport(FakeTransport):
    def __init__(self, error: ProtocolFrameError) -> None:
        super().__init__()
        self.error = error

    async def recv_frame(self, timeout_s: float | None = None) -> dict[str, object] | bytes:
        raise self.error


class RejectingVoiceQueue:
    def empty(self) -> bool:
        return True

    async def get(self) -> None:
        await asyncio.Future()

    def put_nowait(self, item: object) -> None:
        raise asyncio.QueueFull


class BlockingTextWithReplyPipeline(BlockingTextPipeline):
    async def run_text_turn(self, **kwargs: object) -> None:
        self.text_calls += 1
        self.text_started.set()
        await self.release.wait()
        send_reply_text = kwargs.get("send_reply_text")
        if send_reply_text is not None:
            await send_reply_text("late", kind="reply", chunk_index=1)  # type: ignore[misc]
        await kwargs["send_chunk"](audio_chunk(kind="reply", text="late"))  # type: ignore[misc]


async def close_session(session: DeviceSession, running: asyncio.Task[None]) -> None:
    await session.close()
    await running


def session_start_payload(*, client_id: str = "client_001", trace_id: str = "trace") -> dict[str, object]:
    return {
        "type": "session_start",
        "protocol_version": "ai-session-ws/1",
        "client_id": client_id,
        "trace_id": trace_id,
        "input_media_config": media_config(),
        "output_media_config": media_config(),
    }


def media_config() -> dict[str, object]:
    return {
        "media_type": "audio",
        "format": "pcm_s16le",
        "sample_rate": 16000,
        "channels": 1,
        "bits_per_sample": 16,
    }


def legacy_audio_config() -> dict[str, object]:
    return {
        "format": "pcm_s16le",
        "sample_rate": 16000,
        "channels": 1,
        "bits_per_sample": 16,
    }


if __name__ == "__main__":
    unittest.main()
