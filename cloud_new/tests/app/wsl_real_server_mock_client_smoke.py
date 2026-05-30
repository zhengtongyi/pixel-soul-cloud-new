from __future__ import annotations

import argparse
import asyncio
import json
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

try:
    import websockets
    from websockets.exceptions import ConnectionClosed
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("websockets is required for the Windows mock client smoke") from exc


CLIENT_ID = "client_wsl_smoke"
OLD_MESSAGE_TYPES = [
    "hello",
    "audio",
    "audio_stream_start",
    "audio_stream_end",
    "cancel",
    "end",
    "connect",
    "connect_ack",
    "hello_ack",
    "session_ended",
    "disconnect",
    "asr_partial",
    "asr_final",
    "turn_cancelled",
    "reply_text",
    "ping",
    "pong",
]


async def run_smoke(uri: str) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    results.append(await case_invalid_first_frame(uri))
    results.append(await case_binary_first_frame(uri))
    results.append(await case_missing_client_id(uri))
    results.append(await case_invalid_media_config(uri))
    results.append(await case_normal_turn(uri))
    results.append(await case_session_close_mismatch(uri))
    results.append(await case_llm_stop_control(uri))
    results.append(await case_end_session_control(uri))
    results.append(await case_server_busy(uri))
    results.append(await case_input_idle_timeout(uri))
    results.append(await case_no_final_idle_timeout(uri))
    results.append(await case_post_session_invalid_json(uri))
    results.extend(await case_old_messages(uri))
    return results


