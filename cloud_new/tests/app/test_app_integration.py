from __future__ import annotations

import asyncio
import os
import unittest
from collections.abc import AsyncIterator, Callable
from unittest.mock import patch

from cloud_new.app import create_gateway
from cloud_new.app.device_session import StreamingAsrEvent, StreamingAsrMetadata
from cloud_new.clients.agent_client import AgentRequest, AgentResult, AgentStreamEvent
from cloud_new.clients.asr_client import AsrProviderInfo, AsrRequest, AsrResult, AsrTiming
from cloud_new.clients.llm_client import LlmRequest, LlmResponse
from cloud_new.clients.tts_client import TtsAudioRef, TtsProviderError, TtsProviderInfo, TtsRequest, TtsResult, TtsTiming
from cloud_new.pipeline import derive_agent_session_key


CLIENT_ID = "device_aabbccddeeff"


class AppIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._env_patch = patch.dict(
            os.environ,
            {
                "PIXEL_SOUL_INPUT_ENHANCER_PROVIDER": "off",
                "PIXEL_SOUL_CONTROL_CLASSIFIER_PROVIDER": "off",
            },
        )
        self._env_patch.start()

    async def asyncTearDown(self) -> None:
        self._env_patch.stop()

    async def test_wake_start_cold_start_warmup_emits_greeting_audio(self) -> None:
        asr = FakeAsrClient(transcript="unused")
        agent = FakeAgentClient(deltas=["你好设备。"])
        tts = FakeTtsClient()
        ws = FakeGatewayWebSocket([session_start_payload()])
        gateway = create_gateway(asr_client=asr, agent_client=agent, tts_client=tts)

        running = asyncio.create_task(gateway.handle_device_ws(ws))
        session_id = await wait_for_session_start_ack(ws)

        ws.push_json({"type": "wake_start", "session_id": session_id, "trace_id": "wake", "cold_start_warmup": True})
        await wait_until(lambda: any(payload.get("type") == "turn_done" for payload in ws.sent_json), timeout_s=2.0)

        self.assertEqual(frame_types(ws), ["json:session_start_ack", "json:turn_new", "json:output_text", "binary", "json:turn_done"])
        self.assertEqual(len(agent.stream_requests), 1)
        self.assertEqual(agent.stream_requests[0].user_text, "用户已唤醒，请给一句简短问候。")
        self.assertEqual(len(tts.requests), 1)
        self.assertEqual(asr.requests, [])
        turn_new = next(payload for payload in ws.sent_json if payload.get("type") == "turn_new")
        self.assertEqual(turn_new["data"], {"text": ""})
        reply_text = next(payload for payload in ws.sent_json if payload.get("type") == "output_text")
        self.assertEqual(reply_text["turn_id"], turn_new["turn_id"])
        self.assertNotIn("agent_session_key", repr(ws.sent_json))
        self.assertTrue(ws.sent_binary)

        ws.push_json({"type": "session_close", "session_id": session_id, "trace_id": "bye", "reason": "client_request"})
        await running
        self.assertTrue(ws.closed)

    async def test_gateway_device_session_pipeline_audio_turn(self) -> None:
        asr = FakeAsrClient(transcript="你好")
        agent = FakeAgentClient(deltas=["收到，马上来。"])
        tts = FakeTtsClient(sample_rate=24000)
        ws = FakeGatewayWebSocket([session_start_payload(output_sample_rate=24000)])
        gateway = create_gateway(
            asr_client=asr,
            agent_client=agent,
            tts_client=tts,
            streaming_asr_factory=FakeStreamingAsrFactory(["你好"]),
        )

        running = asyncio.create_task(gateway.handle_device_ws(ws))
        session_id = await wait_for_session_start_ack(ws)
        agent_session_key = derive_agent_session_key(CLIENT_ID, str(session_id))

        ws.push_binary(b"\x01\x00\x02\x00")
        await wait_until(lambda: any(payload.get("type") == "turn_done" for payload in ws.sent_json), timeout_s=2.0)

        self.assertEqual(asr.requests, [])
        self.assertEqual(agent.stream_requests[0].user_text, "你好")
        self.assertEqual([request.text for request in tts.requests], ["收到，马上来。"])
        turn_new = next(payload for payload in ws.sent_json if payload.get("type") == "turn_new")
        reply_texts = [payload for payload in ws.sent_json if payload.get("type") == "output_text"]
        self.assertEqual([payload["text"] for payload in reply_texts], [tts.requests[0].text])
        self.assertEqual(reply_texts[0]["session_id"], session_id)
        self.assertEqual(reply_texts[0]["turn_id"], turn_new["turn_id"])
        output_text_frame = next(
            index for index, frame in enumerate(ws.sent_frames) if frame[0] == "json" and frame[1].get("type") == "output_text"
        )
        first_binary_frame = next(index for index, frame in enumerate(ws.sent_frames) if frame[0] == "binary")
        self.assertLess(output_text_frame, first_binary_frame)
        self.assertEqual(frame_types(ws), ["json:session_start_ack", "json:turn_new", "json:output_text", "binary", "json:turn_done"])
        self.assertEqual(ws.sent_json[0]["output_media_config"]["sample_rate"], 24000)
        self.assertEqual(ws.sent_json[-1]["type"], "turn_done")
        self.assertEqual(ws.sent_binary and len(ws.sent_binary[0]) > 0, True)
        self.assertNotIn("agent_session_key", repr(ws.sent_json))
        self.assertNotIn(agent_session_key, repr(ws.sent_json))

        ws.push_json({"type": "session_close", "session_id": session_id, "trace_id": "bye", "reason": "client_request"})
        await running
        self.assertTrue(ws.closed)
        self.assertEqual(gateway.sessions, {})

    async def test_tts_failure_does_not_emit_output_text_before_error(self) -> None:
        asr = FakeAsrClient(transcript="你好")
        agent = FakeAgentClient(deltas=["收到，马上来。"])
        tts = FailingTtsClient()
        ws = FakeGatewayWebSocket([session_start_payload()])
        gateway = create_gateway(
            asr_client=asr,
            agent_client=agent,
            tts_client=tts,
            streaming_asr_factory=FakeStreamingAsrFactory(["你好"]),
        )

        running = asyncio.create_task(gateway.handle_device_ws(ws))
        session_id = await wait_for_session_start_ack(ws)

        ws.push_binary(b"\x01\x00\x02\x00")
        await wait_until(lambda: "tts_failed" in error_codes(ws), timeout_s=2.0)

        self.assertEqual([request.text for request in tts.requests], ["收到，马上来。"])
        self.assertNotIn("output_text", json_types(ws))
        self.assertEqual(ws.sent_binary, [])
        self.assertIn("json:error", frame_types(ws))

        ws.push_json({"type": "session_close", "session_id": session_id, "trace_id": "bye", "reason": "client_request"})
        await running
        self.assertTrue(ws.closed)

    async def test_stop_output_is_ignored_by_default_without_agent_tts(self) -> None:
        asr = FakeAsrClient(transcript="stop")
        agent = FakeAgentClient(deltas=["unused"])
        tts = FakeTtsClient()
        llm = FakeLlmClient('{"intent":"stop_output","control_action":null,"confidence":0.99}')
        ws = FakeGatewayWebSocket([session_start_payload()])
        with patch.dict(os.environ, {"PIXEL_SOUL_CONTROL_CLASSIFIER_PROVIDER": "llm"}):
            gateway = create_gateway(
                asr_client=asr,
                agent_client=agent,
                tts_client=tts,
                llm_client=llm,
                streaming_asr_factory=FakeStreamingAsrFactory(["stop"]),
            )

        running = asyncio.create_task(gateway.handle_device_ws(ws))
        session_id = await wait_for_session_start_ack(ws)

        ws.push_binary(b"\x00\x00")
        await wait_until(lambda: len(llm.requests) == 1)

        self.assertEqual(agent.stream_requests, [])
        self.assertEqual(tts.requests, [])
        self.assertEqual(ws.sent_binary, [])
        self.assertNotIn("turn_new", json_types(ws))
        self.assertNotIn("turn_done", json_types(ws))
        self.assertFalse(any(payload.get("type") == "event" for payload in ws.sent_json))

        ws.push_json({"type": "session_close", "session_id": session_id, "reason": "client_request"})
        await running

    async def test_wake_start_returns_server_busy_while_voice_worker_running(self) -> None:
        asr = FakeAsrClient(transcript="你好")
        agent = FakeAgentClient(deltas=["收到，马上来。"])
        tts = BlockingTtsClient()
        ws = FakeGatewayWebSocket([session_start_payload()])
        gateway = create_gateway(
            asr_client=asr,
            agent_client=agent,
            tts_client=tts,
            streaming_asr_factory=FakeStreamingAsrFactory(["你好"]),
        )

        running = asyncio.create_task(gateway.handle_device_ws(ws))
        session_id = await wait_for_session_start_ack(ws)

        ws.push_binary(b"\x00\x00")
        await wait_until(lambda: tts.started.is_set())

        ws.push_json({"type": "wake_start", "session_id": session_id, "trace_id": "second", "cold_start_warmup": True})
        await wait_until(lambda: "server_busy" in error_codes(ws))

        error = next(payload for payload in ws.sent_json if payload.get("code") == "server_busy")
        self.assertTrue(error["retryable"])
        self.assertEqual(error["scope"], "session")
        self.assertEqual(len(asr.requests), 0)
        self.assertEqual(len(agent.stream_requests), 1)
        self.assertFalse(ws.closed)

        ws.push_json({"type": "session_close", "session_id": session_id, "trace_id": "bye", "reason": "client_request"})
        await running
        self.assertTrue(tts.cancelled)


    async def test_idle_timeout_closes_connection_and_cleans_gateway_session(self) -> None:
        asr = FakeAsrClient(transcript="unused")
        agent = FakeAgentClient(deltas=["unused"])
        tts = FakeTtsClient()
        ws = FakeGatewayWebSocket([session_start_payload()])
        gateway = create_gateway(asr_client=asr, agent_client=agent, tts_client=tts, idle_timeout_s=0.01)

        await gateway.handle_device_ws(ws)

        self.assertIn("input_audio_idle_timeout", session_close_reasons(ws))
        self.assertTrue(ws.closed)
        self.assertEqual(gateway.sessions, {})

    async def test_disconnect_after_session_start_cleans_gateway_session(self) -> None:
        asr = FakeAsrClient(transcript="unused")
        agent = FakeAgentClient(deltas=["unused"])
        tts = FakeTtsClient()
        ws = FakeGatewayWebSocket([session_start_payload()])
        gateway = create_gateway(asr_client=asr, agent_client=agent, tts_client=tts)

        running = asyncio.create_task(gateway.handle_device_ws(ws))
        await wait_for_session_start_ack(ws)

        await ws.close()
        await running

        self.assertTrue(ws.closed)
        self.assertEqual(gateway.sessions, {})


