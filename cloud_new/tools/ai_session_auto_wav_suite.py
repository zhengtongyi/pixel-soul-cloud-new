from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import socket
import sys
import time
from contextlib import suppress
from argparse import Namespace
from pathlib import Path
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import ConnectionClosed

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cloud_new.tools.gateway_mock_client import (
    DEFAULT_TAIL_NOISE_WAV,
    DEFAULT_URI,
    _read_pcm_wav,
    _send_json,
    _send_pcm_frames,
    _session_start_payload,
    _tail_noise_pcm,
    _write_pcm_wav,
    run_once,
)


AUDIO_DIR = Path(r"D:\Tools\ESP-IDF\projects\pixel-soul-manga-esp32\cloud_new\tests\wav\audio_test2")
DEFAULT_CASES = [
    "s0_env",
    "s1_handshake",
    "s2_wake_start",
    "s4_p0_single_turn",
    "s5_p1_single_turn",
    "s6_multi_turn",
    "s8_noise_no_turn",
    "s9_input_idle_timeout",
    "s10_no_final_idle_timeout",
    "s14_old_protocol_reject",
    "s15_invalid_session_start",
    "s16_binary_before_wake_observation",
]


def main() -> None:
    args = _parse_args()
    report = asyncio.run(run_suite(args))
    print(json.dumps(report, ensure_ascii=False, indent=2))


