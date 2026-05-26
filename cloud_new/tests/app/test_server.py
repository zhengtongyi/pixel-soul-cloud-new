from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import unittest
from unittest.mock import AsyncMock, patch

from cloud_new.app.protocol_errors import ProtocolFrameError
from cloud_new.app.server import WebSocketTransport
from cloud_new.tests.recording import ScenarioRecorder, now_ms

try:
    import websockets
except ImportError:  # pragma: no cover - fallback for environments without websockets
    websockets = None

SCENARIO_RECORD_ENV = "PIXEL_SOUL_APP_SCENARIO_RECORD"


class WebSocketTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_recv_json_accepts_text_json_object(self) -> None:
        connection = FakeConnection([json.dumps({"type": "session_start", "client_id": "device_aabbccddeeff"})])
        transport = WebSocketTransport(connection)

        payload = await transport.recv_json()

        self.assertEqual(payload["type"], "session_start")
        self.assertFalse(connection.closed)

    async def test_recv_json_rejects_binary_frame(self) -> None:
        connection = FakeConnection([b"not-json"])
        transport = WebSocketTransport(connection)

        with self.assertRaises(ProtocolFrameError) as ctx:
            await transport.recv_json()

        self.assertEqual(ctx.exception.code, "invalid_frame_type")
        self.assertEqual(connection.sent, [])
        self.assertFalse(connection.closed)

    async def test_recv_json_rejects_invalid_json(self) -> None:
        connection = FakeConnection(["{bad"])
        transport = WebSocketTransport(connection)

        with self.assertRaises(ProtocolFrameError) as ctx:
            await transport.recv_json()

        self.assertEqual(ctx.exception.code, "invalid_json")
        self.assertEqual(connection.sent, [])
        self.assertFalse(connection.closed)

    async def test_recv_json_rejects_non_object_json(self) -> None:
        connection = FakeConnection([json.dumps(["not-object"])])
        transport = WebSocketTransport(connection)

        with self.assertRaises(ProtocolFrameError) as ctx:
            await transport.recv_json()

        self.assertEqual(ctx.exception.code, "invalid_json")
        self.assertEqual(connection.sent, [])
        self.assertFalse(connection.closed)

    async def test_recv_binary_accepts_bytes(self) -> None:
        connection = FakeConnection([b"\x01\x02"])
        transport = WebSocketTransport(connection)

        payload = await transport.recv_binary()

        self.assertEqual(payload, b"\x01\x02")
        self.assertFalse(connection.closed)

    async def test_recv_frame_accepts_mixed_text_json_and_binary(self) -> None:
        connection = FakeConnection([json.dumps({"type": "wake_start"}), b"\x01\x02"])
        transport = WebSocketTransport(connection)

        self.assertEqual(await transport.recv_frame(), {"type": "wake_start"})
        self.assertEqual(await transport.recv_frame(), b"\x01\x02")
        self.assertFalse(connection.closed)

    async def test_recv_binary_rejects_text_frame(self) -> None:
        connection = FakeConnection([json.dumps({"type": "audio"})])
        transport = WebSocketTransport(connection)

        with self.assertRaises(ProtocolFrameError) as ctx:
            await transport.recv_binary()

        self.assertEqual(ctx.exception.code, "invalid_frame_type")
        self.assertEqual(connection.sent, [])
        self.assertFalse(connection.closed)

    async def test_send_json_sends_text_frame(self) -> None:
        connection = FakeConnection([])
        transport = WebSocketTransport(connection)

        await transport.send_json({"type": "session_start_ack", "session_id": "s1"})

        self.assertEqual(json.loads(connection.sent[0]), {"type": "session_start_ack", "session_id": "s1"})
        self.assertIsInstance(connection.sent[0], str)

    async def test_send_binary_sends_bytes_frame(self) -> None:
        connection = FakeConnection([])
        transport = WebSocketTransport(connection)

        await transport.send_binary(b"\x00\x01")

        self.assertEqual(connection.sent, [b"\x00\x01"])

    async def test_recv_json_closed_websocket_raises_eof(self) -> None:
        class ClosedWebSocket(Exception):
            pass

        connection = ClosedRecvConnection(ClosedWebSocket("closed"))
        transport = WebSocketTransport(connection)

        with patch("cloud_new.app.server.WebSocketConnectionClosed", ClosedWebSocket):
            with self.assertRaises(EOFError):
                await transport.recv_json()

    async def test_send_json_closed_websocket_raises_connection_error(self) -> None:
        class ClosedWebSocket(Exception):
            pass

        connection = ClosedSendConnection(ClosedWebSocket("closed"))
        transport = WebSocketTransport(connection)

        with patch("cloud_new.app.server.WebSocketConnectionClosed", ClosedWebSocket):
            with self.assertRaises(ConnectionError):
                await transport.send_json({"type": "event"})


