from __future__ import annotations

import asyncio
import unittest
from collections.abc import Callable

from cloud_new.app import DeviceAudioConfig, DeviceAudioStreamConfig, DeviceSession
from cloud_new.app.device_session import StreamingAsrEvent, StreamingAsrMetadata
from cloud_new.audio.endpoint_detector import AudioEndpointDecision
from cloud_new.pipeline import AudioTurnInput, PipelineAudioChunk, PipelineError, derive_agent_session_key


SESSION_ID = "sess_1"
TURN_ID = "turn_1"


class DeviceSessionAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_ack_uses_bound_audio_config(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            audio_config=DeviceAudioConfig(input=DeviceAudioStreamConfig(format="wav"), output=DeviceAudioStreamConfig(gain_db=6)),
        )

        running = asyncio.create_task(session.run(connect_payload(trace_id="t")))
        await wait_until(lambda: len(transport.json) >= 1)

        self.assertEqual(transport.json[0]["type"], "connect_ack")
        self.assertEqual(transport.json[0]["input_audio_config"]["format"], "wav")
        self.assertEqual(transport.json[0]["output_audio_config"]["format"], "pcm_s16le")
        self.assertEqual(transport.json[0]["output_audio_config"]["gain_db"], 6)
        self.assertIsNone(session.snapshot().active_session_id)
        self.assertEqual(pipeline.wake_calls, 0)
        await close_session(session, running)

    async def test_connect_failure_closes_connection(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)

        await session.run({"type": "connect", "device_id": "other"})

        self.assertEqual(error_codes(transport), ["device_id_mismatch"])
        self.assertTrue(transport.closed)
        self.assertIsNone(session.snapshot().active_session_id)

    async def test_hello_starts_once_and_sends_wake_audio(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(wake_chunks=[audio_chunk(kind="wake_greeting", text="hi")])
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=True, trace_id="wake"))
        await wait_until(lambda: len(transport.json) >= 5)
        transport.push_json(hello_payload(cold_start_warmup=True, trace_id="dup"))
        await wait_until(lambda: len(transport.json) >= 6)

        self.assertEqual(pipeline.wake_calls, 1)
        self.assertEqual(json_types(transport), ["connect_ack", "event", "hello_ack", "event", "event", "hello_ack"])
        self.assertEqual(transport.json[1]["session_id"], SESSION_ID)
        self.assertEqual(transport.json[2]["session_id"], SESSION_ID)
        self.assertEqual(transport.json[3]["event"], "reply_text")
        self.assertEqual(transport.json[3]["session_id"], SESSION_ID)
        self.assertEqual(transport.json[3]["data"]["kind"], "wake_greeting")
        self.assertEqual(transport.json[3]["data"]["text"], "hi")
        self.assertEqual(transport.json[4]["event"], "wake_done")
        self.assertEqual(transport.binary, [b"\x00\x00"])
        self.assertFalse(transport.json[5]["started"])
        await close_session(session, running)

    async def test_hello_requires_device_session_id(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json({"type": "hello", "cold_start_warmup": False})
        await wait_until(lambda: "invalid_hello" in error_codes(transport))

        self.assertIsNone(session.snapshot().active_session_id)
        await close_session(session, running)

    async def test_hello_session_id_mismatch_returns_error(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(hello_payload(session_id="sess_other", cold_start_warmup=False))
        await wait_until(lambda: "session_id_mismatch" in error_codes(transport))

        self.assertEqual(session.snapshot().active_session_id, SESSION_ID)
        self.assertEqual(transport.json[-1]["session_id"], "sess_other")
        await close_session(session, running)

    async def test_audio_turn_sends_reply_text_binary_and_turn_done(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(
            transcript="hello",
            text_chunks=[
                audio_chunk(kind="reply", text="ok"),
                audio_chunk(kind="reply", text="next", chunk_index=2, pcm_bytes=b"\x01\x02"),
            ],
        )
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        session_id = session.snapshot().active_session_id
        agent_key = derive_agent_session_key("dev", session_id or "")

        transport.push_json(audio_metadata(trace_id="turn"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        self.assertEqual(pipeline.transcribe_calls, 1)
        self.assertEqual(pipeline.text_calls, 1)
        reply_texts = [payload for payload in transport.json if payload.get("event") == "reply_text"]
        self.assertEqual(len(reply_texts), 2)
        self.assertEqual(session_id, SESSION_ID)
        self.assertEqual(reply_texts[0]["session_id"], SESSION_ID)
        self.assertEqual(reply_texts[0]["turn_id"], TURN_ID)
        self.assertEqual(reply_texts[0]["data"]["text"], "ok")
        self.assertEqual(reply_texts[1]["data"]["chunk_index"], 2)
        self.assertEqual(reply_texts[1]["data"]["text"], "next")
        self.assertEqual(transport.binary, [b"\x00\x00", b"\x01\x02"])
        self.assertEqual(transport.json[-1]["event"], "turn_done")
        self.assertEqual(transport.json[-1]["turn_id"], TURN_ID)
        self.assertNotIn(agent_key, repr(transport.json))
        await close_session(session, running)

    async def test_audio_stream_accepts_mixed_text_and_binary_frames(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        stream_session = FakeStreamingAsrSession(
            accept_events=[
                [StreamingAsrEvent(event_type="partial", text="你")],
                [StreamingAsrEvent(event_type="partial", text="你好")],
            ],
            finish_events=[StreamingAsrEvent(event_type="final", text="你好")],
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload(trace_id="stream"))
        transport.push_binary(b"\x01\x00")
        transport.push_binary(b"\x02\x00")
        transport.push_json(audio_stream_end_payload())
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        asr_events = [payload for payload in transport.json if payload.get("event") in {"asr_partial", "asr_final"}]
        self.assertEqual([payload["event"] for payload in asr_events], ["asr_partial", "asr_partial", "asr_final"])
        self.assertEqual(asr_events[-1]["stream_id"], "stream_1")
        self.assertEqual(asr_events[-1]["data"]["user_text"], "你好")
        self.assertEqual(stream_session.audio, [b"\x01\x00", b"\x02\x00"])
        self.assertEqual(pipeline.text_calls, 1)
        await close_session(session, running)

    async def test_audio_stream_final_sends_reply_text_and_binary_pcm(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(
            text_chunks=[audio_chunk(kind="reply", text="ok")],
        )
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello")]
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload(trace_id="stream"))
        transport.push_binary(b"\x01\x00")
        transport.push_json(audio_stream_end_payload())
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        self.assertEqual(pipeline.text_calls, 1)
        self.assertEqual(transport.json[-1]["event"], "turn_done")
        self.assertNotIn("audio_chunk", json_types(transport))
        reply_text = next(payload for payload in transport.json if payload.get("event") == "reply_text")
        self.assertEqual(reply_text["data"]["text"], "ok")
        self.assertEqual(reply_text["turn_id"], TURN_ID)
        self.assertEqual(transport.binary, [b"\x00\x00"])
        await close_session(session, running)

    async def test_audio_stream_server_vad_endpoint_finishes_without_audio_stream_end(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(text_chunks=[audio_chunk(kind="reply", text="ok")])
        first_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="hello")]
        )
        second_stream = FakeStreamingAsrSession()
        detector = FakeEndpointDetector(
            [
                AudioEndpointDecision(is_speech=True),
                AudioEndpointDecision(is_speech=False, endpoint=True),
                AudioEndpointDecision(is_speech=True),
            ]
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([first_stream, second_stream]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload(trace_id="stream"))
        transport.push_binary(b"\x01\x00")
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        self.assertEqual(first_stream.audio, [b"\x01\x00", b"\x00\x00"])
        self.assertEqual(first_stream.finish_reasons, ["server_vad_endpoint"])
        self.assertEqual(pipeline.text_calls, 1)
        self.assertEqual(detector.reset_calls, 1)
        self.assertEqual(transport.json[-1]["event"], "turn_done")

        transport.push_binary(b"\x02\x00")
        await wait_until(lambda: second_stream.audio == [b"\x02\x00"])

        self.assertEqual(error_codes(transport), [])
        await close_session(session, running)

    async def test_audio_stream_server_vad_endpoint_with_no_final_sends_turn_done(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(text_chunks=[audio_chunk(kind="reply", text="unused")])
        first_stream = FakeStreamingAsrSession(finish_events=[])
        second_stream = FakeStreamingAsrSession()
        detector = FakeEndpointDetector([AudioEndpointDecision(is_speech=False, endpoint=True)])
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([first_stream, second_stream]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload(trace_id="stream"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        self.assertEqual(first_stream.finish_reasons, ["server_vad_endpoint"])
        self.assertEqual(pipeline.text_calls, 0)
        self.assertEqual(transport.json[-1]["event"], "turn_done")
        self.assertEqual(transport.json[-1]["turn_id"], TURN_ID)
        await close_session(session, running)

    async def test_audio_stream_empty_transcript_endpoint_keeps_stream_active(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(text_chunks=[audio_chunk(kind="reply", text="unused")])
        first_stream = FakeStreamingAsrSession(
            finish_error=PipelineError("audio_empty_transcript", "ASR returned empty transcript")
        )
        second_stream = FakeStreamingAsrSession()
        detector = FakeEndpointDetector([AudioEndpointDecision(is_speech=False, endpoint=True), AudioEndpointDecision(is_speech=True)])
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([first_stream, second_stream]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload(trace_id="stream"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        transport.push_binary(b"\x01\x00")
        await wait_until(lambda: second_stream.audio == [b"\x01\x00"])

        self.assertEqual(pipeline.text_calls, 0)
        self.assertEqual(detector.reset_calls, 1)
        self.assertEqual(error_codes(transport), [])
        self.assertEqual(first_stream.finish_reasons, ["server_vad_endpoint"])
        await close_session(session, running)

    async def test_audio_stream_server_vad_endpoint_supports_multiple_utterances(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(text_chunks=[audio_chunk(kind="reply", text="ok")])
        first_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="第一句")]
        )
        second_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="第二句")]
        )
        detector = FakeEndpointDetector(
            [
                AudioEndpointDecision(is_speech=True),
                AudioEndpointDecision(endpoint=True),
                AudioEndpointDecision(is_speech=True),
                AudioEndpointDecision(endpoint=True),
            ]
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([first_stream, second_stream, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload(trace_id="stream"))
        transport.push_binary(b"\x01\x00")
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: [payload.get("event") for payload in transport.json].count("turn_done") == 1)
        transport.push_binary(b"\x02\x00")
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: [payload.get("event") for payload in transport.json].count("turn_done") == 2)

        self.assertEqual(first_stream.finish_reasons, ["server_vad_endpoint"])
        self.assertEqual(second_stream.finish_reasons, ["server_vad_endpoint"])
        self.assertEqual(pipeline.text_calls, 2)
        final_texts = [
            payload["data"]["text"]
            for payload in transport.json
            if payload.get("event") == "asr_final"
        ]
        self.assertEqual(final_texts, ["第一句", "第二句"])
        await close_session(session, running)

    async def test_busy_audio_stream_server_vad_stop_final_cancels_running_voice_job(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="太吵了")]
        )
        detector = FakeEndpointDetector(
            [
                AudioEndpointDecision(is_speech=True),
                AudioEndpointDecision(endpoint=True),
            ]
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json(audio_stream_start_payload(turn_id="turn_stop", stream_id="stream_stop", trace_id="stop"))
        transport.push_binary(b"\x01\x00")
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: transport.json[-1].get("event") == "turn_cancelled")

        self.assertEqual(stream_session.finish_reasons, ["server_vad_endpoint"])
        self.assertTrue(pipeline.cancel_requested)
        self.assertEqual(transport.json[-1]["reason"], "stop_text")
        self.assertEqual(transport.json[-1]["turn_id"], current_turn_id)
        self.assertEqual(transport.json[-1]["stream_id"], "stream_stop")
        self.assertEqual(transport.json[-1]["data"]["user_text"], "太吵了")
        await close_session(session, running)

    async def test_busy_audio_stream_server_vad_frequent_non_stop_finals_do_not_cancel_or_queue(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        first_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="请你给我讲一个很长很长的故事")]
        )
        second_stream = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="等一下我换个问题")]
        )
        detector = FakeEndpointDetector(
            [
                AudioEndpointDecision(is_speech=True),
                AudioEndpointDecision(endpoint=True),
                AudioEndpointDecision(is_speech=True),
                AudioEndpointDecision(endpoint=True),
            ]
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([first_stream, second_stream, FakeStreamingAsrSession()]),
            endpoint_detector_factory=FakeEndpointDetectorFactory([detector]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json(audio_stream_start_payload(turn_id="turn_busy", stream_id="stream_busy", trace_id="busy"))
        transport.push_binary(b"\x01\x00")
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: [payload.get("event") for payload in transport.json].count("asr_final") == 1)
        transport.push_binary(b"\x02\x00")
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: [payload.get("event") for payload in transport.json].count("asr_final") == 2)
        await asyncio.sleep(0.05)

        self.assertEqual(first_stream.finish_reasons, ["server_vad_endpoint"])
        self.assertEqual(second_stream.finish_reasons, ["server_vad_endpoint"])
        self.assertFalse(pipeline.cancel_requested)
        self.assertEqual(pipeline.text_calls, 1)
        self.assertNotIn("turn_cancelled", [payload.get("event") for payload in transport.json])
        self.assertEqual(session.snapshot().current_turn_id, current_turn_id)
        await close_session(session, running)

    async def test_control_only_sends_device_control_without_tts(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(transcript="stop", text_chunks=[audio_chunk(kind="reply", text="unused")])
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        self.assertEqual(pipeline.transcribe_calls, 1)
        self.assertEqual(pipeline.text_calls, 0)
        control = next(payload for payload in transport.json if payload.get("event") == "device_control")
        self.assertEqual(control["event"], "device_control")
        self.assertEqual(control["session_id"], SESSION_ID)
        self.assertEqual(control["turn_id"], TURN_ID)
        self.assertEqual(control["data"]["intent_type"], "stop")
        self.assertEqual(transport.binary, [])
        self.assertEqual(transport.json[-1]["event"], "turn_done")
        await close_session(session, running)

    async def test_goodbye_audio_ends_session_without_tts(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(transcript="再见", text_chunks=[audio_chunk(kind="reply", text="unused")])
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: transport.json[-1].get("event") == "session_ended")

        self.assertEqual(pipeline.transcribe_calls, 1)
        self.assertEqual(pipeline.text_calls, 0)
        control = next(payload for payload in transport.json if payload.get("event") == "device_control")
        self.assertEqual(control["data"]["intent_type"], "end_session")
        self.assertEqual(control["data"]["reason"], "goodbye_text")
        self.assertNotIn("turn_done", [payload.get("event") for payload in transport.json])
        self.assertIsNone(session.snapshot().active_session_id)
        self.assertIsNone(session.snapshot().current_turn_id)
        await close_session(session, running)

    async def test_audio_before_hello_returns_error_without_pipeline_call(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: error_codes(transport) == ["session_not_started"])

        self.assertEqual(pipeline.transcribe_calls, 0)
        await close_session(session, running)

    async def test_audio_requires_device_turn_id(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        metadata = audio_metadata()
        metadata.pop("turn_id")
        transport.push_json(metadata)
        await wait_until(lambda: error_codes(transport) == ["invalid_audio_metadata"])

        self.assertEqual(pipeline.transcribe_calls, 0)
        await close_session(session, running)

    async def test_invalid_audio_metadata_drains_following_binary(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        metadata = audio_metadata()
        metadata.pop("turn_id")
        transport.push_json(metadata)
        transport.push_binary(b"bad")
        await wait_until(lambda: "invalid_audio_metadata" in error_codes(transport))

        transport.push_json(audio_metadata(turn_id="turn_after", trace_id="after"))
        transport.push_binary(b"\x01\x02")
        await wait_until(lambda: pipeline.transcribe_calls == 1)

        self.assertEqual(pipeline.audio_bytes, [b"\x01\x02"])
        await close_session(session, running)

    async def test_audio_session_id_mismatch_returns_error(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(session_id="sess_other"))
        await wait_until(lambda: "session_id_mismatch" in error_codes(transport))

        self.assertEqual(transport.json[-1]["session_id"], "sess_other")
        self.assertEqual(transport.json[-1]["turn_id"], TURN_ID)
        self.assertEqual(pipeline.transcribe_calls, 0)
        await close_session(session, running)

    async def test_audio_invalid_session_id_returns_metadata_error(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        metadata = audio_metadata()
        metadata["session_id"] = ""
        transport.push_json(metadata)
        await wait_until(lambda: "invalid_audio_metadata" in error_codes(transport))

        self.assertEqual(transport.json[-1]["turn_id"], TURN_ID)
        self.assertEqual(pipeline.transcribe_calls, 0)
        await close_session(session, running)

    async def test_invalid_audio_metadata_returns_protocol_error(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(actual_bytes=3))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: error_codes(transport) == ["invalid_audio_metadata"])

        self.assertEqual(pipeline.transcribe_calls, 0)
        await close_session(session, running)

    async def test_bool_audio_number_is_invalid_metadata(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        metadata = audio_metadata()
        metadata["sample_rate"] = True
        transport.push_json(metadata)
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: error_codes(transport) == ["invalid_audio_metadata"])

        self.assertEqual(pipeline.transcribe_calls, 0)
        await close_session(session, running)

    async def test_audio_metadata_must_match_bound_audio_config(self) -> None:
        cases = [
            ("audio_format", "wav"),
            ("sample_rate", 48000),
            ("channels", 2),
            ("bits_per_sample", 24),
        ]

        for field, value in cases:
            with self.subTest(field=field):
                transport = FakeTransport()
                pipeline = FakePipeline()
                session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
                running = asyncio.create_task(session.run(connect_payload()))
                await wait_until(lambda: len(transport.json) >= 1)

                transport.push_json(hello_payload(cold_start_warmup=False))
                await wait_until(lambda: len(transport.json) >= 3)
                metadata = audio_metadata()
                metadata[field] = value
                transport.push_json(metadata)
                transport.push_binary(b"\x00\x00")
                await wait_until(lambda: error_codes(transport) == ["invalid_audio_metadata"])

                self.assertEqual(pipeline.transcribe_calls, 0)
                await close_session(session, running)

    async def test_pipeline_error_sends_error_and_keeps_session_active(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(transcribe_error=PipelineError("asr_failed", "bad audio"))
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: error_codes(transport) == ["asr_failed"])

        self.assertEqual(transport.json[-1]["message"], "ASR failed")
        self.assertNotIn("bad audio", repr(transport.json))
        self.assertIsNotNone(session.snapshot().active_session_id)
        self.assertIsNone(session.snapshot().current_turn_id)
        await close_session(session, running)

    async def test_empty_transcript_is_ignored_and_turn_done(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(transcribe_error=PipelineError("audio_empty_transcript", "ASR returned empty transcript"))
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        self.assertEqual(error_codes(transport), [])
        self.assertEqual(pipeline.transcribe_calls, 1)
        self.assertEqual(pipeline.text_calls, 0)
        self.assertEqual(transport.json[-1]["event"], "turn_done")
        self.assertEqual(transport.json[-1]["turn_id"], TURN_ID)
        self.assertEqual(session.snapshot().active_session_id, SESSION_ID)
        self.assertIsNone(session.snapshot().current_turn_id)
        await close_session(session, running)

    async def test_noise_transcript_is_ignored_and_turn_done(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(transcribe_error=PipelineError("audio_noise_transcript", "ASR returned only noise transcript"))
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: any(payload.get("event") == "turn_done" for payload in transport.json))

        self.assertEqual(error_codes(transport), [])
        self.assertEqual(pipeline.transcribe_calls, 1)
        self.assertEqual(pipeline.text_calls, 0)
        self.assertEqual(transport.json[-1]["event"], "turn_done")
        self.assertEqual(transport.json[-1]["turn_id"], TURN_ID)
        self.assertEqual(session.snapshot().active_session_id, SESSION_ID)
        self.assertIsNone(session.snapshot().current_turn_id)
        await close_session(session, running)

    async def test_internal_error_message_is_sanitized(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline(transcript="hello", text_error=RuntimeError("secret provider detail"))  # type: ignore[arg-type]
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: "internal_error" in error_codes(transport))

        self.assertEqual(transport.json[-1]["message"], "internal error")
        self.assertNotIn("secret provider detail", repr(transport.json))
        await close_session(session, running)

    async def test_end_requires_session_id(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json({"type": "end", "trace_id": "bye"})
        await wait_until(lambda: "invalid_end" in error_codes(transport))

        self.assertEqual(session.snapshot().active_session_id, SESSION_ID)
        self.assertFalse(transport.closed)
        await close_session(session, running)

    async def test_end_session_id_mismatch_does_not_cancel_current_turn(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json({"type": "end", "session_id": "wrong", "trace_id": "bye"})
        await wait_until(lambda: "session_id_mismatch" in error_codes(transport))

        self.assertEqual(session.snapshot().current_turn_id, current_turn_id)
        self.assertFalse(pipeline.cancel_requested)
        await close_session(session, running)

    async def test_end_with_device_watchdog_reason_clears_session(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json({
            "type": "end",
            "session_id": SESSION_ID,
            "reason": "device_recv_watchdog_timeout",
            "trace_id": "bye",
        })
        await wait_until(lambda: transport.json[-1].get("event") == "session_ended")
        await wait_until(lambda: running.done())

        self.assertIsNone(session.snapshot().active_session_id)
        self.assertIsNone(session.snapshot().current_turn_id)
        self.assertTrue(transport.closed)

    async def test_end_cleanup_is_best_effort_if_device_closes_before_ack(self) -> None:
        transport = FailingCleanupTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.fail_send = True
        transport.push_json({
            "type": "end",
            "session_id": SESSION_ID,
            "reason": "device_recv_watchdog_timeout",
            "trace_id": "bye",
        })
        await wait_until(lambda: running.done())

        self.assertIsNone(session.snapshot().active_session_id)
        self.assertIsNone(session.snapshot().current_turn_id)
        self.assertTrue(transport.closed)

    async def test_cancel_during_audio_turn_keeps_session_active(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        session_id = session.snapshot().active_session_id
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: session.snapshot().current_turn_id is not None)
        turn_id = session.snapshot().current_turn_id
        await wait_until(lambda: pipeline.text_started.is_set())

        transport.push_json({"type": "cancel", "session_id": session_id, "turn_id": turn_id, "reason": "barge_in"})
        await wait_until(lambda: transport.json[-1].get("event") == "turn_cancelled")

        self.assertTrue(pipeline.cancel_requested)
        self.assertEqual(transport.json[-1]["reason"], "barge_in")
        self.assertEqual(transport.json[-1]["session_id"], session_id)
        self.assertEqual(transport.json[-1]["turn_id"], turn_id)
        self.assertEqual(session.snapshot().active_session_id, session_id)
        self.assertIsNone(session.snapshot().current_turn_id)
        self.assertFalse(transport.closed)

        pipeline.release.set()
        transport.push_json(audio_metadata(trace_id="next", turn_id="turn_2"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_calls >= 2)
        await close_session(session, running)

    async def test_cancel_without_running_job_returns_noop_event(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        session_id = session.snapshot().active_session_id
        transport.push_json({"type": "cancel", "session_id": session_id, "turn_id": "played-turn", "reason": "user_stop"})
        await wait_until(lambda: transport.json[-1].get("event") == "turn_cancelled")

        self.assertEqual(transport.json[-1]["turn_id"], "played-turn")
        self.assertEqual(transport.json[-1]["reason"], "user_stop")
        self.assertEqual(session.snapshot().active_session_id, session_id)
        await close_session(session, running)

    async def test_cancel_session_id_mismatch_returns_error(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json({"type": "cancel", "session_id": "wrong"})
        await wait_until(lambda: "session_id_mismatch" in error_codes(transport))

        self.assertIsNotNone(session.snapshot().active_session_id)
        await close_session(session, running)

    async def test_cancel_invalid_turn_id_returns_error(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        session_id = session.snapshot().active_session_id
        transport.push_json({"type": "cancel", "session_id": session_id, "turn_id": ""})
        await wait_until(lambda: "invalid_cancel" in error_codes(transport))

        self.assertEqual(transport.json[-1]["session_id"], session_id)
        self.assertIsNotNone(session.snapshot().active_session_id)
        await close_session(session, running)

    async def test_cancel_turn_id_mismatch_does_not_cancel_current_turn(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        session_id = session.snapshot().active_session_id
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json({"type": "cancel", "session_id": session_id, "turn_id": "wrong-turn"})
        await wait_until(lambda: "turn_id_mismatch" in error_codes(transport))

        self.assertEqual(session.snapshot().current_turn_id, current_turn_id)
        self.assertFalse(pipeline.cancel_requested)
        await close_session(session, running)

    async def test_close_drops_late_turn_audio_chunk(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())

        await session.close()
        pipeline.release.set()
        await running

        self.assertTrue(pipeline.cancel_requested)
        self.assertEqual([payload.get("type") for payload in transport.json].count("audio_chunk"), 0)

    async def test_audio_while_voice_worker_busy_returns_busy(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())

        transport.push_json(audio_metadata(trace_id="second"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: "voice_pipeline_busy" in error_codes(transport))

        self.assertEqual(pipeline.text_calls, 1)
        await close_session(session, running)

    async def test_control_probe_stop_cancels_running_voice_job(self) -> None:
        transport = FakeTransport()
        pipeline = ScriptedBlockingTextPipeline(responses=["hello", "太吵了"])
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        session_id = session.snapshot().active_session_id
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json(audio_metadata(trace_id="probe", turn_id="probe_1", purpose="control_probe"))
        transport.push_binary(b"\x01\x02")
        await wait_until(lambda: transport.json[-1].get("event") == "turn_cancelled")

        self.assertEqual(error_codes(transport), [])
        self.assertTrue(pipeline.cancel_requested)
        self.assertEqual(pipeline.transcribe_calls, 2)
        self.assertEqual(pipeline.text_calls, 1)
        self.assertEqual(transport.json[-1]["reason"], "stop_text")
        self.assertEqual(transport.json[-1]["session_id"], session_id)
        self.assertEqual(transport.json[-1]["turn_id"], current_turn_id)
        self.assertEqual(transport.json[-1]["data"]["user_text"], "太吵了")
        self.assertEqual(transport.json[-1]["data"]["probe_turn_id"], "probe_1")
        self.assertEqual(session.snapshot().active_session_id, session_id)
        self.assertIsNone(session.snapshot().current_turn_id)
        self.assertFalse(transport.closed)
        await close_session(session, running)

    async def test_control_probe_normal_text_does_not_cancel_running_voice_job(self) -> None:
        transport = FakeTransport()
        pipeline = ScriptedBlockingTextPipeline(responses=["hello", "换个问题"])
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json(audio_metadata(trace_id="probe", turn_id="probe_2", purpose="control_probe"))
        transport.push_binary(b"\x01\x02")
        await wait_until(lambda: transport.json[-1].get("event") == "control_probe_done")

        self.assertEqual(error_codes(transport), [])
        self.assertFalse(pipeline.cancel_requested)
        self.assertEqual(pipeline.transcribe_calls, 2)
        self.assertEqual(pipeline.text_calls, 1)
        self.assertEqual(transport.json[-1]["turn_id"], "probe_2")
        self.assertEqual(transport.json[-1]["data"]["intent_type"], "normal")
        self.assertEqual(session.snapshot().current_turn_id, current_turn_id)
        await close_session(session, running)

    async def test_control_probe_empty_transcript_does_not_cancel_running_voice_job(self) -> None:
        transport = FakeTransport()
        pipeline = ScriptedBlockingTextPipeline(
            responses=["hello", PipelineError("audio_empty_transcript", "ASR returned empty transcript")]
        )
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json(audio_metadata(trace_id="probe", turn_id="probe_3", purpose="control_probe"))
        transport.push_binary(b"\x01\x02")
        await wait_until(lambda: transport.json[-1].get("event") == "control_probe_done")

        self.assertEqual(error_codes(transport), [])
        self.assertFalse(pipeline.cancel_requested)
        self.assertEqual(transport.json[-1]["data"]["reason"], "audio_empty_transcript")
        self.assertEqual(session.snapshot().current_turn_id, current_turn_id)
        await close_session(session, running)

    async def test_busy_audio_stream_stop_final_cancels_running_voice_job(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="太吵了")]
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json(audio_stream_start_payload(turn_id="turn_stop", stream_id="stream_stop", trace_id="stop"))
        transport.push_binary(b"\x01\x00")
        transport.push_json(audio_stream_end_payload(stream_id="stream_stop"))
        await wait_until(lambda: transport.json[-1].get("event") == "turn_cancelled")

        self.assertTrue(pipeline.cancel_requested)
        self.assertEqual(pipeline.text_calls, 1)
        self.assertEqual(transport.json[-1]["reason"], "stop_text")
        self.assertEqual(transport.json[-1]["turn_id"], current_turn_id)
        self.assertEqual(transport.json[-1]["stream_id"], "stream_stop")
        self.assertEqual(transport.json[-1]["data"]["user_text"], "太吵了")
        self.assertIsNone(session.snapshot().current_turn_id)
        await close_session(session, running)

    async def test_busy_audio_stream_long_final_is_ignored_without_queueing(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="请你给我讲一个很长很长的故事")]
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=pipeline,
            transport=transport,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata(trace_id="first"))
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        current_turn_id = session.snapshot().current_turn_id

        transport.push_json(audio_stream_start_payload(turn_id="turn_long", stream_id="stream_long", trace_id="long"))
        transport.push_binary(b"\x01\x00")
        transport.push_json(audio_stream_end_payload(stream_id="stream_long"))
        await wait_until(lambda: any(payload.get("event") == "asr_final" for payload in transport.json))
        await asyncio.sleep(0.05)

        self.assertFalse(pipeline.cancel_requested)
        self.assertEqual(pipeline.text_calls, 1)
        self.assertNotIn("turn_cancelled", [payload.get("event") for payload in transport.json])
        self.assertEqual(session.snapshot().current_turn_id, current_turn_id)
        await close_session(session, running)

    async def test_end_during_audio_turn_cancels_worker_and_closes(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())

        transport.push_json({"type": "end", "session_id": SESSION_ID, "trace_id": "bye"})
        await wait_until(lambda: running.done())

        self.assertTrue(pipeline.cancel_requested)
        self.assertTrue(transport.closed)
        self.assertEqual([payload.get("type") for payload in transport.json].count("audio_chunk"), 0)

    async def test_idle_timeout_closes_connection(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport, idle_timeout_s=0.01)

        await session.run(connect_payload())

        self.assertEqual(transport.json[-1]["type"], "disconnect")
        self.assertEqual(transport.json[-1]["reason"], "idle_timeout")
        self.assertTrue(transport.closed)

    async def test_active_idle_timeout_sends_session_ended_before_disconnect(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(device_id="dev", pipeline=FakePipeline(), transport=transport, idle_timeout_s=0.01)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        await wait_until(lambda: running.done())

        self.assertEqual(transport.json[-2]["event"], "session_ended")
        self.assertEqual(transport.json[-2]["session_id"], SESSION_ID)
        self.assertEqual(transport.json[-1]["type"], "disconnect")
        self.assertEqual(transport.json[-1]["reason"], "idle_timeout")
        self.assertEqual(transport.json[-1]["session_id"], SESSION_ID)
        self.assertTrue(transport.closed)

    async def test_audio_stream_idle_timeout_sends_only_disconnect_and_closes(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(
            device_id="dev",
            pipeline=FakePipeline(),
            transport=transport,
            idle_timeout_s=None,
            audio_stream_idle_timeout_s=0.01,
            asr_text_timeout_s=1.0,
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload())
        await wait_until(lambda: running.done())

        self.assertEqual([payload.get("reason") for payload in transport.json if payload.get("type") == "disconnect"], ["audio_stream_idle_timeout"])
        self.assertNotIn("session_ended", [payload.get("event") for payload in transport.json])
        self.assertTrue(transport.closed)

    async def test_asr_text_timeout_sends_only_disconnect_and_closes(self) -> None:
        transport = FakeTransport()
        session = DeviceSession(
            device_id="dev",
            pipeline=FakePipeline(),
            transport=transport,
            idle_timeout_s=None,
            audio_stream_idle_timeout_s=1.0,
            asr_text_timeout_s=0.01,
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload())
        await wait_until(lambda: running.done())

        self.assertEqual([payload.get("reason") for payload in transport.json if payload.get("type") == "disconnect"], ["asr_text_timeout"])
        self.assertNotIn("session_ended", [payload.get("event") for payload in transport.json])
        self.assertTrue(transport.closed)

    async def test_asr_text_timeout_covers_slow_stream_finish(self) -> None:
        transport = FakeTransport()
        stream_session = FakeStreamingAsrSession(
            finish_events=[StreamingAsrEvent(event_type="final", text="too late")],
            finish_delay_s=0.05,
        )
        session = DeviceSession(
            device_id="dev",
            pipeline=FakePipeline(),
            transport=transport,
            idle_timeout_s=None,
            audio_stream_idle_timeout_s=1.0,
            asr_text_timeout_s=0.01,
            streaming_asr_factory=FakeStreamingAsrFactory([stream_session]),
        )
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_stream_start_payload())
        transport.push_binary(b"\x01\x00")
        transport.push_json(audio_stream_end_payload())
        await wait_until(lambda: running.done())

        self.assertEqual([payload.get("reason") for payload in transport.json if payload.get("type") == "disconnect"], ["asr_text_timeout"])
        self.assertNotIn("session_ended", [payload.get("event") for payload in transport.json])
        self.assertTrue(stream_session.closed)

    async def test_idle_timeout_pauses_while_voice_worker_busy(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport, idle_timeout_s=0.01)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        await asyncio.sleep(0.05)

        self.assertNotIn("device_idle_timeout", error_codes(transport))
        self.assertFalse(running.done())
        await close_session(session, running)

    async def test_idle_timeout_resumes_after_voice_worker_finishes(self) -> None:
        transport = FakeTransport()
        pipeline = BlockingTextPipeline(transcript="hello")
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport, idle_timeout_s=0.01)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        transport.push_binary(b"\x00\x00")
        await wait_until(lambda: pipeline.text_started.is_set())
        pipeline.release.set()
        await wait_until(lambda: running.done())

        self.assertIn("idle_timeout", [payload.get("reason") for payload in transport.json])
        self.assertTrue(transport.closed)
        await running

    async def test_audio_binary_timeout_returns_missing_binary_error(self) -> None:
        transport = FakeTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport, idle_timeout_s=0.01)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.push_json(audio_metadata())
        await wait_until(lambda: "audio_binary_missing" in error_codes(transport))

        self.assertEqual(pipeline.transcribe_calls, 0)
        await close_session(session, running)

    async def test_close_cleanup_is_best_effort_when_transport_send_fails(self) -> None:
        transport = FailingCleanupTransport()
        pipeline = FakePipeline()
        session = DeviceSession(device_id="dev", pipeline=pipeline, transport=transport)
        running = asyncio.create_task(session.run(connect_payload()))
        await wait_until(lambda: len(transport.json) >= 1)

        transport.push_json(hello_payload(cold_start_warmup=False))
        await wait_until(lambda: len(transport.json) >= 3)
        transport.fail_send = True
        transport.fail_close = True

        await session.close(reason="session_replaced")
        await running

        self.assertIsNone(session.snapshot().active_session_id)
        self.assertIsNone(session.snapshot().current_turn_id)
        self.assertTrue(pipeline.cancel_requested)
        self.assertEqual(transport.close_calls, 1)


class FakeTransport:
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


class FailingCleanupTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.fail_send = False
        self.fail_close = False
        self.close_calls = 0

    async def send_json(self, payload: dict[str, object]) -> None:
        if self.fail_send:
            raise ConnectionError("send failed")
        await super().send_json(payload)

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        self._frames_in.put_nowait(None)
        if self.fail_close:
            raise ConnectionError("close failed")


class FakePipeline:
    def __init__(
        self,
        *,
        transcript: str = "hello",
        transcribe_error: PipelineError | None = None,
        text_chunks: list[PipelineAudioChunk] | None = None,
        wake_chunks: list[PipelineAudioChunk] | None = None,
        text_error: PipelineError | None = None,
        wake_error: PipelineError | None = None,
    ) -> None:
        self.transcript = transcript
        self.transcribe_error = transcribe_error
        self.text_chunks = text_chunks or []
        self.wake_chunks = wake_chunks or []
        self.text_error = text_error
        self.wake_error = wake_error
        self.transcribe_calls = 0
        self.text_calls = 0
        self.wake_calls = 0
        self.audio_bytes: list[bytes] = []
        self.cancel_requested = False

    def set_cancel_requested(self, cancel_requested: bool = True) -> None:
        self.cancel_requested = cancel_requested

    async def transcribe_audio(self, audio: AudioTurnInput) -> str:
        self.transcribe_calls += 1
        self.audio_bytes.append(audio.audio)
        if self.transcribe_error:
            raise self.transcribe_error
        return self.transcript

    async def run_text_turn(self, **kwargs: object) -> None:
        self.text_calls += 1
        if self.text_error:
            raise self.text_error
        send_chunk = kwargs["send_chunk"]
        for chunk in self.text_chunks:
            send_reply_text = kwargs.get("send_reply_text")
            if send_reply_text is not None:
                await send_reply_text(chunk.text, kind=chunk.kind, chunk_index=chunk.chunk_index)  # type: ignore[misc]
            await send_chunk(chunk)  # type: ignore[misc]

    async def run_wake_turn(self, **kwargs: object) -> None:
        self.wake_calls += 1
        if self.wake_error:
            raise self.wake_error
        send_chunk = kwargs["send_chunk"]
        for chunk in self.wake_chunks:
            send_reply_text = kwargs.get("send_reply_text")
            if send_reply_text is not None:
                await send_reply_text(chunk.text, kind=chunk.kind, chunk_index=chunk.chunk_index)  # type: ignore[misc]
            await send_chunk(chunk)  # type: ignore[misc]


class BlockingTextPipeline(FakePipeline):
    def __init__(self, *, transcript: str) -> None:
        super().__init__(transcript=transcript)
        self.text_started = asyncio.Event()
        self.release = asyncio.Event()

    async def run_text_turn(self, **kwargs: object) -> None:
        self.text_calls += 1
        self.text_started.set()
        await self.release.wait()
        await kwargs["send_chunk"](audio_chunk(kind="reply", text="late"))  # type: ignore[misc]


class ScriptedBlockingTextPipeline(BlockingTextPipeline):
    def __init__(self, *, responses: list[str | PipelineError]) -> None:
        first = responses[0] if responses and isinstance(responses[0], str) else "hello"
        super().__init__(transcript=first)
        self.responses = responses

    async def transcribe_audio(self, audio: AudioTurnInput) -> str:
        self.transcribe_calls += 1
        self.audio_bytes.append(audio.audio)
        response = self.responses[min(self.transcribe_calls - 1, len(self.responses) - 1)]
        if isinstance(response, PipelineError):
            raise response
        return response


class BlockingSynthesisPipeline(BlockingTextPipeline):
    async def run_text_turn(self, **kwargs: object) -> None:
        self.text_calls += 1
        self.text_started.set()
        await self.release.wait()
        await kwargs["send_chunk"](audio_chunk(kind="reply", text="late"))  # type: ignore[misc]


class BlockingWakePipeline(FakePipeline):
    def __init__(self) -> None:
        super().__init__()
        self.wake_started = asyncio.Event()
        self.release = asyncio.Event()

    async def run_wake_turn(self, **kwargs: object) -> None:
        self.wake_calls += 1
        self.wake_started.set()
        await self.release.wait()
        await kwargs["send_chunk"](audio_chunk(kind="wake_greeting", text="late"))  # type: ignore[misc]


class FakeStreamingAsrSession:
    def __init__(
        self,
        *,
        accept_events: list[list[StreamingAsrEvent]] | None = None,
        finish_events: list[StreamingAsrEvent] | None = None,
        finish_error: PipelineError | None = None,
        finish_delay_s: float = 0.0,
    ) -> None:
        self.metadata: StreamingAsrMetadata | None = None
        self.accept_events = accept_events or []
        self.finish_events = finish_events or []
        self.finish_error = finish_error
        self.finish_delay_s = finish_delay_s
        self.audio: list[bytes] = []
        self.finish_reasons: list[str | None] = []
        self.closed = False

    async def accept_audio(self, pcm: bytes) -> list[StreamingAsrEvent]:
        self.audio.append(pcm)
        index = len(self.audio) - 1
        if index >= len(self.accept_events):
            return []
        return self.accept_events[index]

    async def finish(self, *, reason: str | None) -> list[StreamingAsrEvent]:
        self.finish_reasons.append(reason)
        if self.finish_delay_s > 0:
            await asyncio.sleep(self.finish_delay_s)
        if self.finish_error is not None:
            raise self.finish_error
        return self.finish_events

    async def close(self) -> None:
        self.closed = True


class FakeStreamingAsrFactory:
    def __init__(self, sessions: list[FakeStreamingAsrSession]) -> None:
        self._sessions = sessions
        self.created: list[FakeStreamingAsrSession] = []

    def __call__(self, metadata: StreamingAsrMetadata) -> FakeStreamingAsrSession:
        session = self._sessions[len(self.created)]
        session.metadata = metadata
        self.created.append(session)
        return session


class FakeEndpointDetector:
    def __init__(self, decisions: list[AudioEndpointDecision]) -> None:
        self.decisions = decisions
        self.audio: list[bytes] = []
        self.reset_calls = 0

    def accept_audio(self, pcm: bytes) -> AudioEndpointDecision:
        self.audio.append(pcm)
        index = len(self.audio) - 1
        if index >= len(self.decisions):
            return AudioEndpointDecision()
        return self.decisions[index]

    def reset_for_next_utterance(self) -> None:
        self.reset_calls += 1

    def close(self) -> None:
        pass


class FakeEndpointDetectorFactory:
    def __init__(self, detectors: list[FakeEndpointDetector]) -> None:
        self._detectors = detectors
        self.created: list[FakeEndpointDetector] = []

    def __call__(self, config: DeviceAudioStreamConfig) -> FakeEndpointDetector:
        detector = self._detectors[len(self.created)]
        self.created.append(detector)
        return detector


async def close_session(session: DeviceSession, running: asyncio.Task[None]) -> None:
    await session.close()
    await running


def connect_payload(*, trace_id: str = "trace") -> dict[str, object]:
    return {
        "type": "connect",
        "device_id": "dev",
        "trace_id": trace_id,
        "input_audio_config": {
            "format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
            "bits_per_sample": 16,
        },
        "output_audio_config": {
            "format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
            "bits_per_sample": 16,
        },
    }


def hello_payload(*, session_id: str = SESSION_ID, cold_start_warmup: bool = False, trace_id: str = "trace") -> dict[str, object]:
    return {
        "type": "hello",
        "session_id": session_id,
        "cold_start_warmup": cold_start_warmup,
        "trace_id": trace_id,
    }


def audio_metadata(
    *,
    trace_id: str = "trace",
    actual_bytes: int = 2,
    session_id: str = SESSION_ID,
    turn_id: str = TURN_ID,
    purpose: str | None = None,
) -> dict[str, object]:
    metadata: dict[str, object] = {
        "type": "audio",
        "session_id": session_id,
        "turn_id": turn_id,
        "trace_id": trace_id,
        "audio_format": "pcm_s16le",
        "sample_rate": 16000,
        "channels": 1,
        "bits_per_sample": 16,
        "actual_bytes": actual_bytes,
        "duration_ms": 1,
    }
    if purpose is not None:
        metadata["purpose"] = purpose
    return metadata


def audio_stream_start_payload(
    *,
    session_id: str = SESSION_ID,
    turn_id: str = TURN_ID,
    stream_id: str = "stream_1",
    trace_id: str = "trace",
) -> dict[str, object]:
    return {
        "type": "audio_stream_start",
        "session_id": session_id,
        "turn_id": turn_id,
        "stream_id": stream_id,
        "trace_id": trace_id,
    }


def audio_stream_end_payload(
    *,
    session_id: str = SESSION_ID,
    stream_id: str = "stream_1",
    reason: str = "user_done",
) -> dict[str, object]:
    return {
        "type": "audio_stream_end",
        "session_id": session_id,
        "stream_id": stream_id,
        "reason": reason,
    }


def audio_chunk(
    *,
    kind: str,
    text: str,
    chunk_index: int = 1,
    pcm_bytes: bytes = b"\x00\x00",
) -> PipelineAudioChunk:
    return PipelineAudioChunk(
        kind=kind,
        text=text,
        chunk_index=chunk_index,
        pcm_bytes=pcm_bytes,
        audio_format="pcm_s16le",
        sample_rate=16000,
        channels=1,
        bits_per_sample=16,
        duration_ms=1,
    )


def json_types(transport: FakeTransport) -> list[object]:
    return [payload["type"] for payload in transport.json]


def error_codes(transport: FakeTransport) -> list[object]:
    return [payload["code"] for payload in transport.json if payload.get("type") == "error"]


async def wait_until(predicate: Callable[[], bool], *, timeout_s: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached before timeout")


if __name__ == "__main__":
    unittest.main()