class FakeGatewayWebSocket:
    def __init__(self, incoming_json: list[object]) -> None:
        self.sent_json: list[dict[str, object]] = []
        self.sent_binary: list[bytes] = []
        self.sent_frames: list[tuple[str, dict[str, object] | bytes]] = []
        self.closed = False
        self._frames_in: asyncio.Queue[object | bytes | None] = asyncio.Queue()
        for payload in incoming_json:
            self.push_json(payload)

    def push_json(self, payload: object) -> None:
        self._frames_in.put_nowait(payload)

    def push_binary(self, payload: bytes) -> None:
        self._frames_in.put_nowait(payload)

    async def recv_frame(self, timeout_s: float | None = None) -> object | bytes:
        if timeout_s is None:
            payload = await self._frames_in.get()
        else:
            payload = await asyncio.wait_for(self._frames_in.get(), timeout=timeout_s)
        if payload is None:
            raise EOFError("websocket closed")
        return payload

    async def recv_json(self, timeout_s: float | None = None) -> object:
        payload = await self.recv_frame(timeout_s=timeout_s)
        if isinstance(payload, bytes):
            raise ConnectionError("JSON frame must be text")
        return payload

    async def recv_binary(self) -> bytes:
        payload = await self.recv_frame()
        if not isinstance(payload, bytes):
            raise ConnectionError("audio frame must be binary")
        return payload

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent_json.append(payload)
        self.sent_frames.append(("json", payload))

    async def send_binary(self, payload: bytes) -> None:
        self.sent_binary.append(payload)
        self.sent_frames.append(("binary", payload))

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._frames_in.put_nowait(None)