@unittest.skipUnless(websockets is not None, "websockets is required for server E2E tests")
class WebSocketServerE2ETests(unittest.IsolatedAsyncioTestCase):
    async def test_real_websocket_text_and_binary_frames_round_trip(self) -> None:
        from cloud_new.app.server import run_server

        port = _pick_free_port()
        gateway = FakeGateway()
        server_task = asyncio.create_task(run_server(gateway, host="127.0.0.1", port=port))
        await _wait_until_port_ready(port)

        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as client:
                await client.send(json.dumps({"type": "session_start", "client_id": "device_aabbccddeeff"}))
                self.assertEqual(json.loads(await client.recv())["type"], "session_start_ack")

                await client.send(json.dumps({"type": "wake_start", "session_id": "s1"}))
                await client.send(b"\x01\x02\x03")
                reply_text = json.loads(await client.recv())
                self.assertEqual(reply_text["type"], "output_text")
                self.assertEqual(await client.recv(), b"\x01\x02\x03")
                turn_done = json.loads(await client.recv())
                self.assertEqual(turn_done["type"], "turn_done")

                await client.send(json.dumps({"type": "session_close", "session_id": "s1", "reason": "client_request"}))
                self.assertEqual(json.loads(await client.recv())["type"], "session_close")
        finally:
            server_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await server_task

        self.assertEqual(gateway.events, ["session_start", "wake_start", "binary", "session_close"])

    async def test_real_websocket_e2e_writes_scenario_record(self) -> None:
        if os.environ.get(SCENARIO_RECORD_ENV) != "1":
            self.skipTest(f"set {SCENARIO_RECORD_ENV}=1 to write websocket server scenario record")

        recorder = ScenarioRecorder("app_websocket_server_e2e")
        started_at_ms = now_ms()
        error: BaseException | None = None
        frames: list[dict[str, object]] = []

        try:
            output = await _run_websocket_round_trip(frames)
            recorder.record_input({"scenario": "websocket_server_e2e", "provider": "fake_gateway"})
            recorder.record_output(output)
            recorder.record_timing({"case_id": "case", "scenario": "websocket_server_e2e", "latency_ms": now_ms() - started_at_ms})
            recorder.write_artifact_text("frames.jsonl", _jsonl(frames))
            recorder.write_case("case", {"case_id": "case", "scenario": "websocket_server_e2e", "result": "passed", "output": output})
        except BaseException as exc:
            error = exc
            recorder.event("case", "case_failed", error=type(exc).__name__, message=str(exc))
        finally:
            recorder.finalize(
                result="passed" if error is None else "failed",
                report_lines=[
                    "# app_websocket_server_e2e",
                    "",
                    "## 输入",
                    "- provider: fake_gateway",
                    "- transport: real websockets server/client",
                    "",
                    "## 经过",
                    "- session_start text JSON",
                    "- wake_start text JSON + binary audio frame",
                    "- output_text JSON + binary PCM + turn_done JSON",
                    "- session_close text JSON",
                    "",
                    "## 产物",
                    "- frames.jsonl",
                    "",
                    "## 结论",
                    f"- {'passed' if error is None else 'failed'}",
                ],
                summary_extra={"scenario": "websocket_server_e2e"},
            )
        if error is not None:
            raise error


class ServerMainTests(unittest.TestCase):
    def test_default_idle_timeout_is_45_seconds(self) -> None:
        from cloud_new.app.server import _idle_timeout_from_env

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_idle_timeout_from_env(), 45.0)

    def test_main_does_not_start_server_when_gateway_creation_fails(self) -> None:
        from cloud_new.app.server import main

        with (
            patch("cloud_new.app.server.create_gateway_from_config_files", side_effect=RuntimeError("gateway failed")),
            patch("cloud_new.app.server.run_server") as run_server,
        ):
            with self.assertRaises(RuntimeError):
                main()

        run_server.assert_not_called()

    def test_main_passes_idle_timeout_env_to_gateway_factory(self) -> None:
        from cloud_new.app.server import main

        gateway = object()
        with (
            patch.dict(os.environ, {"CLOUD_NEW_IDLE_TIMEOUT_S": "12.5"}, clear=False),
            patch("cloud_new.app.server.create_gateway_from_config_files", return_value=gateway) as create_gateway,
            patch("cloud_new.app.server.run_server", new_callable=AsyncMock, side_effect=RuntimeError("stop")),
        ):
            with self.assertRaises(RuntimeError):
                main()

        create_gateway.assert_called_once_with(idle_timeout_s=12.5)