async def run_suite(args: argparse.Namespace) -> dict[str, Any]:
    run_dir = Path(args.out_dir) if args.out_dir else _default_run_dir()
    run_dir.mkdir(parents=True, exist_ok=True)
    cases = DEFAULT_CASES if args.cases == "all" else [case.strip() for case in args.cases.split(",") if case.strip()]
    _write_json(
        run_dir / "run_config.json",
        {
            "uri": args.uri,
            "cases": cases,
            "audio_dir": str(AUDIO_DIR),
            "tail_noise_wav": str(Path(args.tail_noise_wav)),
            "tail_noise_ms": args.tail_noise_ms,
            "tail_noise_rms_dbfs": args.tail_noise_rms_dbfs,
            "frame_ms": args.frame_ms,
            "realtime": args.realtime,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )

    handlers: dict[str, Callable[[argparse.Namespace, Path], Awaitable[dict[str, Any]]]] = {
        "s0_env": case_s0_env,
        "s1_handshake": case_s1_handshake,
        "s2_wake_start": case_s2_wake_start,
        "s4_p0_single_turn": lambda a, d: case_single_turn(a, d, "s4_p0_single_turn", AUDIO_DIR / "audio_t3.wav"),
        "s5_p1_single_turn": lambda a, d: case_single_turn(a, d, "s5_p1_single_turn", AUDIO_DIR / "audio_t2.wav"),
        "s6_multi_turn": case_s6_multi_turn,
        "s8_noise_no_turn": case_s8_noise_no_turn,
        "s9_input_idle_timeout": case_s9_input_idle_timeout,
        "s10_no_final_idle_timeout": case_s10_no_final_idle_timeout,
        "s14_old_protocol_reject": case_s14_old_protocol_reject,
        "s15_invalid_session_start": case_s15_invalid_session_start,
        "s16_binary_before_wake_observation": case_s16_binary_before_wake_observation,
    }

    results: list[dict[str, Any]] = []
    for case_name in cases:
        case_dir = run_dir / case_name
        case_dir.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        try:
            result = await handlers[case_name](args, case_dir)
        except Exception as exc:
            result = {
                "case": case_name,
                "status": "FAIL",
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
        result.setdefault("case", case_name)
        result.setdefault("elapsed_ms", int((time.monotonic() - started) * 1000))
        _write_json(case_dir / "result.json", result)
        results.append(result)

    _copy_if_exists(Path("deploy/local/logs/gateway.log"), run_dir / "gateway.log")
    _copy_if_exists(Path("deploy/local/logs/asr.log"), run_dir / "asr.log")
    _copy_if_exists(Path(r"\\wsl.localhost\Ubuntu-24.04-PIXEL\tmp\pixel_soul_hermes\gateway_8645.log"), run_dir / "hermes_gateway_8645.log")
    _copy_if_exists(Path(r"\\wsl.localhost\Ubuntu-24.04-PIXEL\tmp\pixel_soul_gpt_sovits\api_9880.log"), run_dir / "gpt_sovits_api_9880.log")

    pass_count = sum(1 for item in results if item.get("status") == "PASS")
    warn_count = sum(1 for item in results if item.get("status") == "WARN")
    fail_count = sum(1 for item in results if item.get("status") == "FAIL")
    report = {
        "status": "PASS" if fail_count == 0 else "FAIL",
        "run_dir": str(run_dir.resolve()),
        "case_count": len(results),
        "pass_count": pass_count,
        "warn_count": warn_count,
        "fail_count": fail_count,
        "results": results,
    }
    _write_json(run_dir / "verdict.json", report)
    _write_summary(run_dir / "summary.md", report)
    return report


async def case_s0_env(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    checks.append({"name": "gateway_uri", "ok": await _can_connect_uri(args.uri), "uri": args.uri})
    checks.append({"name": "audio_t3", "ok": (AUDIO_DIR / "audio_t3.wav").exists(), "path": str(AUDIO_DIR / "audio_t3.wav")})
    checks.append({"name": "audio_t2", "ok": (AUDIO_DIR / "audio_t2.wav").exists(), "path": str(AUDIO_DIR / "audio_t2.wav")})
    checks.append({"name": "audio_brownian_noise", "ok": Path(args.tail_noise_wav).exists(), "path": str(Path(args.tail_noise_wav))})
    for host, port, name in [
        ("127.0.0.1", 8001, "asr_8001"),
        ("127.0.0.1", 8645, "hermes_8645"),
        ("127.0.0.1", 9880, "tts_9880"),
    ]:
        checks.append({"name": name, "ok": _can_open_tcp(host, port), "host": host, "port": port})
    status = "PASS" if all(item["ok"] for item in checks) else "FAIL"
    return {"case": "s0_env", "status": status, "checks": checks}


async def case_s1_handshake(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
        payload = _base_session_start("mock_s1_handshake", args.frame_ms)
        await _send_json(ws, payload)
        events.append(_event("send_json", started, payload=payload))
        ack = await _recv_json_event(ws, events, started, args.recv_timeout_s)
        session_id = str(ack["session_id"])
        await _send_json(ws, {"type": "session_close", "session_id": session_id, "reason": "client_request"})
        events.append(_event("send_json", started, payload={"type": "session_close", "session_id": session_id, "reason": "client_request"}))
        await _wait_closed_or_timeout(ws, 2.0)
    _write_jsonl(case_dir / "websocket_events.jsonl", events)
    return {"case": "s1_handshake", "status": "PASS", "session_id": session_id, "events": str(case_dir / "websocket_events.jsonl")}


async def case_s2_wake_start(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
        session_id = await _start_session(ws, events, started, "mock_s2_wake_start", args.frame_ms, args.recv_timeout_s)
        wake = {"type": "wake_start", "session_id": session_id, "cold_start_warmup": False}
        await _send_json(ws, wake)
        events.append(_event("send_json", started, payload=wake))
        await _expect_no_frame(ws, events, started, timeout_s=0.5)
        await _send_json(ws, {"type": "session_close", "session_id": session_id, "reason": "client_request"})
        await _wait_closed_or_timeout(ws, 2.0)
    _write_jsonl(case_dir / "websocket_events.jsonl", events)
    return {"case": "s2_wake_start", "status": "PASS", "session_id": session_id, "events": str(case_dir / "websocket_events.jsonl")}


async def case_single_turn(args: argparse.Namespace, case_dir: Path, case_name: str, wav_path: Path) -> dict[str, Any]:
    result = await run_once(
        Namespace(
            uri=args.uri,
            wav=str(wav_path),
            out=str(case_dir / f"{case_name}.wav"),
            record=str(case_dir / f"{case_name}.json"),
            client_id=f"mock_{case_name}",
            frame_ms=args.frame_ms,
            tail_noise_ms=args.tail_noise_ms,
            tail_noise_wav=args.tail_noise_wav,
            tail_noise_rms_dbfs=args.tail_noise_rms_dbfs,
            tail_silence_ms=None,
            recv_timeout_s=args.recv_timeout_s,
            output_sample_rate=args.output_sample_rate,
            wake_start=True,
            cold_start_warmup=False,
            realtime=args.realtime,
        )
    )
    ok = result["receive_result"].get("turn_done") is True and result["output"]["bytes"] > 0
    return {
        "case": case_name,
        "status": "PASS" if ok else "FAIL",
        "input_wav": str(wav_path),
        "output_wav": result.get("output_wav"),
        "record": result.get("record"),
        "output_text_count": len(result.get("output_texts", [])),
        "output_bytes": result["output"]["bytes"],
        "receive_result": result["receive_result"],
    }


async def case_s6_multi_turn(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    output_texts: list[dict[str, Any]] = []
    output_pcm = bytearray()
    output_info = {"sample_rate": int(args.output_sample_rate), "channels": 1, "bits_per_sample": 16}
    started = time.monotonic()
    turns: list[dict[str, Any]] = []
    async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
        session_id = await _start_session(ws, events, started, "mock_s6_multi_turn", args.frame_ms, args.recv_timeout_s)
        for index, wav_path in enumerate([AUDIO_DIR / "audio_t3.wav", AUDIO_DIR / "audio_t2.wav"], start=1):
            pcm, input_info = _read_pcm_wav(wav_path)
            await _send_json(ws, {"type": "wake_start", "session_id": session_id, "cold_start_warmup": False})
            events.append(_event("send_json", started, payload={"type": "wake_start", "session_id": session_id, "cold_start_warmup": False}))
            await _send_pcm_frames(ws, pcm, input_info, args.frame_ms, realtime=args.realtime)
            noise = _tail_noise_pcm(
                Path(args.tail_noise_wav),
                input_info,
                args.tail_noise_ms,
                target_rms_dbfs=args.tail_noise_rms_dbfs,
            )
            await _send_pcm_frames(ws, noise, input_info, args.frame_ms, realtime=args.realtime)
            turn = await _receive_until_turn_done(ws, events, output_texts, output_pcm, started, args.recv_timeout_s)
            turn["input_wav"] = str(wav_path)
            turn["index"] = index
            turns.append(turn)
        await _send_json(ws, {"type": "session_close", "session_id": session_id, "reason": "client_request"})
        await _wait_closed_or_timeout(ws, 2.0)
    if output_pcm:
        _write_pcm_wav(case_dir / "s6_multi_turn.wav", bytes(output_pcm), output_info)
    _write_jsonl(case_dir / "websocket_events.jsonl", events)
    _write_json(case_dir / "output_texts.json", output_texts)
    unique_turns = {turn.get("turn_id") for turn in turns if turn.get("turn_id")}
    ok = len(turns) == 2 and len(unique_turns) == 2 and len(output_pcm) > 0
    return {
        "case": "s6_multi_turn",
        "status": "PASS" if ok else "FAIL",
        "session_id": session_id,
        "turns": turns,
        "output_wav": str(case_dir / "s6_multi_turn.wav") if output_pcm else None,
        "output_bytes": len(output_pcm),
        "events": str(case_dir / "websocket_events.jsonl"),
    }


async def case_s8_noise_no_turn(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    return await _noise_case(args, case_dir, "s8_noise_no_turn", duration_ms=6000, expect_close=False)


async def case_s9_input_idle_timeout(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
        session_id = await _start_session(ws, events, started, "mock_s9_input_idle_timeout", args.frame_ms, args.recv_timeout_s)
        payload = await _recv_json_event(ws, events, started, args.long_timeout_s)
        await _wait_closed_or_timeout(ws, 2.0)
    _write_jsonl(case_dir / "websocket_events.jsonl", events)
    ok = payload.get("type") == "session_close" and payload.get("reason") == "input_audio_idle_timeout"
    return {"case": "s9_input_idle_timeout", "status": "PASS" if ok else "FAIL", "session_id": session_id, "close": payload}


async def case_s10_no_final_idle_timeout(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    return await _noise_case(args, case_dir, "s10_no_final_idle_timeout", duration_ms=int(args.long_timeout_s * 1000), expect_close=True)


async def _noise_case(
    args: argparse.Namespace,
    case_dir: Path,
    case_name: str,
    *,
    duration_ms: int,
    expect_close: bool,
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    input_info = _input_info(args.frame_ms)
    async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
        session_id = await _start_session(ws, events, started, f"mock_{case_name}", args.frame_ms, args.recv_timeout_s)
        await _send_json(ws, {"type": "wake_start", "session_id": session_id, "cold_start_warmup": False})
        events.append(_event("send_json", started, payload={"type": "wake_start", "session_id": session_id, "cold_start_warmup": False}))
        noise = _tail_noise_pcm(
            Path(args.tail_noise_wav),
            input_info,
            duration_ms,
            target_rms_dbfs=args.tail_noise_rms_dbfs,
        )
        if expect_close:
            sender = asyncio.create_task(_send_pcm_frames(ws, noise, input_info, args.frame_ms, realtime=args.realtime))
            payload = await _recv_json_event(ws, events, started, args.long_timeout_s)
            sender.cancel()
            with suppress(asyncio.CancelledError, ConnectionClosed):
                await sender
            await _wait_closed_or_timeout(ws, 2.0)
        else:
            await _send_pcm_frames(ws, noise, input_info, args.frame_ms, realtime=args.realtime)
            payload = await _expect_no_turn_frame(ws, events, started, timeout_s=3.0)
            await _send_json(ws, {"type": "session_close", "session_id": session_id, "reason": "client_request"})
            await _wait_closed_or_timeout(ws, 2.0)
    _write_jsonl(case_dir / "websocket_events.jsonl", events)
    if expect_close:
        ok = payload.get("type") == "session_close" and payload.get("reason") == "input_audio_idle_timeout"
    else:
        ok = payload.get("no_turn") is True
    return {
        "case": case_name,
        "status": "PASS" if ok else "FAIL",
        "session_id": session_id,
        "noise_wav": str(Path(args.tail_noise_wav)),
        "noise_duration_ms": duration_ms,
        "observed": payload,
        "events": str(case_dir / "websocket_events.jsonl"),
    }


async def case_s14_old_protocol_reject(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    old_types = ["connect", "hello", "audio_stream_start", "ping"]
    results: list[dict[str, Any]] = []
    for message_type in old_types:
        events: list[dict[str, Any]] = []
        started = time.monotonic()
        async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
            payload = {"type": message_type, "client_id": f"mock_s14_{message_type}"}
            await _send_json(ws, payload)
            events.append(_event("send_json", started, payload=payload))
            error = await _recv_json_event(ws, events, started, args.recv_timeout_s)
            close = await _recv_json_event(ws, events, started, args.recv_timeout_s)
            await _wait_closed_or_timeout(ws, 2.0)
        _write_jsonl(case_dir / f"{message_type}.jsonl", events)
        ok = error.get("type") == "error" and close.get("type") == "session_close"
        results.append({"message_type": message_type, "status": "PASS" if ok else "FAIL", "error": error, "close": close})
    return {"case": "s14_old_protocol_reject", "status": "PASS" if all(r["status"] == "PASS" for r in results) else "FAIL", "results": results}


async def case_s15_invalid_session_start(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    invalid_payloads = [
        ("missing_client_id", lambda p: p.pop("client_id")),
        ("invalid_media_config", lambda p: p["input_media_config"].update({"sample_rate": 44100})),
    ]
    results: list[dict[str, Any]] = []
    for name, mutate in invalid_payloads:
        events: list[dict[str, Any]] = []
        started = time.monotonic()
        async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
            payload = _base_session_start(f"mock_s15_{name}", args.frame_ms)
            mutate(payload)
            await _send_json(ws, payload)
            events.append(_event("send_json", started, payload=payload))
            error = await _recv_json_event(ws, events, started, args.recv_timeout_s)
            close = await _recv_json_event(ws, events, started, args.recv_timeout_s)
            await _wait_closed_or_timeout(ws, 2.0)
        _write_jsonl(case_dir / f"{name}.jsonl", events)
        expected = "invalid_session_start" if name == "missing_client_id" else "invalid_media_config"
        ok = error.get("code") == expected and close == {"type": "session_close", "reason": "protocol_error"}
        results.append({"name": name, "status": "PASS" if ok else "FAIL", "expected": expected, "error": error, "close": close})
    return {"case": "s15_invalid_session_start", "status": "PASS" if all(r["status"] == "PASS" for r in results) else "FAIL", "results": results}


async def case_s16_binary_before_wake_observation(args: argparse.Namespace, case_dir: Path) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    output_pcm = bytearray()
    output_texts: list[dict[str, Any]] = []
    started = time.monotonic()
    async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
        session_id = await _start_session(ws, events, started, "mock_s16_binary_before_wake", args.frame_ms, args.recv_timeout_s)
        pcm, input_info = _read_pcm_wav(AUDIO_DIR / "audio_t3.wav")
        await _send_pcm_frames(ws, pcm, input_info, args.frame_ms, realtime=args.realtime)
        noise = _tail_noise_pcm(
            Path(args.tail_noise_wav),
            input_info,
            args.tail_noise_ms,
            target_rms_dbfs=args.tail_noise_rms_dbfs,
        )
        await _send_pcm_frames(ws, noise, input_info, args.frame_ms, realtime=args.realtime)
        observed = await _receive_until_terminal_or_timeout(ws, events, output_texts, output_pcm, started, timeout_s=20.0)
        if not observed.get("closed"):
            await _send_json(ws, {"type": "session_close", "session_id": session_id, "reason": "client_request"})
            await _wait_closed_or_timeout(ws, 2.0)
    _write_jsonl(case_dir / "websocket_events.jsonl", events)
    if output_pcm:
        _write_pcm_wav(case_dir / "s16_binary_before_wake.wav", bytes(output_pcm), {"sample_rate": args.output_sample_rate, "channels": 1, "bits_per_sample": 16})
    expected_error = observed.get("error", {}).get("code") == "binary_before_wake"
    return {
        "case": "s16_binary_before_wake_observation",
        "status": "PASS" if expected_error else "WARN",
        "note": "权威实现若允许 wake_start optional，本场景会记录为 WARN；若返回 binary_before_wake 则 PASS。",
        "session_id": session_id,
        "observed": observed,
        "output_wav": str(case_dir / "s16_binary_before_wake.wav") if output_pcm else None,
        "events": str(case_dir / "websocket_events.jsonl"),
    }


async def _start_session(
    ws: Any,
    events: list[dict[str, Any]],
    started: float,
    client_id: str,
    frame_ms: int,
    recv_timeout_s: float,
) -> str:
    payload = _base_session_start(client_id, frame_ms)
    await _send_json(ws, payload)
    events.append(_event("send_json", started, payload=payload))
    ack = await _recv_json_event(ws, events, started, recv_timeout_s)
    if ack.get("type") != "session_start_ack":
        raise RuntimeError(f"expected session_start_ack, got {ack}")
    return str(ack["session_id"])


async def _receive_until_turn_done(
    ws: Any,
    events: list[dict[str, Any]],
    output_texts: list[dict[str, Any]],
    output_pcm: bytearray,
    started: float,
    timeout_s: float,
) -> dict[str, Any]:
    turn_id: str | None = None
    binary_frames = 0
    while True:
        frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
        if isinstance(frame, bytes):
            output_pcm.extend(frame)
            binary_frames += 1
            events.append(_event("binary_pcm", started, bytes=len(frame)))
            continue
        payload = json.loads(frame)
        events.append(_event("recv_json", started, payload=payload))
        if payload.get("type") == "turn_new":
            turn_id = str(payload.get("turn_id"))
        elif payload.get("type") == "output_text":
            output_texts.append(payload)
        elif payload.get("type") == "turn_done":
            return {"turn_id": turn_id or payload.get("turn_id"), "binary_frames": binary_frames}
        elif payload.get("type") in {"error", "session_close"}:
            raise RuntimeError(f"turn failed: {payload}")


async def _receive_until_terminal_or_timeout(
    ws: Any,
    events: list[dict[str, Any]],
    output_texts: list[dict[str, Any]],
    output_pcm: bytearray,
    started: float,
    *,
    timeout_s: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] | None = None
    binary_frames = 0
    while time.monotonic() < deadline:
        try:
            frame = await asyncio.wait_for(ws.recv(), timeout=min(1.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            continue
        except ConnectionClosed:
            return {"closed": True, "last": last, "binary_frames": binary_frames}
        if isinstance(frame, bytes):
            output_pcm.extend(frame)
            binary_frames += 1
            events.append(_event("binary_pcm", started, bytes=len(frame)))
            continue
        payload = json.loads(frame)
        last = payload
        events.append(_event("recv_json", started, payload=payload))
        if payload.get("type") == "output_text":
            output_texts.append(payload)
        if payload.get("type") == "error":
            return {"error": payload, "last": payload, "binary_frames": binary_frames}
        if payload.get("type") in {"turn_done", "session_close"}:
            return {"last": payload, "binary_frames": binary_frames}
    return {"timeout": True, "last": last, "binary_frames": binary_frames}


async def _recv_json_event(ws: Any, events: list[dict[str, Any]], started: float, timeout_s: float) -> dict[str, Any]:
    frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    if not isinstance(frame, str):
        raise RuntimeError(f"expected JSON text frame, got {type(frame).__name__}")
    payload = json.loads(frame)
    events.append(_event("recv_json", started, payload=payload))
    return payload


async def _expect_no_frame(ws: Any, events: list[dict[str, Any]], started: float, *, timeout_s: float) -> None:
    try:
        frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    except asyncio.TimeoutError:
        events.append(_event("no_frame", started, timeout_ms=int(timeout_s * 1000)))
        return
    events.append(_event("unexpected_frame", started, frame=frame if isinstance(frame, str) else f"bytes:{len(frame)}"))
    raise RuntimeError(f"unexpected frame: {frame!r}")


async def _expect_no_turn_frame(ws: Any, events: list[dict[str, Any]], started: float, *, timeout_s: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            frame = await asyncio.wait_for(ws.recv(), timeout=min(0.5, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            continue
        if isinstance(frame, bytes):
            events.append(_event("unexpected_binary_pcm", started, bytes=len(frame)))
            return {"no_turn": False, "unexpected": "binary_pcm"}
        payload = json.loads(frame)
        events.append(_event("recv_json", started, payload=payload))
        if payload.get("type") in {"turn_new", "turn_done", "output_text", "error", "session_close"}:
            return {"no_turn": False, "unexpected": payload}
    return {"no_turn": True}


async def _wait_closed_or_timeout(ws: Any, timeout_s: float) -> None:
    try:
        await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    except (asyncio.TimeoutError, ConnectionClosed):
        return


def _base_session_start(client_id: str, frame_ms: int) -> dict[str, Any]:
    args = Namespace(client_id=client_id, frame_ms=frame_ms)
    media = _input_info(frame_ms)
    output = {"sample_rate": 16000, "channels": 1, "bits_per_sample": 16}
    return _session_start_payload(args, media, output)


def _input_info(frame_ms: int) -> dict[str, int]:
    return {
        "sample_rate": 24000,
        "channels": 1,
        "bits_per_sample": 16,
        "frame_duration_ms": frame_ms,
    }


def _event(event: str, started: float, **kwargs: Any) -> dict[str, Any]:
    return {"event": event, "elapsed_ms": int((time.monotonic() - started) * 1000), **kwargs}


async def _can_connect_uri(uri: str) -> bool:
    try:
        async with websockets.connect(uri, ping_interval=None, open_timeout=2.0):
            return True
    except Exception:
        return False


def _can_open_tcp(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _copy_if_exists(src: Path, dst: Path) -> None:
    try:
        if src.exists():
            shutil.copy2(src, dst)
    except OSError:
        return


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _write_summary(path: Path, report: dict[str, Any]) -> None:
    lines = [
        "# AI Session Auto WAV Suite",
        "",
        f"- status: {report['status']}",
        f"- run_dir: `{report['run_dir']}`",
        f"- cases: {report['case_count']}",
        f"- pass/warn/fail: {report['pass_count']}/{report['warn_count']}/{report['fail_count']}",
        "",
        "| case | status | note |",
        "|---|---:|---|",
    ]
    for item in report["results"]:
        lines.append(f"| {item.get('case')} | {item.get('status')} | {item.get('note', item.get('message', ''))} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _default_run_dir() -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return Path("cloud_new/tests/_artifacts") / f"ai_session_auto_{stamp}"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run ai-session-ws/1 mock WAV scenarios against a real gateway.")
    parser.add_argument("--uri", default=DEFAULT_URI)
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--cases", default="all", help="Comma-separated case names or 'all'.")
    parser.add_argument("--frame-ms", type=int, default=20)
    parser.add_argument("--tail-noise-ms", type=int, default=3000)
    parser.add_argument("--tail-noise-wav", default=str(DEFAULT_TAIL_NOISE_WAV))
    parser.add_argument("--tail-noise-rms-dbfs", type=float, default=-55.0)
    parser.add_argument("--recv-timeout-s", type=float, default=240.0)
    parser.add_argument("--long-timeout-s", type=float, default=70.0)
    parser.add_argument("--output-sample-rate", type=int, default=16000)
    parser.add_argument("--no-realtime", action="store_false", dest="realtime")
    parser.set_defaults(realtime=True)
    return parser.parse_args()


if __name__ == "__main__":
    main()
