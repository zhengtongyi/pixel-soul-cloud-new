from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Awaitable
from typing import Protocol

from cloud_new.app.device_session import DeviceAudioConfig, DeviceAudioStreamConfig, DeviceSession
from cloud_new.app.protocol_errors import ProtocolFrameError


_INPUT_AUDIO_FORMATS = {"pcm_s16le", "wav"}
_OUTPUT_AUDIO_FORMATS = {"pcm_s16le"}
_SAMPLE_RATES = {16000, 24000, 48000}
_CHANNELS = {1}
_BITS_PER_SAMPLE = {16}
_MIN_GAIN_DB = -24
_MAX_GAIN_DB = 24
_PROTOCOL_VERSION = "ai-session-ws/1"
_LOG = logging.getLogger(__name__)


class GatewayWebSocket(Protocol):
    """Gateway 入口使用的最小 WebSocket 能力；具体框架由外层适配。"""

    async def recv_frame(self, timeout_s: float | None = None) -> dict[str, object] | bytes: ...

    async def recv_json(self, timeout_s: float | None = None) -> object: ...

    async def recv_binary(self) -> bytes: ...

    async def send_json(self, payload: dict[str, object]) -> None: ...

    async def send_binary(self, payload: bytes) -> None: ...

    async def close(self) -> None: ...


class DeviceSessionFactory(Protocol):
    def __call__(
        self,
        *,
        device_id: str,
        transport: GatewayWebSocket,
        audio_config: DeviceAudioConfig,
        idle_timeout_s: float | None,
    ) -> DeviceSession: ...


StartupHook = Callable[[], Awaitable[None] | None]


@dataclass(frozen=True)
class _SessionStartInfo:
    payload: dict[str, object]
    device_id: str
    audio_config: DeviceAudioConfig


class _GatewayProtocolError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Gateway:
    """Cloud 设备入口：只处理 session_start，随后把连接交给 DeviceSession。"""

    def __init__(
        self,
        *,
        device_session_factory: DeviceSessionFactory,
        idle_timeout_s: float | None = None,
        startup_hooks: Iterable[StartupHook] | None = None,
    ) -> None:
        self._device_session_factory = device_session_factory
        self._idle_timeout_s = idle_timeout_s
        self._startup_hooks = list(startup_hooks or [])
        self._started = False
        self.sessions: dict[str, DeviceSession] = {}

    async def start(self) -> None:
        """启动 Gateway 依赖的后台任务；必须在 asyncio loop 内调用。"""
        if self._started:
            return
        self._started = True
        for hook in self._startup_hooks:
            result = hook()
            if inspect.isawaitable(result):
                await result

    async def handle_device_ws(self, ws: GatewayWebSocket) -> None:
        """接收一个新连接；普通业务消息不在 Gateway 层处理。"""
        session: DeviceSession | None = None
        try:
            # 阶段 1：只读取第一条 session_start，校验失败直接关闭连接。
            session_start = await self._read_session_start(ws)
            if session_start is None:
                return

            # 阶段 2：先创建新 session；创建失败时保留旧连接继续服务。
            try:
                session = self._device_session_factory(
                    device_id=session_start.device_id,
                    transport=ws,
                    audio_config=session_start.audio_config,
                    idle_timeout_s=self._idle_timeout_s,
                )
            except Exception:
                _LOG.exception("failed to create device session")
                await _send_gateway_protocol_error(ws, "session_create_failed", "session create failed")
                return

            # 阶段 3：新 session 可用后，再关闭并替换同 device_id 旧连接。
            old_session = self.sessions.get(session_start.device_id)
            if old_session is not None:
                await old_session.close(reason="session_replaced")
            self.sessions[session_start.device_id] = session

            # 阶段 4：DeviceSession 接管连接，Gateway 等待其自然结束。
            await session.run(session_start.payload)
        finally:
            if session is None:
                await ws.close()
                return
            if self.sessions.get(session.device_id) is session:
                self.sessions.pop(session.device_id, None)

    async def _read_session_start(self, ws: GatewayWebSocket) -> _SessionStartInfo | None:
        try:
            payload = await ws.recv_json()
            session_start = _parse_session_start_frame(payload)
        except ProtocolFrameError as exc:
            await _send_gateway_protocol_error(ws, exc.code, exc.message)
            return None
        except (EOFError, ConnectionError):
            await _send_gateway_protocol_error(ws, "expected_session_start", "session_start message is required")
            return None
        except _GatewayProtocolError as exc:
            await _send_gateway_protocol_error(ws, exc.code, exc.message)
            return None
        return session_start