class FakeConnection:
    def __init__(self, incoming: list[object]) -> None:
        self.incoming = incoming
        self.sent: list[object] = []
        self.closed = False

    async def recv(self) -> object:
        if not self.incoming:
            raise EOFError("connection closed")
        return self.incoming.pop(0)

    async def send(self, payload: object) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True


class ClosedRecvConnection(FakeConnection):
    def __init__(self, exc: Exception) -> None:
        super().__init__([])
        self.exc = exc

    async def recv(self) -> object:
        raise self.exc


class ClosedSendConnection(FakeConnection):
    def __init__(self, exc: Exception) -> None:
        super().__init__([])
        self.exc = exc

    async def send(self, payload: object) -> None:
        raise self.exc


def error_codes(connection: FakeConnection) -> list[object]:
    return [payload["code"] for payload in json_messages(connection) if payload.get("type") == "error"]


def close_reasons(connection: FakeConnection) -> list[object]:
    return [payload["reason"] for payload in json_messages(connection) if payload.get("type") == "session_close"]


def json_messages(connection: FakeConnection) -> list[dict[str, object]]:
    return [json.loads(payload) for payload in connection.sent if isinstance(payload, str)]


class FakeGateway:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def handle_device_ws(self, ws: WebSocketTransport) -> None:
        session_start = await ws.recv_json()
        self.events.append("session_start")
        await ws.send_json({"type": "session_start_ack", "session_id": "s1", "client_id": session_start["client_id"]})

        await ws.recv_json()
        self.events.append("wake_start")
        payload = await ws.recv_binary()
        self.events.append("binary")
        await ws.send_json({"type": "output_text", "text": "ok", "chunk_index": 1})
        await ws.send_binary(payload)
        await ws.send_json({"type": "turn_done"})

        await ws.recv_json()
        self.events.append("session_close")
        await ws.send_json({"type": "session_close", "reason": "client_request"})


def _pick_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_until_port_ready(port: int, *, timeout_s: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            await asyncio.sleep(0.05)
    raise AssertionError(f"server port {port} not ready")


async def _run_websocket_round_trip(frames: list[dict[str, object]]) -> dict[str, object]:
    from cloud_new.app.server import run_server

    port = _pick_free_port()
    gateway = FakeGateway()
    server_task = asyncio.create_task(run_server(gateway, host="127.0.0.1", port=port))
    await _wait_until_port_ready(port)

    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as client:
            await client.send(json.dumps({"type": "session_start", "client_id": "device_aabbccddeeff"}))
            frames.append({"direction": "uplink", "frame": "session_start_json"})
            frames.append({"direction": "downlink", "payload": json.loads(await client.recv())})

            await client.send(json.dumps({"type": "wake_start", "session_id": "s1"}))
            await client.send(b"\x01\x02\x03")
            frames.append({"direction": "uplink", "frame": "wake_start_json"})
            frames.append({"direction": "uplink", "frame": "audio_binary", "bytes_len": 3})
            frames.append({"direction": "downlink", "payload": json.loads(await client.recv())})
            audio = await client.recv()
            frames.append({"direction": "downlink", "frame": "audio_binary", "bytes_len": len(audio)})
            frames.append({"direction": "downlink", "payload": json.loads(await client.recv())})

            await client.send(json.dumps({"type": "session_close", "session_id": "s1", "reason": "client_request"}))
            frames.append({"direction": "uplink", "frame": "session_close_json"})
            frames.append({"direction": "downlink", "payload": json.loads(await client.recv())})
    finally:
        server_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await server_task

    return {"gateway_events": gateway.events, "frame_count": len(frames), "port": port}


def _jsonl(payloads: list[dict[str, object]]) -> str:
    return "\n".join(json.dumps(payload, ensure_ascii=False) for payload in payloads) + "\n"


if __name__ == "__main__":
    unittest.main()
