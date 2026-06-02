from __future__ import annotations

import asyncio
import logging
import time
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Protocol

from cloud_new.app.protocol_errors import ProtocolFrameError
from cloud_new.audio import (
    AudioEndpointDecision,
    AudioEndpointDetector,
    BypassInputAudioEnhancer,
    InputAudioEnhancer,
    InputEnhanceMetrics,
    create_endpoint_detector,
)
from cloud_new.pipeline.control_intent_classifier import ControlIntentClassifier, ControlProbeResult
from cloud_new.pipeline.types import (
    AudioTurnInput,
    AudioUploadInfo,
    DeviceSessionInfo,
    derive_agent_session_key,
    new_session_id,
    new_turn_id,
)
from cloud_new.pipeline.voice_pipeline import PipelineAudioChunk, PipelineError, VoicePipeline


_LOG = logging.getLogger(__name__)
_BUSY_RECV_POLL_TIMEOUT_S = 0.5
_DEFAULT_SESSION_IDLE_TIMEOUT_S = 45.0
_DEFAULT_INPUT_AUDIO_GAP_FINAL_TIMEOUT_S = 0.3
_OUTPUT_HARD_MUTE_S = 1.5
_ECHO_GUARD_TEXT_TTL_S = 10.0
_ECHO_GUARD_SHORT_TEXT_CHARS = 2
_ECHO_GUARD_SHORT_FILLER_CHARS = frozenset(
    "\u55ef\u6069\u554a\u963f\u5443\u989d\u54e6\u5594\u5662\u5514\u54ce\u8bf6\u6b38\u54c8\u5475\u563f\u5440\u5450"
)
_ECHO_GUARD_SHORT_FILLER_MAX_CHARS = 4
_ECHO_GUARD_LCS_THRESHOLD = 0.85
_ECHO_GUARD_MAX_TEXTS = 8
_PUBLIC_ERROR_MESSAGES = {
    "internal_error": "internal error",
    "asr_failed": "ASR failed",
    "asr_provider_busy": "ASR provider busy",
    "agent_failed": "Agent failed",
    "tts_failed": "TTS failed",
    "tts_provider_busy": "TTS provider busy",
    "audio_normalize_failed": "audio normalize failed",
    "server_busy": "server busy",
}
_BUSY_ERROR_CODES = {"voice_pipeline_busy", "asr_provider_busy", "tts_provider_busy"}


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _normalize_echo_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in normalized if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def _lcs_coverage(source: str, candidate: str) -> float:
    if not source or not candidate:
        return 0.0
    previous = [0] * (len(candidate) + 1)
    for source_char in source:
        current = [0]
        for index, candidate_char in enumerate(candidate, start=1):
            if source_char == candidate_char:
                current.append(previous[index - 1] + 1)
            else:
                current.append(max(previous[index], current[-1]))
        previous = current
    return previous[-1] / len(source)


def _is_short_filler_text(text: str) -> bool:
    return len(text) <= _ECHO_GUARD_SHORT_FILLER_MAX_CHARS and all(
        char in _ECHO_GUARD_SHORT_FILLER_CHARS for char in text
    )


@dataclass(frozen=True)
class DeviceAudioStreamConfig:
    """单向音频能力；session_start 会分别上报 input/output。"""

    format: str = "pcm_s16le"
    sample_rate: int = 16000
    channels: int = 1
    bits_per_sample: int = 16
    gain_db: int = 0


@dataclass(frozen=True)
class DeviceAudioConfig:
    """设备本次连接上报的音频能力；Cloud MVP 不持久记录。"""

    input: DeviceAudioStreamConfig = field(default_factory=DeviceAudioStreamConfig)
    output: DeviceAudioStreamConfig = field(default_factory=DeviceAudioStreamConfig)


class DeviceWebSocketTransport(Protocol):
    """DeviceSession 拥有的最小 WebSocket I/O 接口。"""

    async def recv_frame(self, timeout_s: float | None = None) -> dict[str, object] | bytes: ...

    async def recv_json(self, timeout_s: float | None = None) -> dict[str, object]: ...

    async def recv_binary(self) -> bytes: ...

    async def send_json(self, payload: dict[str, object]) -> None: ...

    async def send_binary(self, payload: bytes) -> None: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class _VoiceJob:
    trace_id: str | None = None
    turn_id: str | None = None
    transcript: str | None = None
    control_probe_result: ControlProbeResult | None = None
    wake_greeting: bool = False
    ready: asyncio.Event | None = None


@dataclass(frozen=True)
class _RecentOutputText:
    turn_id: str | None
    normalized: str
    sent_at: float


@dataclass(frozen=True)
class StreamingAsrEvent:
    """流式 ASR 输出的最小事件；第一阶段只关心 partial/final 文本。"""

    event_type: str
    text: str


@dataclass(frozen=True)
class StreamingAsrMetadata:
    """创建单个上行音频流时传给 ASR session 的固定元数据。"""

    session_id: str
    turn_id: str
    stream_id: str
    trace_id: str | None
    upload: AudioUploadInfo


class StreamingAsrSession(Protocol):
    async def accept_audio(self, pcm: bytes) -> list[StreamingAsrEvent]: ...

    async def finish(self, *, reason: str | None) -> list[StreamingAsrEvent]: ...

    async def close(self) -> None: ...


StreamingAsrSessionFactory = Callable[[StreamingAsrMetadata], StreamingAsrSession]
EndpointDetectorFactory = Callable[[DeviceAudioStreamConfig], AudioEndpointDetector]
InputAudioEnhancerFactory = Callable[[DeviceAudioStreamConfig], InputAudioEnhancer]


@dataclass
class _ActiveAudioStream:
    metadata: StreamingAsrMetadata
    asr_session: StreamingAsrSession
    endpoint_detector: AudioEndpointDetector
    input_enhancer: InputAudioEnhancer
    started_at: float
    last_audio_at: float
    pending_gap_final: bool = False
    bytes_received: int = 0
    created_during_output: bool = False


class _BufferedStreamingAsrSession:
    """默认流式 ASR 兜底：收集 PCM，在 ASR finish 时复用现有 one-shot ASR。"""

    def __init__(self, *, pipeline: VoicePipeline, metadata: StreamingAsrMetadata) -> None:
        self._pipeline = pipeline
        self._metadata = metadata
        self._chunks: list[bytes] = []

    async def accept_audio(self, pcm: bytes) -> list[StreamingAsrEvent]:
        self._chunks.append(pcm)
        return []

    async def finish(self, *, reason: str | None) -> list[StreamingAsrEvent]:
        audio = AudioTurnInput(
            audio=b"".join(self._chunks),
            upload=self._metadata.upload,
            trace_id=self._metadata.trace_id,
        )
        transcript = await self._pipeline.transcribe_audio(audio)
        return [StreamingAsrEvent(event_type="final", text=transcript)]

    async def close(self) -> None:
        self._chunks.clear()