def _parse_session_start_frame(payload: object) -> _SessionStartInfo:
    if not isinstance(payload, dict):
        raise _GatewayProtocolError("invalid_json", "first message must be a JSON object")
    if payload.get("type") != "session_start":
        raise _GatewayProtocolError("expected_session_start", "first message must be session_start")
    return _parse_session_start_payload(payload)


def _parse_session_start_payload(payload: dict[object, object]) -> _SessionStartInfo:
    try:
        protocol_version = _required_str(payload, "protocol_version")
    except ValueError as exc:
        raise _GatewayProtocolError("unsupported_protocol_version", str(exc)) from exc
    if protocol_version != _PROTOCOL_VERSION:
        raise _GatewayProtocolError("unsupported_protocol_version", "unsupported protocol_version")

    try:
        client_id = _required_str(payload, "client_id")
    except ValueError as exc:
        raise _GatewayProtocolError("invalid_session_start", str(exc)) from exc
    try:
        input_audio_config = _parse_media_config(
            payload.get("input_media_config"),
            allowed_formats=_INPUT_AUDIO_FORMATS,
            payload_name="input_media_config",
        )
        output_audio_config = _parse_media_config(
            payload.get("output_media_config"),
            allowed_formats=_OUTPUT_AUDIO_FORMATS,
            payload_name="output_media_config",
        )
    except ValueError as exc:
        raise _GatewayProtocolError("invalid_session_start", str(exc)) from exc
    audio_config = DeviceAudioConfig(input=input_audio_config, output=output_audio_config)
    # ai-session-ws/1 exposes client_id; DeviceSession keeps the historical internal name device_id.
    return _SessionStartInfo(payload=dict(payload), device_id=client_id, audio_config=audio_config)


def _parse_media_config(payload: object, *, allowed_formats: set[str], payload_name: str) -> DeviceAudioStreamConfig:
    if not isinstance(payload, dict):
        raise ValueError(f"{payload_name} must be a JSON object")
    media_type = payload.get("media_type")
    if media_type != "audio":
        raise ValueError(f"{payload_name}.media_type must be audio")
    return _parse_stream_config(payload, allowed_formats=allowed_formats, payload_name=payload_name)


def _parse_stream_config(payload: object, *, allowed_formats: set[str], payload_name: str) -> DeviceAudioStreamConfig:
    if not isinstance(payload, dict):
        raise ValueError(f"{payload_name} must be a JSON object")

    audio_format = _required_str(payload, "format")
    if audio_format not in allowed_formats:
        raise ValueError(f"{payload_name}.format is not supported")

    return DeviceAudioStreamConfig(
        format=audio_format,
        sample_rate=_required_int_in(payload, "sample_rate", _SAMPLE_RATES),
        channels=_required_int_in(payload, "channels", _CHANNELS),
        bits_per_sample=_required_int_in(payload, "bits_per_sample", _BITS_PER_SAMPLE),
        gain_db=_optional_int_range(payload, "gain_db", _MIN_GAIN_DB, _MAX_GAIN_DB, default=0),
    )


def _required_str(payload: dict[object, object], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _required_int_in(payload: dict[object, object], name: str, allowed_values: set[int]) -> int:
    value = payload.get(name)
    if type(value) is not int or value not in allowed_values:
        allowed = "/".join(str(item) for item in sorted(allowed_values))
        raise ValueError(f"{name} must be one of {allowed}")
    return value


def _optional_int_range(payload: dict[object, object], name: str, min_value: int, max_value: int, *, default: int) -> int:
    value = payload.get(name, default)
    if type(value) is not int or value < min_value or value > max_value:
        raise ValueError(f"{name} must be an integer from {min_value} to {max_value}")
    return value


async def _send_gateway_protocol_error(ws: GatewayWebSocket, code: str, message: str) -> None:
    await ws.send_json(
        {
            "type": "error",
            "code": code,
            "message": message,
            "retryable": False,
            "scope": "connection",
        }
    )
    await ws.send_json({"type": "session_close", "reason": "protocol_error"})
