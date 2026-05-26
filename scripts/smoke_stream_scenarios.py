from __future__ import annotations

import argparse
import asyncio
import json
import time
import wave
from contextlib import suppress
from pathlib import Path
from typing import Any

import websockets


CLIENT_ID = "device_001122334456"
PROTOCOL_VERSION = "ai-session-ws/1"
DEFAULT_WAV_DIR = Path(__file__).resolve().parents[1] / "cloud_new" / "tests" / "wav"
OUTPUT_MEDIA_CONFIG = {
    "media_type": "audio",
    "format": "pcm_s16le",
    "sample_rate": 16000,
    "channels": 1,
    "bits_per_sample": 16,
}


def _load_wav_pcm(path: Path) -> tuple[bytes, dict[str, object]]:
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        bits_per_sample = wav.getsampwidth() * 8
        pcm = wav.readframes(wav.getnframes())
    if channels != 1 or bits_per_sample != 16:
        raise AssertionError(f"{path.name} must be mono 16-bit wav")
    return pcm, {
        "media_type": "audio",
        "format": "pcm_s16le",
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": bits_per_sample,
    }


async def _send_json(ws: Any, payload: dict[str, object]) -> None:
    await ws.send(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


async def _recv_json(ws: Any, *, timeout_s: float) -> dict[str, object]:
    frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    if not isinstance(frame, str):
        raise AssertionError(f"expected JSON text frame, got {type(frame).__name__}")
    payload = json.loads(frame)
    if not isinstance(payload, dict):
        raise AssertionError(f"JSON frame must be object: {payload!r}")
    return payload


async def _expect_type(ws: Any, expected_type: str, *, timeout_s: float = 10.0) -> dict[str, object]:
    payload = await _recv_json(ws, timeout_s=timeout_s)
    if payload.get("type") != expected_type:
        raise AssertionError(f"expected {expected_type}, got {payload}")
    return payload


def _raise_on_error_or_close(payload: dict[str, object], *, label: str) -> None:
    if payload.get("type") == "error":
        raise AssertionError(f"{label}: gateway returned error: {payload}")
    if payload.get("type") == "session_close":
        raise AssertionError(f"{label}: gateway closed session: {payload}")
    if payload.get("type") in {
        "connect_ack",
        "hello_ack",
        "session_ended",
        "disconnect",
        "asr_partial",
        "asr_final",
        "turn_cancelled",
    }:
        raise AssertionError(f"{label}: legacy protocol frame leaked: {payload}")


async def _connect_session(*, uri: str, wav_dir: Path, trace_prefix: str) -> tuple[Any, dict[str, object], str]:
    _, input_config = _load_wav_pcm(wav_dir / "audio_weather1.wav")
    ws = await websockets.connect(uri, ping_interval=None)
    await _send_json(
        ws,
        {
            "type": "session_start",
            "protocol_version": PROTOCOL_VERSION,
            "client_id": CLIENT_ID,
            "trace_id": f"{trace_prefix}-session-start",
            "input_media_config": input_config,
            "output_media_config": OUTPUT_MEDIA_CONFIG,
        },
    )
    ack = await _expect_type(ws, "session_start_ack")
    if ack.get("accepted") is not True:
        raise AssertionError(f"session_start_ack must be accepted: {ack}")
    session_id = ack.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise AssertionError(f"session_start_ack missing session_id: {ack}")
    await _send_json(ws, {"type": "wake_start", "session_id": session_id, "trace_id": f"{trace_prefix}-wake"})
    return ws, input_config, session_id


async def _close_session(ws: Any, *, session_id: str, trace_id: str) -> None:
    with suppress(Exception):
        await _send_json(ws, {"type": "session_close", "session_id": session_id, "trace_id": trace_id, "reason": "client_request"})
    with suppress(Exception):
        await ws.close()


async def _send_pcm_with_silence(
    ws: Any,
    *,
    pcm: bytes,
    input_config: dict[str, object],
    silence_ms: int,
) -> None:
    chunk_bytes = max(3200, int(input_config["sample_rate"]) * int(input_config["channels"]) * 2 // 10)
    for offset in range(0, len(pcm), chunk_bytes):
        await ws.send(pcm[offset : offset + chunk_bytes])
    silence_bytes = int(input_config["sample_rate"]) * int(input_config["channels"]) * 2 * silence_ms // 1000
    for offset in range(0, silence_bytes, chunk_bytes):
        await ws.send(b"\x00" * min(chunk_bytes, silence_bytes - offset))


async def _send_wav_with_silence(
    ws: Any,
    *,
    wav_dir: Path,
    wav_name: str,
    input_config: dict[str, object],
    silence_ms: int,
) -> None:
    pcm, _ = _load_wav_pcm(wav_dir / wav_name)
    await _send_pcm_with_silence(ws, pcm=pcm, input_config=input_config, silence_ms=silence_ms)


async def _send_silence(ws: Any, *, input_config: dict[str, object], silence_ms: int) -> None:
    silence_bytes = int(input_config["sample_rate"]) * int(input_config["channels"]) * 2 * silence_ms // 1000
    await _send_pcm_with_silence(ws, pcm=b"\x00" * silence_bytes, input_config=input_config, silence_ms=0)


async def _send_wav_prefix_with_silence(
    ws: Any,
    *,
    wav_dir: Path,
    wav_name: str,
    input_config: dict[str, object],
    max_ms: int,
    silence_ms: int,
) -> None:
    pcm, _ = _load_wav_pcm(wav_dir / wav_name)
    max_bytes = int(input_config["sample_rate"]) * int(input_config["channels"]) * 2 * max_ms // 1000
    await _send_pcm_with_silence(ws, pcm=pcm[:max_bytes], input_config=input_config, silence_ms=silence_ms)


async def _send_wav_with_gap(
    ws: Any,
    *,
    wav_dir: Path,
    wav_name: str,
    input_config: dict[str, object],
    gap_ms: int,
    silence_ms: int,
    gap_watch_s: float,
) -> None:
    pcm, _ = _load_wav_pcm(wav_dir / wav_name)
    split = len(pcm) // 2
    await _send_pcm_with_silence(ws, pcm=pcm[:split], input_config=input_config, silence_ms=gap_ms)
    await _assert_no_turn_activity(ws, label="short_gap_before_resume", timeout_s=gap_watch_s)
    await _send_pcm_with_silence(ws, pcm=pcm[split:], input_config=input_config, silence_ms=silence_ms)


async def _wait_turn_done(ws: Any, *, timeout_s: float) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    output_text = ""
    pcm_bytes = 0
    binary_frames = 0
    turn_id: str | None = None
    started_at = time.perf_counter()
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("timeout waiting for turn_new + output_text + stream PCM + turn_done")
        frame = await asyncio.wait_for(ws.recv(), timeout=remaining)
        if isinstance(frame, bytes):
            pcm_bytes += len(frame)
            binary_frames += 1
            continue
        payload = json.loads(frame)
        if not isinstance(payload, dict):
            raise AssertionError(f"JSON frame must be object: {payload!r}")
        _raise_on_error_or_close(payload, label="wait_turn_done")
        message_type = payload.get("type")
        if message_type == "turn_new":
            current_turn_id = payload.get("turn_id")
            if not isinstance(current_turn_id, str) or not current_turn_id:
                raise AssertionError(f"turn_new missing turn_id: {payload}")
            turn_id = current_turn_id
        elif message_type == "output_text":
            if turn_id is not None and payload.get("turn_id") != turn_id:
                continue
            output_text += str(payload.get("text") or "")
        elif message_type == "turn_done":
            if turn_id is not None and payload.get("turn_id") != turn_id:
                continue
            if turn_id is None:
                raise AssertionError(f"turn_done arrived before turn_new: {payload}")
            return {
                "turn_id": turn_id,
                "output_text": output_text.strip(),
                "pcm_bytes": pcm_bytes,
                "binary_frames": binary_frames,
                "elapsed_ms": int((time.perf_counter() - started_at) * 1000),
                "turn_done": payload,
            }


async def _assert_no_turn_activity(ws: Any, *, label: str, timeout_s: float) -> dict[str, int]:
    json_frames = 0
    binary_frames = 0
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return {"json_frames": json_frames, "binary_frames": binary_frames}
        try:
            frame = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except asyncio.TimeoutError:
            return {"json_frames": json_frames, "binary_frames": binary_frames}
        if isinstance(frame, bytes):
            binary_frames += 1
            raise AssertionError(f"{label}: unexpected binary PCM frame bytes={len(frame)}")
        payload = json.loads(frame)
        if not isinstance(payload, dict):
            raise AssertionError(f"{label}: JSON frame must be object: {payload!r}")
        json_frames += 1
        _raise_on_error_or_close(payload, label=label)
        if payload.get("type") in {"turn_new", "output_text", "turn_done"}:
            raise AssertionError(f"{label}: unexpected turn frame: {payload}")


async def _multi_turn(uri: str, wav_dir: Path, silence_ms: int) -> None:
    ws, input_config, session_id = await _connect_session(uri=uri, wav_dir=wav_dir, trace_prefix="multi")
    try:
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_weather1.wav", input_config=input_config, silence_ms=silence_ms)
        first = await _wait_turn_done(ws, timeout_s=180.0)
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_weather2.wav", input_config=input_config, silence_ms=silence_ms)
        second = await _wait_turn_done(ws, timeout_s=180.0)
        if not first["output_text"] or not second["output_text"]:
            raise AssertionError("multi-turn output_text must be non-empty")
        if int(first["pcm_bytes"]) <= 0 or int(second["pcm_bytes"]) <= 0:
            raise AssertionError("multi-turn PCM must be non-empty")
        print(
            "[pixel-soul-scenario] multi_turn ok: "
            f"first={first['output_text']!r} first_pcm={first['pcm_bytes']} first_ms={first['elapsed_ms']} "
            f"second={second['output_text']!r} second_pcm={second['pcm_bytes']} second_ms={second['elapsed_ms']}",
            flush=True,
        )
    finally:
        await _close_session(ws, session_id=session_id, trace_id="multi-close")


async def _short_gap_single_turn(uri: str, wav_dir: Path, silence_ms: int, gap_ms: int, gap_watch_s: float) -> None:
    ws, input_config, session_id = await _connect_session(uri=uri, wav_dir=wav_dir, trace_prefix="short-gap")
    try:
        await _send_wav_with_gap(
            ws,
            wav_dir=wav_dir,
            wav_name="audio_weather1.wav",
            input_config=input_config,
            gap_ms=gap_ms,
            silence_ms=silence_ms,
            gap_watch_s=gap_watch_s,
        )
        result = await _wait_turn_done(ws, timeout_s=180.0)
        if not result["output_text"]:
            raise AssertionError("short_gap output_text must be non-empty")
        if int(result["pcm_bytes"]) <= 0:
            raise AssertionError("short_gap PCM must be non-empty")
        print(
            "[pixel-soul-scenario] short_gap_single_turn ok: "
            f"reply={result['output_text']!r} pcm={result['pcm_bytes']} elapsed_ms={result['elapsed_ms']}",
            flush=True,
        )
    finally:
        await _close_session(ws, session_id=session_id, trace_id="short-gap-close")


async def _noise_or_silence_no_turn(
    uri: str,
    wav_dir: Path,
    silence_ms: int,
    noise_watch_s: float,
    noise_wav: str,
) -> None:
    ws, input_config, session_id = await _connect_session(uri=uri, wav_dir=wav_dir, trace_prefix="noise")
    try:
        await _send_silence(ws, input_config=input_config, silence_ms=silence_ms)
        silent = await _assert_no_turn_activity(ws, label="pure_silence", timeout_s=noise_watch_s)
        await _send_wav_prefix_with_silence(
            ws,
            wav_dir=wav_dir,
            wav_name=noise_wav,
            input_config=input_config,
            max_ms=3000,
            silence_ms=silence_ms,
        )
        noise = await _assert_no_turn_activity(ws, label="noise_no_turn", timeout_s=noise_watch_s)
        print(
            "[pixel-soul-scenario] noise_or_silence_no_turn ok: "
            f"silence_json={silent['json_frames']} silence_binary={silent['binary_frames']} "
            f"noise_wav={noise_wav} noise_json={noise['json_frames']} noise_binary={noise['binary_frames']}",
            flush=True,
        )
    finally:
        await _close_session(ws, session_id=session_id, trace_id="noise-close")


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Run ai-session-ws/1 WebSocket scenario smoke against local gateway.")
    parser.add_argument("--uri", default="ws://127.0.0.1:8765")
    parser.add_argument("--wav-dir", type=Path, default=DEFAULT_WAV_DIR)
    parser.add_argument("--silence-ms", type=int, default=1200)
    parser.add_argument("--short-gap-ms", type=int, default=300)
    parser.add_argument("--gap-watch-s", type=float, default=5.0)
    parser.add_argument("--noise-watch-s", type=float, default=5.0)
    parser.add_argument("--noise-wav", default="audio_noise_keyboard.wav")
    parser.add_argument("--skip-short-gap", action="store_true")
    parser.add_argument("--skip-noise", action="store_true")
    args = parser.parse_args()

    await _multi_turn(args.uri, args.wav_dir, args.silence_ms)
    if not args.skip_short_gap:
        await _short_gap_single_turn(args.uri, args.wav_dir, args.silence_ms, args.short_gap_ms, args.gap_watch_s)
    if not args.skip_noise:
        await _noise_or_silence_no_turn(args.uri, args.wav_dir, args.silence_ms, args.noise_watch_s, args.noise_wav)


if __name__ == "__main__":
    asyncio.run(_main())