class FakeAsrClient:
    def __init__(self, *, transcript: str) -> None:
        self.transcript = transcript
        self.requests: list[AsrRequest] = []

    async def transcribe(self, request: AsrRequest) -> AsrResult:
        self.requests.append(request)
        return AsrResult(
            transcript=self.transcript,
            segments=[],
            confidence=1.0,
            timing=AsrTiming(started_at_ms=0, ended_at_ms=1, latency_ms=1),
            provider_info=AsrProviderInfo(provider="fake"),
        )


class FakeAgentClient:
    def __init__(self, *, deltas: list[str]) -> None:
        self.deltas = deltas
        self.stream_requests: list[AgentRequest] = []

    async def run(self, request: AgentRequest) -> AgentResult:
        raise NotImplementedError("integration tests use stream")

    async def stream(self, request: AgentRequest) -> AsyncIterator[AgentStreamEvent]:
        self.stream_requests.append(request)
        for delta in self.deltas:
            yield AgentStreamEvent(event_type="delta", delta=delta)
        yield AgentStreamEvent(event_type="done", full_text="".join(self.deltas))

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        return None


class FakeLlmClient:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        return LlmResponse(text=self.reply, raw={})

    async def close(self) -> None:
        return None


class FakeTtsClient:
    def __init__(self, *, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self.requests: list[TtsRequest] = []

    async def synthesize(self, request: TtsRequest) -> TtsResult:
        self.requests.append(request)
        return tts_result(sample_rate=self.sample_rate)

    async def stream_synthesize(self, request: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        result = await self.synthesize(request)
        yield result.audio

    async def close(self, *, drain: bool = True, timeout_s: float = 10.0) -> None:
        return None


class BlockingTtsClient(FakeTtsClient):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.cancelled = False

    async def synthesize(self, request: TtsRequest) -> TtsResult:
        self.requests.append(request)
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("blocking TTS should be cancelled")

    async def stream_synthesize(self, request: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        result = await self.synthesize(request)
        yield result.audio


class FailingTtsClient(FakeTtsClient):
    async def synthesize(self, request: TtsRequest) -> TtsResult:
        self.requests.append(request)
        raise TtsProviderError("tts_provider_error", "tts boom")

    async def stream_synthesize(self, request: TtsRequest) -> AsyncIterator[TtsAudioRef]:
        await self.synthesize(request)
        if False:
            yield TtsAudioRef()


class FakeStreamingAsrFactory:
    def __init__(self, transcripts: list[str]) -> None:
        self.transcripts = transcripts
        self.created: list[FakeStreamingAsrSession] = []

    def __call__(self, metadata: StreamingAsrMetadata) -> "FakeStreamingAsrSession":
        index = len(self.created)
        transcript = self.transcripts[min(index, len(self.transcripts) - 1)]
        session = FakeStreamingAsrSession(transcript=transcript)
        self.created.append(session)
        return session


class FakeStreamingAsrSession:
    def __init__(self, *, transcript: str) -> None:
        self.transcript = transcript
        self.audio: list[bytes] = []
        self.closed = False

    async def accept_audio(self, pcm: bytes) -> list[StreamingAsrEvent]:
        self.audio.append(pcm)
        if len(self.audio) == 1:
            return [StreamingAsrEvent(event_type="final", text=self.transcript)]
        return []

    async def finish(self, *, reason: str | None) -> list[StreamingAsrEvent]:
        return []

    async def close(self) -> None:
        self.closed = True


def session_start_payload(*, output_sample_rate: int = 16000) -> dict[str, object]:
    return {
        "type": "session_start",
        "protocol_version": "ai-session-ws/1",
        "client_id": CLIENT_ID,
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
            "sample_rate": output_sample_rate,
            "channels": 1,
            "bits_per_sample": 16,
        },
    }


def tts_result(*, sample_rate: int = 16000) -> TtsResult:
    return TtsResult(
        audio=TtsAudioRef(
            bytes_data=make_pcm_bytes(),
            format="pcm_s16le",
            sample_rate=sample_rate,
            channels=1,
            bit_depth=16,
        ),
        timing=TtsTiming(started_at_ms=0, ended_at_ms=1, latency_ms=1),
        provider_info=TtsProviderInfo(provider="fake"),
    )


def make_pcm_bytes() -> bytes:
    return b"\x01\x00\x02\x00" * 40


def json_types(ws: FakeGatewayWebSocket) -> list[object]:
    return [payload.get("type") for payload in ws.sent_json]


def frame_types(ws: FakeGatewayWebSocket) -> list[str]:
    return [f"json:{frame[1].get('type')}" if frame[0] == "json" else "binary" for frame in ws.sent_frames]


def error_codes(ws: FakeGatewayWebSocket) -> list[object]:
    return [payload["code"] for payload in ws.sent_json if payload.get("type") == "error"]


def session_close_reasons(ws: FakeGatewayWebSocket) -> list[object]:
    return [payload["reason"] for payload in ws.sent_json if payload.get("type") == "session_close"]


async def wait_for_session_start_ack(ws: FakeGatewayWebSocket) -> str:
    await wait_until(lambda: json_types(ws) == ["session_start_ack"])
    return str(ws.sent_json[0]["session_id"])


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