async def case_invalid_first_frame(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        await send_json(ws, {"type": "connect", "client_id": CLIENT_ID})
        error = await recv_json(ws)
        close = await recv_json(ws)
        assert error["code"] == "expected_session_start", error
        assert close == {"type": "session_close", "reason": "protocol_error"}, close
        await wait_closed(ws)
    return passed("invalid_first_frame")


async def case_binary_first_frame(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        await ws.send(b"not-json")
        error = await recv_json(ws)
        close = await recv_json(ws)
        assert error["code"] == "invalid_frame_type", error
        assert close == {"type": "session_close", "reason": "protocol_error"}, close
        await wait_closed(ws)
    return passed("binary_first_frame")


async def case_missing_client_id(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        payload = session_start_payload()
        payload.pop("client_id")
        await send_json(ws, payload)
        error = await recv_json(ws)
        close = await recv_json(ws)
        assert error["code"] == "invalid_session_start", error
        assert error["scope"] == "connection", error
        assert close == {"type": "session_close", "reason": "protocol_error"}, close
        await wait_closed(ws)
    return passed("missing_client_id")


async def case_invalid_media_config(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        payload = session_start_payload()
        payload["input_media_config"] = {**media_config(), "sample_rate": 44100}
        await send_json(ws, payload)
        error = await recv_json(ws)
        close = await recv_json(ws)
        assert error["code"] == "invalid_media_config", error
        assert error["scope"] == "connection", error
        assert close == {"type": "session_close", "reason": "protocol_error"}, close
        await wait_closed(ws)
    return passed("invalid_media_config")


async def case_normal_turn(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        session_id = await start_session(ws)
        await send_json(ws, {"type": "wake_start", "session_id": session_id, "cold_start_warmup": True})
        await assert_no_frame(ws, timeout_s=0.12)
        await ws.send(b"NORMAL")
        turn_new = await recv_json(ws)
        output_text = await recv_json(ws)
        audio = await recv_binary(ws)
        turn_done = await recv_json(ws)
        assert turn_new["type"] == "turn_new", turn_new
        assert output_text["type"] == "output_text", output_text
        assert output_text["turn_id"] == turn_new["turn_id"], output_text
        assert len(audio) > 0
        assert turn_done["type"] == "turn_done", turn_done
        assert turn_done["turn_id"] == turn_new["turn_id"], turn_done
        await close_client_session(ws, session_id)
    return passed("normal_turn")


async def case_session_close_mismatch(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        session_id = await start_session(ws)
        await send_json(ws, {"type": "session_close", "reason": "client_request"})
        error = await recv_json(ws)
        assert error["code"] == "session_id_mismatch", error
        assert error["scope"] == "session", error
        assert error["session_id"] == session_id, error
        await assert_no_frame(ws, timeout_s=0.12)
        await close_client_session(ws, session_id)
    return passed("session_close_mismatch")


async def case_llm_stop_control(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        session_id = await start_session(ws)
        await ws.send(b"LLM_STOP")
        turn_new = await recv_json(ws)
        turn_done = await recv_json(ws)
        assert turn_new["type"] == "turn_new", turn_new
        assert turn_done["type"] == "turn_done", turn_done
        assert turn_done["turn_id"] == turn_new["turn_id"], turn_done
        await assert_no_frame(ws, timeout_s=0.12)
        await close_client_session(ws, session_id)
    return passed("llm_stop_control")


async def case_end_session_control(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        await start_session(ws)
        await ws.send(b"END")
        turn_new = await recv_json(ws)
        close = await recv_json(ws)
        assert turn_new["type"] == "turn_new", turn_new
        assert close["type"] == "session_close", close
        assert close["reason"] == "client_request", close
        assert "session_id" in close, close
        await wait_closed(ws)
    return passed("end_session_control")


async def case_server_busy(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        session_id = await start_session(ws)
        await ws.send(b"BUSY")
        turn_new = await recv_json(ws)
        assert turn_new["type"] == "turn_new", turn_new
        output_text = await recv_json(ws)
        assert output_text["type"] == "output_text", output_text
        assert output_text["turn_id"] == turn_new["turn_id"], output_text
        await send_json(ws, {"type": "wake_start", "session_id": session_id, "cold_start_warmup": True})
        error = await recv_json(ws)
        assert error["code"] == "server_busy", error
        assert error["retryable"] is True, error
        assert error["scope"] == "session", error
        await assert_no_frame(ws, timeout_s=0.12)
        await close_client_session(ws, session_id)
    return passed("server_busy")


async def case_input_idle_timeout(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        session_id = await start_session(ws)
        close = await recv_json(ws, timeout_s=2.0)
        assert close["type"] == "session_close", close
        assert close["reason"] == "input_audio_idle_timeout", close
        assert close["session_id"] == session_id, close
        await wait_closed(ws)
    return passed("input_idle_timeout")


async def case_no_final_idle_timeout(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        session_id = await start_session(ws)
        await ws.send(b"NOFINAL")
        close = await recv_json(ws, timeout_s=2.0)
        assert close["type"] == "session_close", close
        assert close["reason"] == "input_audio_idle_timeout", close
        assert close["session_id"] == session_id, close
        await wait_closed(ws)
    return passed("no_final_idle_timeout")


async def case_post_session_invalid_json(uri: str) -> dict[str, object]:
    async with websockets.connect(uri, ping_interval=None) as ws:
        session_id = await start_session(ws)
        await ws.send("{bad")
        error = await recv_json(ws)
        close = await recv_json(ws)
        assert error["code"] == "invalid_json", error
        assert error["session_id"] == session_id, error
        assert close["reason"] == "protocol_error", close
        assert close["session_id"] == session_id, close
        await wait_closed(ws)
    return passed("post_session_invalid_json")


async def case_old_messages(uri: str) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    for message_type in OLD_MESSAGE_TYPES:
        async with websockets.connect(uri, ping_interval=None) as ws:
            session_id = await start_session(ws)
            await send_json(ws, {"type": message_type, "session_id": session_id})
            error = await recv_json(ws)
            close = await recv_json(ws)
            assert error["code"] == "unsupported_message_type", (message_type, error)
            assert error["scope"] == "connection", (message_type, error)
            assert error["session_id"] == session_id, (message_type, error)
            assert close["reason"] == "protocol_error", (message_type, close)
            assert close["session_id"] == session_id, (message_type, close)
            await wait_closed(ws)
        results.append(passed(f"old_message_{message_type}"))
    return results


async def start_session(ws: Any) -> str:
    await send_json(ws, session_start_payload())
    ack = await recv_json(ws)
    assert ack["type"] == "session_start_ack", ack
    assert ack["accepted"] is True, ack
    assert ack["client_id"] == CLIENT_ID, ack
    assert isinstance(ack["session_id"], str) and ack["session_id"], ack
    return str(ack["session_id"])


async def close_client_session(ws: Any, session_id: str) -> None:
    await send_json(ws, {"type": "session_close", "session_id": session_id, "reason": "client_request"})
    await wait_closed(ws)


def session_start_payload() -> dict[str, object]:
    return {
        "type": "session_start",
        "protocol_version": "ai-session-ws/1",
        "client_id": CLIENT_ID,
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


async def send_json(ws: Any, payload: dict[str, object]) -> None:
    await ws.send(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


async def recv_json(ws: Any, *, timeout_s: float = 1.5) -> dict[str, object]:
    frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    assert isinstance(frame, str), frame
    payload = json.loads(frame)
    assert isinstance(payload, dict), payload
    return payload


async def recv_binary(ws: Any, *, timeout_s: float = 1.5) -> bytes:
    frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    assert isinstance(frame, bytes), frame
    return frame


async def assert_no_frame(ws: Any, *, timeout_s: float) -> None:
    try:
        frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    except asyncio.TimeoutError:
        return
    raise AssertionError(f"unexpected frame: {frame!r}")


async def wait_closed(ws: Any, *, timeout_s: float = 1.5) -> None:
    try:
        await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    except ConnectionClosed:
        return
    except asyncio.TimeoutError as exc:
        raise AssertionError("websocket did not close") from exc
    raise AssertionError("websocket returned an extra frame instead of closing")


def passed(name: str) -> dict[str, object]:
    return {"case": name, "status": "PASS"}


def pick_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def start_wsl_server(*, distro: str, port: int, idle_timeout_s: float, gap_final_timeout_s: float) -> subprocess.Popen[str]:
    repo = windows_path_to_wsl(Path.cwd())
    command = (
        f"cd '{repo}' && "
        "python3 -m cloud_new.tests.app.wsl_real_server_fixture "
        f"--host 0.0.0.0 --port {port} "
        f"--idle-timeout-s {idle_timeout_s} --gap-final-timeout-s {gap_final_timeout_s}"
    )
    return subprocess.Popen(
        ["wsl", "-d", distro, "--", "bash", "-lc", command],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def windows_path_to_wsl(path: Path) -> str:
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    rest = resolved.as_posix().split(":/", 1)[1]
    return f"/mnt/{drive}/{rest}"


def wait_server_ready(proc: subprocess.Popen[str], *, timeout_s: float = 20.0) -> tuple[threading.Thread, "queue.Queue[str]"]:
    lines: queue.Queue[str] = queue.Queue()

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout_s
    collected: list[str] = []
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"WSL server exited early: {''.join(collected)}")
        try:
            line = lines.get(timeout=0.1)
        except queue.Empty:
            continue
        collected.append(line)
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get("event") == "ready":
            return thread, lines
    raise RuntimeError(f"WSL server did not become ready: {''.join(collected)}")


def stop_server(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)


def write_record(path: Path | None, report: dict[str, object]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


async def main_async() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--distro", default="Ubuntu-24.04-PIXEL")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--idle-timeout-s", type=float, default=0.35)
    parser.add_argument("--gap-final-timeout-s", type=float, default=0.05)
    parser.add_argument("--record-path", type=Path, default=None)
    args = parser.parse_args()

    port = args.port or pick_free_port()
    proc = start_wsl_server(
        distro=args.distro,
        port=port,
        idle_timeout_s=args.idle_timeout_s,
        gap_final_timeout_s=args.gap_final_timeout_s,
    )
    try:
        _, line_queue = wait_server_ready(proc)
        results = await run_smoke(f"ws://127.0.0.1:{port}")
        report: dict[str, object] = {
            "status": "PASS",
            "server_environment": args.distro,
            "mock_client_environment": "Windows",
            "server_components": [
                "run_server",
                "WebSocketTransport",
                "Gateway",
                "DeviceSession",
                "VoicePipeline",
            ],
            "provider_mode": "scripted ASR/Agent/TTS/LLM",
            "port": port,
            "case_count": len(results),
            "results": results,
        }
        write_record(args.record_path, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        while not line_queue.empty():
            line_queue.get_nowait()
    finally:
        stop_server(proc)


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"status": "FAIL", "error_type": type(exc).__name__, "message": str(exc)}, ensure_ascii=False, indent=2))
        raise