class DeviceSession:
    """单设备连接 owner：接收设备消息，串行调用 VoicePipeline，并直接下发结果。"""

    def __init__(
        self,
        *,
        device_id: str,
        pipeline: VoicePipeline,
        transport: DeviceWebSocketTransport,
        audio_config: DeviceAudioConfig | None = None,
        idle_timeout_s: float | None = _DEFAULT_SESSION_IDLE_TIMEOUT_S,
        input_audio_gap_final_timeout_s: float | None = _DEFAULT_INPUT_AUDIO_GAP_FINAL_TIMEOUT_S,
        streaming_asr_factory: StreamingAsrSessionFactory | None = None,
        endpoint_detector_factory: EndpointDetectorFactory | None = None,
        input_audio_enhancer_factory: InputAudioEnhancerFactory | None = None,
        control_intent_classifier: ControlIntentClassifier | None = None,
        voice_stop_output_enabled: bool = False,
    ) -> None:
        self.device_id = device_id
        self.audio_config = audio_config or DeviceAudioConfig()
        self._pipeline = pipeline
        self._transport = transport
        self._idle_timeout_s = idle_timeout_s
        self._input_audio_gap_final_timeout_s = input_audio_gap_final_timeout_s
        self._streaming_asr_factory = streaming_asr_factory or self._create_buffered_streaming_asr_session
        self._endpoint_detector_factory = endpoint_detector_factory or create_endpoint_detector
        self._input_audio_enhancer_factory = (
            input_audio_enhancer_factory
            or (lambda _config: BypassInputAudioEnhancer(reason="not_configured"))
        )
        self._control_intent_classifier = control_intent_classifier
        self._voice_stop_output_enabled = voice_stop_output_enabled
        self._active_session_id: str | None = None
        self._agent_session_key: str | None = None
        self._active_audio_stream: _ActiveAudioStream | None = None
        self._input_stream_index = 0
        self._current_turn_id: str | None = None
        self._voice_jobs: asyncio.Queue[_VoiceJob] = asyncio.Queue(maxsize=1)
        self._voice_worker_task: asyncio.Task[None] | None = None
        self._voice_busy = False
        self._send_lock = asyncio.Lock()
        self._output_started_at: float | None = None
        self._output_turn_id: str | None = None
        self._output_turn_done = False
        self._recent_output_texts: list[_RecentOutputText] = []
        self._session_idle_started_at: float | None = None
        self._closed = False

    @property
    def is_active(self) -> bool:
        return self._active_session_id is not None and self._agent_session_key is not None

    async def run(self, session_start_payload: dict[str, object]) -> None:
        """接管设备连接；Gateway 调用后不再处理该连接上的普通业务消息。"""
        try:
            session_start_error = self._session_start_error(session_start_payload)
            if session_start_error is not None:
                await self._send_error(session_start_error[0], session_start_error[1], trace_id=_trace_id(session_start_payload))
                await self._send_session_close("protocol_error", session_id=None, trace_id=_trace_id(session_start_payload))
                return
            await self._start_ai_session(session_start_payload)
            self._start_voice_worker()

            # 阶段 1：持续读取同一设备消息；语音耗时任务交给常驻 voice_worker。
            while not self._closed:
                try:
                    frame = await self._transport.recv_frame(timeout_s=self._recv_timeout_s())
                except asyncio.TimeoutError:
                    if self._session_idle_expired():
                        await self._close_session_only("input_audio_idle_timeout")
                        return
                    if await self._finish_input_audio_gap_if_expired():
                        continue
                    if self._session_idle_paused():
                        continue
                    continue
                except ProtocolFrameError as exc:
                    await self._handle_protocol_frame_error(exc, trace_id=None)
                    return
                except (EOFError, ConnectionError):
                    break

                try:
                    keep_running = await self._handle_frame(frame)
                except (EOFError, ConnectionError):
                    break
                if not keep_running:
                    break
        finally:
            await self.close()

    async def close(self, *, reason: str | None = None) -> None:
        """关闭连接；断连或 Gateway 替换同 device_id session 时调用。"""
        if self._closed:
            return
        self._closed = True
        ended_session_id = self._active_session_id
        await self._drop_active_audio_stream()
        if self.is_active or self._current_turn_id is not None:
            await self._end_active_session(trace_id=None, best_effort=True)
        await self._stop_voice_worker()
        if reason is not None:
            await self._best_effort(self._send_session_close(_session_close_reason(reason), session_id=ended_session_id))
        await self._best_effort(self._transport.close())

    def snapshot(self) -> DeviceSessionInfo:
        return DeviceSessionInfo(
            device_id=self.device_id,
            active_session_id=self._active_session_id,
            current_turn_id=self._current_turn_id,
        )

    async def _handle_frame(self, frame: dict[str, object] | bytes) -> bool:
        if isinstance(frame, bytes):
            await self._handle_audio_stream_binary(frame)
            return True
        return await self._handle_json(frame)

    async def _handle_json(self, payload: dict[str, object]) -> bool:
        return await self._handle_ai_session_json(payload)

    async def _handle_ai_session_json(self, payload: dict[str, object]) -> bool:
        message_type = payload.get("type")
        if message_type == "wake_start":
            await self._handle_wake_start(payload)
            return True
        if message_type == "turn_terminate":
            await self._handle_turn_terminate(payload)
            return True
        if message_type == "session_close":
            return await self._handle_session_close(payload)
        await self._send_error("unsupported_message_type", f"unsupported message type: {message_type}", trace_id=_trace_id(payload))
        await self._send_ai_session_close_and_close("protocol_error", trace_id=_trace_id(payload), best_effort=True)
        return False

    def _session_start_error(self, payload: dict[str, object]) -> tuple[str, str] | None:
        if payload.get("type") != "session_start":
            return ("expected_session_start", "first message must be session_start")
        if payload.get("client_id") != self.device_id:
            return ("invalid_session_start", "session_start client_id does not match current session")
        return None

    async def _start_ai_session(self, payload: dict[str, object]) -> None:
        session_id = new_session_id()
        self._active_session_id = session_id
        self._agent_session_key = derive_agent_session_key(self.device_id, session_id)
        self._current_turn_id = None
        await self._send_json(
            {
                "type": "session_start_ack",
                "accepted": True,
                "client_id": self.device_id,
                "session_id": session_id,
                "trace_id": _trace_id(payload),
                "input_media_config": self._media_config_json(self.audio_config.input),
                "output_media_config": self._media_config_json(self.audio_config.output),
            }
        )
        self._restart_session_idle_timer()

    async def _handle_wake_start(self, payload: dict[str, object]) -> None:
        trace_id = _trace_id(payload)
        if not self.is_active or not self._active_session_id:
            await self._send_error("session_not_started", "session is not started", trace_id=trace_id)
            return
        try:
            session_id = _required_str(payload, "session_id")
        except ValueError as exc:
            await self._send_error("session_id_mismatch", str(exc), trace_id=trace_id)
            return
        if session_id != self._active_session_id:
            await self._send_error("session_id_mismatch", "wake_start session_id does not match active session", session_id=session_id, trace_id=trace_id)
            return
        if not bool(payload.get("cold_start_warmup", False)):
            return
        if self._is_voice_busy():
            await self._send_error("server_busy", "server is busy", session_id=session_id, trace_id=trace_id)
            return
        await self._start_wake_greeting_turn(session_id=session_id, trace_id=trace_id)

    async def _handle_turn_terminate(self, payload: dict[str, object]) -> None:
        trace_id = _trace_id(payload)
        active_session_id = self._active_session_id
        if active_session_id is None:
            await self._send_error("session_not_started", "session is not started", trace_id=trace_id)
            return

        try:
            session_id = _required_str(payload, "session_id")
            turn_id = _required_str(payload, "turn_id")
            reason = _required_str(payload, "reason")
        except ValueError as exc:
            await self._send_error("invalid_turn_terminate", str(exc), session_id=active_session_id, trace_id=trace_id)
            return

        if session_id != active_session_id:
            await self._send_error(
                "session_id_mismatch",
                "turn_terminate session_id does not match active session",
                session_id=active_session_id,
                turn_id=turn_id,
                trace_id=trace_id,
            )
            return
        if reason != "key_click":
            await self._send_error(
                "invalid_turn_terminate",
                "turn_terminate reason must be key_click",
                session_id=active_session_id,
                turn_id=turn_id,
                trace_id=trace_id,
            )
            return

        active_turn_id = self._current_turn_id
        if active_turn_id is None:
            await self._send_turn_terminate_ack(
                session_id=active_session_id,
                turn_id=turn_id,
                trace_id=trace_id,
                accepted=False,
                reason="no_active_turn",
            )
            return
        if turn_id != active_turn_id:
            await self._send_turn_terminate_ack(
                session_id=active_session_id,
                turn_id=turn_id,
                trace_id=trace_id,
                accepted=False,
                reason="turn_mismatch",
            )
            return

        _LOG.info(
            "turn terminate accepted session=%s turn=%s reason=%s",
            active_session_id,
            turn_id,
            reason,
        )
        stream = self._detach_active_audio_stream()
        self._cancel_voice_job_without_wait()
        self._clear_output_context()
        self._restart_session_idle_timer()
        await self._send_turn_terminate_ack(
            session_id=active_session_id,
            turn_id=turn_id,
            trace_id=trace_id,
            accepted=True,
            reason=reason,
        )
        if stream is not None:
            asyncio.create_task(self._close_audio_stream(stream))

    async def _handle_session_close(self, payload: dict[str, object]) -> bool:
        trace_id = _trace_id(payload)
        active_session_id = self._active_session_id
        if active_session_id is None:
            await self._end_active_session(trace_id=trace_id, best_effort=True)
            return False

        try:
            session_id = _required_str(payload, "session_id")
        except ValueError as exc:
            await self._send_error("session_id_mismatch", str(exc), session_id=active_session_id, trace_id=trace_id)
            return True
        if session_id != active_session_id:
            await self._send_error(
                "session_id_mismatch",
                "session_close session_id does not match active session",
                session_id=active_session_id,
                trace_id=trace_id,
            )
            return True
        await self._end_active_session(trace_id=trace_id, best_effort=True)
        return False

    async def _handle_protocol_frame_error(self, exc: ProtocolFrameError, *, trace_id: str | None) -> None:
        session_id = self._active_session_id
        if session_id is None:
            await self._send_error(exc.code, exc.message, trace_id=trace_id)
            await self._send_session_close("protocol_error", session_id=None, trace_id=trace_id)
            await self.close()
            return

        await self._send_error(exc.code, exc.message, session_id=session_id, trace_id=trace_id)
        await self._send_ai_session_close_and_close("protocol_error", trace_id=trace_id, best_effort=True)

    async def _handle_audio_stream_binary(self, payload: bytes) -> None:
        if self._is_output_hard_muted():
            _LOG.info(
                "output hard mute dropped input session=%s turn=%s bytes_len=%s",
                self._active_session_id,
                self._output_turn_id,
                len(payload),
            )
            await self._drop_active_audio_stream()
            return

        stream = self._active_audio_stream
        if stream is None:
            stream = self._create_ai_input_stream(trace_id=None)
            self._active_audio_stream = stream

        stream.last_audio_at = time.monotonic()
        stream.bytes_received += len(payload)
        stream.pending_gap_final = True
        processed_payload, metrics = await self._enhance_input_audio(stream, payload)
        if not processed_payload:
            self._log_input_enhance_metrics(stream, metrics, endpoint_result="buffering")
            return
        try:
            # ASR provider 卡住时也要受 session idle deadline 约束，不能只依赖 recv timeout。
            events = await self._wait_stream_asr_events(stream.asr_session.accept_audio(processed_payload), stream)
        except asyncio.TimeoutError:
            self._log_input_enhance_metrics(stream, metrics, endpoint_result="input_audio_idle_timeout")
            await self._close_session_only("input_audio_idle_timeout")
            return
        except PipelineError as exc:
            self._log_input_enhance_metrics(stream, metrics, endpoint_result=f"asr_error:{exc.code}")
            await self._drop_active_audio_stream(stream)
            await self._handle_stream_asr_error(exc, stream.metadata)
            return
        final_seen = await self._handle_stream_asr_events(stream, events)
        if final_seen or self._active_audio_stream is not stream:
            self._log_input_enhance_metrics(stream, metrics, endpoint_result="asr_final")
            return

        decision = stream.endpoint_detector.accept_audio(payload)
        self._log_input_enhance_metrics(stream, metrics, endpoint_decision=decision)
        if decision.endpoint:
            _LOG.info(
                "audio stream endpoint session=%s turn=%s stream=%s speech_ms=%s silence_ms=%s rms=%s",
                stream.metadata.session_id,
                stream.metadata.turn_id,
                stream.metadata.stream_id,
                decision.speech_ms,
                decision.silence_ms,
                decision.rms,
            )
            await self._finish_endpoint_and_continue_stream(stream, reason="server_vad_endpoint")

    async def _enhance_input_audio(
        self,
        stream: _ActiveAudioStream,
        payload: bytes,
    ) -> tuple[bytes, InputEnhanceMetrics | None]:
        try:
            result = await stream.input_enhancer.accept_audio(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.warning(
                "input enhancer failed unexpectedly; bypassing raw PCM session=%s stream=%s bytes_len=%s",
                stream.metadata.session_id,
                stream.metadata.stream_id,
                len(payload),
                exc_info=True,
            )
            return payload, None
        return result.pcm, result.metrics

    def _log_input_enhance_metrics(
        self,
        stream: _ActiveAudioStream,
        metrics: InputEnhanceMetrics | None,
        *,
        endpoint_decision: AudioEndpointDecision | None = None,
        endpoint_result: str | None = None,
    ) -> None:
        if metrics is None:
            return
        if endpoint_result is None:
            if endpoint_decision is None:
                endpoint_result = ""
            elif endpoint_decision.endpoint:
                endpoint_result = "endpoint"
            elif endpoint_decision.is_speech:
                endpoint_result = "speech"
            else:
                endpoint_result = "silence"
        _LOG.debug(
            "input enhancer metrics session=%s stream=%s input_rms_dbfs=%.1f output_rms_dbfs=%.1f "
            "gain_db=%.1f input_peak_dbfs=%.1f peak_dbfs=%.1f clip_count=%s endpoint_result=%s bypass_reason=%s",
            stream.metadata.session_id,
            stream.metadata.stream_id,
            metrics.raw_rms_dbfs,
            metrics.processed_rms_dbfs,
            metrics.gain_db,
            metrics.raw_peak_dbfs,
            metrics.processed_peak_dbfs,
            metrics.clip_count,
            endpoint_result,
            metrics.bypass_reason or "",
        )

    async def _finish_active_audio_stream(self, stream: _ActiveAudioStream, *, reason: str | None) -> None:
        _LOG.info(
            "audio stream ending session=%s turn=%s stream=%s bytes_len=%s reason=%s",
            stream.metadata.session_id,
            stream.metadata.turn_id,
            stream.metadata.stream_id,
            stream.bytes_received,
            reason or "",
        )
        try:
            # finish 可能触发 provider flush/final，仍然沿用同一个 final 文本 deadline。
            events = await self._wait_stream_asr_events(stream.asr_session.finish(reason=reason), stream)
        except asyncio.TimeoutError:
            await self._close_session_only("input_audio_idle_timeout")
            return
        except PipelineError as exc:
            await self._drop_active_audio_stream(stream)
            await self._handle_stream_asr_error(exc, stream.metadata)
            return

        final_seen = await self._handle_stream_asr_events(stream, events)
        if not final_seen:
            await self._drop_active_audio_stream(stream)

    async def _finish_endpoint_and_continue_stream(self, stream: _ActiveAudioStream, *, reason: str) -> None:
        stream.pending_gap_final = False
        try:
            events = await self._wait_stream_asr_events(stream.asr_session.finish(reason=reason), stream)
        except asyncio.TimeoutError:
            await self._close_session_only("input_audio_idle_timeout")
            return
        except PipelineError as exc:
            if self._is_ignorable_stream_asr_error(exc):
                _LOG.info("stream transcript ignored: code=%s message=%s", exc.code, exc.message)
                await self._reset_stream_endpoint_state(stream)
                return
            await self._drop_active_audio_stream(stream)
            await self._handle_stream_asr_error(exc, stream.metadata)
            return

        final_seen = await self._handle_stream_asr_events(stream, events, close_stream_on_final=False)
        await self._reset_stream_endpoint_state(stream)
        if not final_seen:
            return

    async def _reset_stream_endpoint_state(self, stream: _ActiveAudioStream) -> None:
        # endpoint 只切分当前 utterance，不能结束 WakeNet 后的持续上行 stream。
        with suppress(Exception):
            await stream.asr_session.close()
        stream.metadata = self._ai_streaming_asr_metadata(trace_id=stream.metadata.trace_id)
        stream.asr_session = self._streaming_asr_factory(stream.metadata)
        stream.endpoint_detector.reset_for_next_utterance()
        stream.started_at = time.monotonic()
        stream.pending_gap_final = False

    @staticmethod
    def _is_ignorable_stream_asr_error(exc: PipelineError) -> bool:
        return exc.code in ("audio_empty_transcript", "audio_noise_transcript")

    async def _handle_stream_asr_events(
        self,
        stream: _ActiveAudioStream,
        events: list[StreamingAsrEvent],
        *,
        close_stream_on_final: bool = True,
    ) -> bool:
        final_seen = False
        for event in events:
            text = event.text.strip()
            if not text:
                continue
            if event.event_type == "partial":
                continue
            if event.event_type != "final":
                continue

            final_seen = True
            if close_stream_on_final:
                await self._drop_active_audio_stream(stream)
            await self._handle_final_transcript(stream.metadata, text)
            break
        return final_seen

    async def _handle_final_transcript(self, metadata: StreamingAsrMetadata, transcript: str) -> None:
        """流式 ASR final 到达后，按当前忙闲状态决定进入 Agent 还是只做打断判定。"""
        user_text = transcript.strip()
        if not user_text:
            return
        turn_id = new_turn_id()
        probe_result = await self._classify_control_intent(
            user_text,
            turn_id=turn_id,
            trace_id=metadata.trace_id,
        )
        if (
            probe_result is not None
            and probe_result.route == "control"
            and probe_result.control_id == "stop_output"
            and not self._voice_stop_output_enabled
        ):
            _LOG.info(
                "voice stop ignored session=%s turn=%s text=%s",
                metadata.session_id,
                turn_id,
                user_text,
            )
            return
        if probe_result is None or probe_result.route != "control":
            ignore_reason = self._echo_guard_ignore_reason(user_text)
            if ignore_reason is not None:
                _LOG.info(
                    "echo guard ignored transcript session=%s reason=%s text=%s",
                    metadata.session_id,
                    ignore_reason,
                    user_text,
                )
                return
        await self._start_ai_turn(metadata, user_text, turn_id=turn_id, control_probe_result=probe_result)

    async def _start_ai_turn(
        self,
        metadata: StreamingAsrMetadata,
        transcript: str,
        *,
        turn_id: str,
        control_probe_result: ControlProbeResult | None,
    ) -> None:
        if self._is_voice_busy():
            await self._cancel_voice_job()
        ready = asyncio.Event()
        try:
            self._voice_jobs.put_nowait(
                _VoiceJob(
                    turn_id=turn_id,
                    trace_id=metadata.trace_id,
                    transcript=transcript,
                    control_probe_result=control_probe_result,
                    ready=ready,
                )
            )
        except asyncio.QueueFull:
            await self._send_error("server_busy", "server is busy", trace_id=metadata.trace_id)
            return
        self._pause_session_idle_timer()
        self._current_turn_id = turn_id
        self._reset_output_context_for_turn(turn_id)
        try:
            await self._send_turn_new(metadata, turn_id=turn_id, text=transcript)
        finally:
            ready.set()

    async def _start_wake_greeting_turn(self, *, session_id: str, trace_id: str | None) -> None:
        turn_id = new_turn_id()
        ready = asyncio.Event()
        try:
            self._voice_jobs.put_nowait(_VoiceJob(turn_id=turn_id, trace_id=trace_id, wake_greeting=True, ready=ready))
        except asyncio.QueueFull:
            await self._send_error("server_busy", "server is busy", session_id=session_id, trace_id=trace_id)
            return
        self._pause_session_idle_timer()
        self._current_turn_id = turn_id
        self._reset_output_context_for_turn(turn_id)
        metadata = self._wake_turn_metadata(session_id=session_id, turn_id=turn_id, trace_id=trace_id)
        try:
            await self._send_turn_new(metadata, turn_id=turn_id, text="")
        finally:
            ready.set()

    async def _handle_stream_asr_error(self, exc: PipelineError, metadata: StreamingAsrMetadata) -> None:
        if self._is_ignorable_stream_asr_error(exc):
            _LOG.info("stream transcript ignored: code=%s message=%s", exc.code, exc.message)
            return
        _LOG.info("stream ASR failed: code=%s message=%s", exc.code, exc.message)
        await self._send_error(exc.code, exc.message, session_id=metadata.session_id, turn_id=metadata.turn_id, trace_id=metadata.trace_id, stream_id=metadata.stream_id)

    async def _end_active_session(self, *, trace_id: str | None = None, best_effort: bool, cancel_worker: bool = True) -> None:
        if cancel_worker:
            self._cancel_voice_worker()

        self._active_session_id = None
        self._agent_session_key = None
        self._current_turn_id = None
        self._clear_output_context()
        return

    def _start_voice_worker(self) -> None:
        if self._voice_worker_task is None or self._voice_worker_task.done():
            self._voice_worker_task = asyncio.create_task(self._voice_worker())

    async def _stop_voice_worker(self) -> None:
        self._cancel_voice_worker()
        if self._voice_worker_task is None:
            return
        with suppress(asyncio.CancelledError):
            await self._voice_worker_task

    def _cancel_voice_worker(self) -> None:
        self._pipeline.set_cancel_requested(True)
        self._discard_pending_voice_jobs()
        if self._voice_worker_task is not None and not self._voice_worker_task.done():
            self._voice_worker_task.cancel()

    async def _cancel_voice_job(self) -> None:
        """业务 cancel 只停当前 voice job；随后重启常驻 worker 继续服务本 session。"""
        self._cancel_voice_worker()
        if self._voice_worker_task is not None:
            with suppress(asyncio.CancelledError):
                await self._voice_worker_task
        self._voice_busy = False
        self._current_turn_id = None
        self._start_voice_worker()

    def _cancel_voice_job_without_wait(self) -> None:
        """KEY 终止先断开 active turn；voice worker 取消收尾不阻塞 ACK。"""
        self._cancel_voice_worker()
        task = self._voice_worker_task
        self._voice_busy = False
        self._current_turn_id = None
        if task is None or task.done():
            self._start_voice_worker()
            return
        asyncio.create_task(self._restart_voice_worker_after_cancel(task))

    async def _restart_voice_worker_after_cancel(self, task: asyncio.Task[None]) -> None:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            _LOG.info("cancelled voice worker finished with error", exc_info=True)
        finally:
            if self._voice_worker_task is task and not self._closed and self.is_active:
                self._start_voice_worker()

    def _discard_pending_voice_jobs(self) -> None:
        while not self._voice_jobs.empty():
            with suppress(asyncio.QueueEmpty):
                self._voice_jobs.get_nowait()
                self._voice_jobs.task_done()

    def _is_voice_busy(self) -> bool:
        return self._voice_busy or not self._voice_jobs.empty()

    def _recv_timeout_s(self) -> float | None:
        """Return the next local timer deadline for recv polling."""
        now = time.monotonic()
        deadlines: list[float] = []
        idle_deadline = self._session_idle_deadline()
        if idle_deadline is not None:
            deadlines.append(idle_deadline)
        gap_deadline = self._input_audio_gap_deadline()
        if gap_deadline is not None:
            deadlines.append(gap_deadline)
        if self._session_idle_paused():
            deadlines.append(now + _BUSY_RECV_POLL_TIMEOUT_S)
        if not deadlines:
            return None
        return max(0.0, min(deadlines) - now)

    def _input_audio_gap_deadline(self) -> float | None:
        stream = self._active_audio_stream
        if (
            stream is None
            or not stream.pending_gap_final
            or self._input_audio_gap_final_timeout_s is None
        ):
            return None
        return stream.last_audio_at + self._input_audio_gap_final_timeout_s

    async def _finish_input_audio_gap_if_expired(self) -> bool:
        stream = self._active_audio_stream
        deadline = self._input_audio_gap_deadline()
        if stream is None or deadline is None or time.monotonic() < deadline:
            return False
        _LOG.info(
            "input audio gap timeout session=%s turn=%s stream=%s bytes_len=%s",
            stream.metadata.session_id,
            stream.metadata.turn_id,
            stream.metadata.stream_id,
            stream.bytes_received,
        )
        await self._finish_endpoint_and_continue_stream(stream, reason="input_audio_gap_timeout")
        return True

    def _session_idle_deadline(self) -> float | None:
        if self._idle_timeout_s is None or self._session_idle_started_at is None:
            return None
        return self._session_idle_started_at + self._idle_timeout_s

    def _session_idle_expired(self) -> bool:
        deadline = self._session_idle_deadline()
        return deadline is not None and time.monotonic() >= deadline

    def _session_idle_remaining_s(self) -> float | None:
        deadline = self._session_idle_deadline()
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    def _session_idle_paused(self) -> bool:
        return self._is_voice_busy() or self._is_output_turn_in_progress()

    def _pause_session_idle_timer(self) -> None:
        self._session_idle_started_at = None

    def _restart_session_idle_timer(self) -> None:
        if self._idle_timeout_s is not None:
            self._session_idle_started_at = time.monotonic()

    async def _close_session_only(self, reason: str) -> None:
        """流式 ASR 主动超时只下发关闭通知，不再补额外事件。"""
        if self._closed:
            return
        await self._send_ai_session_close_and_close(_session_close_reason(reason), best_effort=True)

    async def _send_ai_session_close_and_close(
        self,
        reason: str,
        *,
        trace_id: str | None = None,
        best_effort: bool,
        cancel_worker: bool = True,
    ) -> None:
        if self._closed:
            return
        self._closed = True
        session_id = self._active_session_id
        await self._drop_active_audio_stream()
        if cancel_worker:
            self._cancel_voice_worker()
        self._active_session_id = None
        self._agent_session_key = None
        self._current_turn_id = None
        self._clear_output_context()

        send_close = self._send_session_close(reason, session_id=session_id, trace_id=trace_id)
        if best_effort:
            await self._best_effort(send_close)
        else:
            await send_close

        current_task = asyncio.current_task()
        if cancel_worker and self._voice_worker_task is not None and self._voice_worker_task is not current_task:
            with suppress(asyncio.CancelledError):
                await self._voice_worker_task
        await self._best_effort(self._transport.close())

    async def _drop_active_audio_stream(self, stream: _ActiveAudioStream | None = None) -> None:
        active_stream = self._detach_active_audio_stream(stream)
        if active_stream is None:
            return
        await self._close_audio_stream(active_stream)

    def _detach_active_audio_stream(self, stream: _ActiveAudioStream | None = None) -> _ActiveAudioStream | None:
        active_stream = self._active_audio_stream
        if active_stream is None:
            return None
        if stream is not None and active_stream is not stream:
            return None
        self._active_audio_stream = None
        return active_stream

    async def _close_audio_stream(self, active_stream: _ActiveAudioStream) -> None:
        await self._best_effort(active_stream.asr_session.close())
        await self._best_effort(active_stream.input_enhancer.close())
        with suppress(Exception):
            active_stream.endpoint_detector.close()

    async def _wait_stream_asr_events(
        self,
        awaitable: Awaitable[list[StreamingAsrEvent]],
        stream: _ActiveAudioStream,
    ) -> list[StreamingAsrEvent]:
        timeout_s = self._stream_asr_text_remaining_s(stream)
        if timeout_s is None:
            return await awaitable
        return await asyncio.wait_for(awaitable, timeout=timeout_s)

    def _stream_asr_text_remaining_s(self, stream: _ActiveAudioStream) -> float | None:
        return self._session_idle_remaining_s()

    def _create_buffered_streaming_asr_session(self, metadata: StreamingAsrMetadata) -> StreamingAsrSession:
        return _BufferedStreamingAsrSession(pipeline=self._pipeline, metadata=metadata)

    def _create_ai_input_stream(self, *, trace_id: str | None) -> _ActiveAudioStream:
        metadata = self._ai_streaming_asr_metadata(trace_id=trace_id)
        now = time.monotonic()
        return _ActiveAudioStream(
            metadata=metadata,
            asr_session=self._streaming_asr_factory(metadata),
            endpoint_detector=self._endpoint_detector_factory(self.audio_config.input),
            input_enhancer=self._input_audio_enhancer_factory(self.audio_config.input),
            started_at=now,
            last_audio_at=now,
            created_during_output=self._is_output_turn_in_progress(),
        )

    def _ai_streaming_asr_metadata(self, *, trace_id: str | None) -> StreamingAsrMetadata:
        self._input_stream_index += 1
        input_config = self.audio_config.input
        return StreamingAsrMetadata(
            session_id=self._active_session_id or "",
            turn_id=new_turn_id(),
            stream_id=f"input_{self._input_stream_index}",
            trace_id=trace_id,
            upload=AudioUploadInfo(
                audio_format=input_config.format,
                sample_rate=input_config.sample_rate,
                channels=input_config.channels,
                bits_per_sample=input_config.bits_per_sample,
            ),
        )

    def _wake_turn_metadata(self, *, session_id: str, turn_id: str, trace_id: str | None) -> StreamingAsrMetadata:
        input_config = self.audio_config.input
        return StreamingAsrMetadata(
            session_id=session_id,
            turn_id=turn_id,
            stream_id="wake_start",
            trace_id=trace_id,
            upload=AudioUploadInfo(
                audio_format=input_config.format,
                sample_rate=input_config.sample_rate,
                channels=input_config.channels,
                bits_per_sample=input_config.bits_per_sample,
            ),
        )

    async def _voice_worker(self) -> None:
        while True:
            job = await self._voice_jobs.get()
            self._voice_busy = True
            try:
                if job.ready is not None:
                    await job.ready.wait()
                if job.transcript is not None and job.turn_id is not None:
                    await self._run_stream_transcript_turn(
                        transcript=job.transcript,
                        turn_id=job.turn_id,
                        trace_id=job.trace_id,
                        control_probe_result=job.control_probe_result,
                    )
                elif job.wake_greeting and job.turn_id is not None:
                    await self._run_wake_greeting_turn(
                        turn_id=job.turn_id,
                        trace_id=job.trace_id,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.info("device session voice worker failed", exc_info=True)
                await self._send_error("internal_error", "internal error", turn_id=job.turn_id, trace_id=job.trace_id)
            finally:
                if job.turn_id is not None and self._current_turn_id == job.turn_id:
                    self._current_turn_id = None
                self._voice_busy = False
                if self.is_active and self._session_idle_started_at is None and not self._is_output_turn_in_progress():
                    self._restart_session_idle_timer()
                self._voice_jobs.task_done()

    async def _run_transcript_turn(
        self,
        *,
        transcript: str,
        turn_id: str,
        trace_id: str | None,
        turn_started: float,
        source: str,
        control_probe_result: ControlProbeResult | None,
    ) -> None:
        # 阶段 1：ASR final 文本统一进入控制意图分类器；控制类文本不进入 Agent/TTS。
        user_text = transcript.strip()
        _LOG.info(
            "%s turn route start turn_id=%s agent_session_key=%s route_ms=%s user_text=%s",
            source,
            turn_id,
            self._agent_session_key,
            _elapsed_ms(turn_started),
            user_text,
        )

        probe_result = control_probe_result
        if probe_result is not None and probe_result.route == "control" and probe_result.control_id is not None:
            await self._execute_control_intent(
                probe_result.control_id,
                turn_id=turn_id,
                trace_id=trace_id,
                turn_started=turn_started,
            )
            return

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            await self._send_chunk_if_active(
                chunk,
                turn_id=turn_id,
                trace_id=trace_id,
                turn_elapsed_ms=_elapsed_ms(turn_started),
            )

        async def send_reply_text(text: str, *, kind: str, chunk_index: int) -> None:
            await self._send_reply_text_if_active(
                text,
                kind=kind,
                chunk_index=chunk_index,
                turn_id=turn_id,
                trace_id=trace_id,
                turn_elapsed_ms=_elapsed_ms(turn_started),
            )

        # 阶段 2：普通文本交给 VoicePipeline；发送细节通过窄回调留在 DeviceSession。
        await self._pipeline.run_text_turn(
            device_id=self.device_id,
            session_id=self._active_session_id or "",
            agent_session_key=self._agent_session_key or "",
            turn_id=turn_id,
            trace_id=trace_id,
            user_text=user_text,
            kind="reply",
            agent_hint=None,
            send_chunk=send_chunk,
            send_reply_text=send_reply_text,
        )
        await self._send_turn_done_if_active(turn_id, trace_id, turn_started)

    async def _classify_control_intent(
        self,
        user_text: str,
        *,
        turn_id: str,
        trace_id: str | None,
    ) -> ControlProbeResult | None:
        if self._control_intent_classifier is None:
            return None
        session_id = self._active_session_id
        if session_id is None:
            return None
        try:
            return await self._control_intent_classifier.classify(
                user_text=user_text,
                device_id=self.device_id,
                session_id=session_id,
                turn_id=turn_id,
                trace_id=trace_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.info("control classifier degraded: classifier_error turn_id=%s", turn_id)
            return ControlProbeResult(route="normal", control_id=None, text=None, reason="classifier_error")

    async def _execute_control_intent(
        self,
        control_id: str,
        *,
        turn_id: str,
        trace_id: str | None,
        turn_started: float,
    ) -> None:
        _LOG.info("control execute: control_id=%s turn_id=%s", control_id, turn_id)
        if control_id == "end_session":
            await self._send_ai_session_close_and_close(
                "client_request",
                trace_id=trace_id,
                best_effort=False,
                cancel_worker=False,
            )
            return
        await self._send_turn_done_if_active(turn_id, trace_id, turn_started)

    async def _run_stream_transcript_turn(
        self,
        *,
        transcript: str,
        turn_id: str,
        trace_id: str | None,
        control_probe_result: ControlProbeResult | None,
    ) -> None:
        turn_started = time.monotonic()
        try:
            await self._run_transcript_turn(
                transcript=transcript,
                turn_id=turn_id,
                trace_id=trace_id,
                turn_started=turn_started,
                source="stream",
                control_probe_result=control_probe_result,
            )
        except PipelineError as exc:
            if exc.code == "turn_cancelled" and (self._closed or not self._is_current_turn(turn_id)):
                return
            _LOG.info("stream transcript turn failed: code=%s message=%s", exc.code, exc.message)
            await self._send_error(exc.code, exc.message, turn_id=turn_id, trace_id=trace_id)

    async def _run_wake_greeting_turn(self, *, turn_id: str, trace_id: str | None) -> None:
        turn_started = time.monotonic()

        async def send_chunk(chunk: PipelineAudioChunk) -> None:
            await self._send_chunk_if_active(
                chunk,
                turn_id=turn_id,
                trace_id=trace_id,
                turn_elapsed_ms=_elapsed_ms(turn_started),
            )

        async def send_reply_text(text: str, *, kind: str, chunk_index: int) -> None:
            await self._send_reply_text_if_active(
                text,
                kind=kind,
                chunk_index=chunk_index,
                turn_id=turn_id,
                trace_id=trace_id,
                turn_elapsed_ms=_elapsed_ms(turn_started),
            )

        try:
            await self._pipeline.run_wake_turn(
                device_id=self.device_id,
                session_id=self._active_session_id or "",
                agent_session_key=self._agent_session_key or "",
                turn_id=turn_id,
                trace_id=trace_id,
                send_chunk=send_chunk,
                send_reply_text=send_reply_text,
            )
            await self._send_turn_done_if_active(turn_id, trace_id, turn_started)
        except PipelineError as exc:
            if exc.code == "turn_cancelled" and (self._closed or not self._is_current_turn(turn_id)):
                return
            _LOG.info("wake greeting turn failed: code=%s message=%s", exc.code, exc.message)
            await self._send_error(exc.code, exc.message, turn_id=turn_id, trace_id=trace_id)

    def _is_current_turn(self, turn_id: str) -> bool:
        return not self._closed and self._current_turn_id == turn_id and self.is_active

    def _is_output_hard_muted(self) -> bool:
        if self._output_started_at is None:
            return False
        return time.monotonic() - self._output_started_at < _OUTPUT_HARD_MUTE_S

    def _echo_guard_ignore_reason(self, transcript: str) -> str | None:
        if self._output_started_at is None:
            return None
        now = time.monotonic()
        if now - self._output_started_at > _ECHO_GUARD_TEXT_TTL_S:
            self._prune_recent_output_texts(now)
            return None

        normalized = _normalize_echo_text(transcript)
        if not normalized:
            return "empty_text"
        if len(normalized) <= _ECHO_GUARD_SHORT_TEXT_CHARS:
            return f"short_text:{len(normalized)}"
        if _is_short_filler_text(normalized):
            return f"short_filler:{len(normalized)}"

        candidates = self._recent_output_candidates(now)
        if not candidates:
            return None
        best_coverage = max((_lcs_coverage(normalized, candidate) for candidate in candidates), default=0.0)
        if best_coverage >= _ECHO_GUARD_LCS_THRESHOLD:
            return f"lcs_overlap:{best_coverage:.2f}"
        return None

    def _recent_output_candidates(self, now: float) -> list[str]:
        self._prune_recent_output_texts(now)
        candidates = [item.normalized for item in self._recent_output_texts if item.normalized]
        combined = "".join(candidates)
        if combined:
            candidates.append(combined)
        return candidates

    def _prune_recent_output_texts(self, now: float) -> None:
        self._recent_output_texts = [
            item for item in self._recent_output_texts if now - item.sent_at <= _ECHO_GUARD_TEXT_TTL_S
        ][-_ECHO_GUARD_MAX_TEXTS:]

    def _reset_output_context_for_turn(self, turn_id: str | None) -> None:
        self._output_started_at = None
        self._output_turn_id = turn_id
        self._output_turn_done = False
        self._recent_output_texts.clear()

    def _clear_output_context(self) -> None:
        self._output_started_at = None
        self._output_turn_id = None
        self._output_turn_done = False
        self._recent_output_texts.clear()

    async def _mark_output_started_if_needed(self, turn_id: str | None) -> None:
        if self._output_started_at is not None and self._output_turn_id == turn_id:
            return
        self._output_started_at = time.monotonic()
        self._output_turn_id = turn_id
        self._output_turn_done = False
        await self._drop_active_audio_stream()

    def _is_output_turn_in_progress(self) -> bool:
        return (
            self._output_started_at is not None
            and self._output_turn_id is not None
            and self._current_turn_id == self._output_turn_id
            and not self._output_turn_done
        )

    def _remember_output_text(self, turn_id: str | None, text: str) -> None:
        normalized = _normalize_echo_text(text)
        if not normalized:
            return
        now = time.monotonic()
        self._recent_output_texts.append(_RecentOutputText(turn_id=turn_id, normalized=normalized, sent_at=now))
        self._prune_recent_output_texts(now)

    async def _send_chunk_if_active(
        self,
        chunk: PipelineAudioChunk,
        *,
        turn_id: str | None,
        trace_id: str | None,
        turn_elapsed_ms: int | None = None,
    ) -> bool:
        if self._closed or not self.is_active:
            return False
        if turn_id is not None and self._current_turn_id != turn_id:
            return False
        await self._send_pcm_chunk(
            chunk,
            turn_id=turn_id,
            trace_id=trace_id,
            turn_elapsed_ms=turn_elapsed_ms,
        )
        return True

    async def _send_turn_done_if_active(self, turn_id: str, trace_id: str | None, turn_started: float) -> None:
        if not self._is_current_turn(turn_id):
            return
        _LOG.info(
            "send turn_done session=%s turn=%s elapsed_ms=%s",
            self._active_session_id,
            turn_id,
            _elapsed_ms(turn_started),
        )
        await self._send_turn_done(turn_id=turn_id, trace_id=trace_id)
        self._output_turn_done = True
        self._restart_session_idle_timer()
        active_stream = self._active_audio_stream
        if active_stream is not None and active_stream.created_during_output:
            await self._drop_active_audio_stream(active_stream)

    async def _send_reply_text_if_active(
        self,
        text: str,
        *,
        kind: str,
        chunk_index: int,
        turn_id: str | None,
        trace_id: str | None,
        turn_elapsed_ms: int | None = None,
    ) -> bool:
        if self._closed or not self.is_active:
            return False
        if turn_id is not None and self._current_turn_id != turn_id:
            return False
        _LOG.info(
            "send reply_text session=%s turn=%s chunk_index=%s elapsed_ms=%s text=%s",
            self._active_session_id,
            turn_id,
            chunk_index,
            turn_elapsed_ms,
            text,
        )
        await self._send_json(
            {
                "type": "output_text",
                "session_id": self._active_session_id,
                "turn_id": turn_id,
                "trace_id": trace_id,
                "chunk_index": chunk_index,
                "text": text,
            }
        )
        await self._mark_output_started_if_needed(turn_id)
        self._remember_output_text(turn_id, text)
        return True

    async def _send_pcm_chunk(
        self,
        chunk: PipelineAudioChunk,
        *,
        turn_id: str | None,
        trace_id: str | None,
        turn_elapsed_ms: int | None = None,
    ) -> None:
        _LOG.info(
            "send reply_pcm session=%s turn=%s chunk_index=%s elapsed_ms=%s bytes_len=%s duration_ms=%s",
            self._active_session_id,
            turn_id,
            chunk.chunk_index,
            turn_elapsed_ms,
            len(chunk.pcm_bytes),
            chunk.duration_ms,
        )
        async with self._send_lock:
            await self._transport.send_binary(chunk.pcm_bytes)
        await self._mark_output_started_if_needed(turn_id)

    async def _send_turn_new(self, metadata: StreamingAsrMetadata, *, turn_id: str, text: str) -> None:
        await self._send_json(
            {
                "type": "turn_new",
                "session_id": metadata.session_id,
                "turn_id": turn_id,
                "trace_id": metadata.trace_id,
                "data": {"text": text},
            }
        )

    async def _send_turn_done(self, *, turn_id: str, trace_id: str | None) -> None:
        await self._send_json(
            {
                "type": "turn_done",
                "session_id": self._active_session_id,
                "turn_id": turn_id,
                "trace_id": trace_id,
            }
        )

    async def _send_turn_terminate_ack(
        self,
        *,
        session_id: str,
        turn_id: str,
        trace_id: str | None,
        accepted: bool,
        reason: str,
    ) -> None:
        await self._send_json(
            {
                "type": "turn_terminate_ack",
                "session_id": session_id,
                "turn_id": turn_id,
                "trace_id": trace_id,
                "accepted": accepted,
                "reason": reason,
            }
        )

    async def _send_error(
        self,
        code: str,
        message: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        stream_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        public_code = _public_error_code(code)
        await self._send_json(
            {
                "type": "error",
                "code": public_code,
                "message": _public_error_message(public_code, message),
                "retryable": public_code == "server_busy",
                "scope": _error_scope(public_code),
                "session_id": self._active_session_id if session_id is None else session_id,
                "turn_id": turn_id,
                "trace_id": trace_id,
            }
        )

    async def _send_session_close(self, reason: str, *, session_id: str | None, trace_id: str | None = None) -> None:
        await self._send_json(
            {
                "type": "session_close",
                "session_id": session_id,
                "trace_id": trace_id,
                "reason": reason,
            }
        )

    async def _send_json(self, payload: dict[str, object]) -> None:
        async with self._send_lock:
            await self._transport.send_json(_drop_none(payload))

    async def _best_effort(self, action: Awaitable[None]) -> None:
        try:
            await action
        except Exception as exc:
            _LOG.debug("best-effort cleanup send failed: %s", exc)

    def _media_config_json(self, config: DeviceAudioStreamConfig) -> dict[str, object]:
        return {
            "media_type": "audio",
            "format": config.format,
            "sample_rate": config.sample_rate,
            "channels": config.channels,
            "bits_per_sample": config.bits_per_sample,
        }


def _trace_id(payload: dict[str, object]) -> str | None:
    value = payload.get("trace_id")
    return value if isinstance(value, str) and value else None


def _required_str(payload: dict[str, object], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _public_error_message(code: str, message: str) -> str:
    return _PUBLIC_ERROR_MESSAGES.get(code, message)


def _public_error_code(code: str) -> str:
    if code in _BUSY_ERROR_CODES:
        return "server_busy"
    return code


def _error_scope(code: str) -> str:
    if code in {
        "invalid_json",
        "invalid_frame_type",
        "expected_session_start",
        "unsupported_protocol_version",
        "invalid_session_start",
        "invalid_media_config",
        "unsupported_message_type",
        "internal_error",
    }:
        return "connection"
    if code == "turn_not_found":
        return "turn"
    return "session"


def _session_close_reason(reason: str) -> str:
    return {
        "idle_timeout": "input_audio_idle_timeout",
        "session_replaced": "server_shutdown",
    }.get(reason, reason)


def _drop_none(payload: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in payload.items() if value is not None}
