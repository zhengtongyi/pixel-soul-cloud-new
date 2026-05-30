from __future__ import annotations

import asyncio
from collections.abc import Callable

from cloud_new.app import DeviceAudioStreamConfig
from cloud_new.app.device_session import StreamingAsrEvent, StreamingAsrMetadata
from cloud_new.audio.input_enhancer import InputEnhanceMetrics, InputEnhanceResult
from cloud_new.audio.endpoint_detector import AudioEndpointDecision
from cloud_new.pipeline import AudioTurnInput, PipelineAudioChunk, PipelineError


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


class OutputThenBlockingTextPipeline(FakePipeline):
    def __init__(self, *, transcript: str, output_text: str = "playing") -> None:
        super().__init__(transcript=transcript)
        self.output_text = output_text
        self.output_started = asyncio.Event()
        self.release = asyncio.Event()

    async def run_text_turn(self, **kwargs: object) -> None:
        self.text_calls += 1
        send_reply_text = kwargs.get("send_reply_text")
        if send_reply_text is not None:
            await send_reply_text(self.output_text, kind="reply", chunk_index=1)  # type: ignore[misc]
        await kwargs["send_chunk"](audio_chunk(kind="reply", text=self.output_text))  # type: ignore[misc]
        self.output_started.set()
        await self.release.wait()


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


class FakeInputAudioEnhancer:
    def __init__(
        self,
        *,
        processed: bytes | None = None,
        fail: bool = False,
        bypass_reason: str | None = None,
    ) -> None:
        self.processed = processed
        self.fail = fail
        self.bypass_reason = bypass_reason
        self.audio: list[bytes] = []
        self.closed = False

    async def accept_audio(self, pcm: bytes) -> InputEnhanceResult:
        self.audio.append(pcm)
        if self.fail:
            raise RuntimeError("input enhancer failed")
        processed = pcm if self.processed is None else self.processed
        return InputEnhanceResult(
            pcm=processed,
            metrics=InputEnhanceMetrics(
                raw_rms_dbfs=-30.0,
                processed_rms_dbfs=-24.0,
                raw_peak_dbfs=-20.0,
                processed_peak_dbfs=-12.0,
                gain_db=6.0,
                clip_count=0,
                bypass_reason=self.bypass_reason,
            ),
        )

    async def close(self) -> None:
        self.closed = True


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


async def wait_until(predicate: Callable[[], bool], *, timeout_s: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached before timeout")
