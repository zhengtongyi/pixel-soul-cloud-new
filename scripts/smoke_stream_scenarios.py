from __future__ import annotations

import argparse
import asyncio
import json
import time
import wave
from pathlib import Path
from typing import Any, Callable

import websockets


DEVICE_ID = "device_001122334456"
DEFAULT_WAV_DIR = Path(__file__).resolve().parents[1] / "cloud_new" / "tests" / "wav"


def _load_wav_pcm(path: Path) -> tuple[bytes, dict[str, object]]:
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        bits_per_sample = wav.getsampwidth() * 8
        pcm = wav.readframes(wav.getnframes())
    if channels != 1 or bits_per_sample != 16:
        raise AssertionError(f"{path.name} must be mono 16-bit wav")
    return pcm, {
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


async def _wait_json(ws: Any, predicate: Callable[[dict[str, object]], bool], *, timeout_s: float) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("timeout waiting for JSON predicate")
        frame = await asyncio.wait_for(ws.recv(), timeout=remaining)
        if isinstance(frame, bytes):
            continue
        payload = json.loads(frame)
        if payload.get("type") == "error":
            raise AssertionError(f"gateway returned error: {payload}")
        if payload.get("type") == "disconnect":
            raise AssertionError(f"gateway disconnected: {payload}")
        if predicate(payload):
            return payload


async def _connect_stream(
    *,
    uri: str,
    wav_dir: Path,
    session_id: str,
    stream_id: str,
    turn_id: str,
) -> tuple[Any, dict[str, object]]:
    _, input_config = _load_wav_pcm(wav_dir / "audio_weather1.wav")
    ws = await websockets.connect(uri, ping_interval=None)
    await _send_json(
        ws,
        {
            "type": "connect",
            "device_id": DEVICE_ID,
            "trace_id": f"{session_id}-connect",
            "input_audio_config": input_config,
            "output_audio_config": {
                "format": "pcm_s16le",
                "sample_rate": 16000,
                "channels": 1,
                "bits_per_sample": 16,
            },
        },
    )
    await _expect_type(ws, "connect_ack")
    await _send_json(
        ws,
        {
            "type": "hello",
            "session_id": session_id,
            "cold_start_warmup": False,
            "trace_id": f"{session_id}-hello",
        },
    )
    await _wait_json(ws, lambda p: p.get("type") == "hello_ack", timeout_s=10.0)
    await _send_json(
        ws,
        {
            "type": "audio_stream_start",
            "session_id": session_id,
            "turn_id": turn_id,
            "stream_id": stream_id,
            "trace_id": f"{session_id}-stream",
        },
    )
    return ws, input_config


async def _send_wav_with_silence(
    ws: Any,
    *,
    wav_dir: Path,
    wav_name: str,
    input_config: dict[str, object],
    silence_ms: int,
) -> None:
    pcm, _ = _load_wav_pcm(wav_dir / wav_name)
    chunk_bytes = max(3200, int(input_config["sample_rate"]) * int(input_config["channels"]) * 2 // 10)
    for offset in range(0, len(pcm), chunk_bytes):
        await ws.send(pcm[offset : offset + chunk_bytes])
    silence_bytes = int(input_config["sample_rate"]) * int(input_config["channels"]) * 2 * silence_ms // 1000
    for offset in range(0, silence_bytes, chunk_bytes):
        await ws.send(b"\x00" * min(chunk_bytes, silence_bytes - offset))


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


async def _send_silence(
    ws: Any,
    *,
    input_config: dict[str, object],
    silence_ms: int,
) -> None:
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
    await _assert_no_agent_activity(
        ws,
        label="short_gap_before_resume",
        timeout_s=gap_watch_s,
        forbidden_events={"reply_text", "turn_done", "turn_cancelled", "asr_final"},
        forbid_binary=True,
    )
    await _send_pcm_with_silence(ws, pcm=pcm[split:], input_config=input_config, silence_ms=silence_ms)


async def _wait_turn_done(ws: Any, *, timeout_s: float) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    reply_text = ""
    pcm_bytes = 0
    started_at = time.perf_counter()
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("timeout waiting for turn_done")
        frame = await asyncio.wait_for(ws.recv(), timeout=remaining)
        if isinstance(frame, bytes):
            pcm_bytes += len(frame)
            continue
        payload = json.loads(frame)
        if payload.get("type") == "error":
            raise AssertionError(f"gateway returned error: {payload}")
        if payload.get("type") == "disconnect":
            raise AssertionError(f"gateway disconnected: {payload}")
        if payload.get("type") == "event" and payload.get("event") == "reply_text":
            data = payload.get("data")
            if isinstance(data, dict):
                reply_text += str(data.get("text") or "")
        if payload.get("type") == "event" and payload.get("event") == "turn_cancelled":
            raise AssertionError(f"unexpected turn_cancelled while waiting for turn_done: {payload}")
        if payload.get("type") == "event" and payload.get("event") == "turn_done":
            return {
                "reply_text": reply_text.strip(),
                "pcm_bytes": pcm_bytes,
                "elapsed_ms": int((time.perf_counter() - started_at) * 1000),
                "event": payload,
            }


async def _wait_turn_cancelled(ws: Any, *, timeout_s: float) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    saw_reply_text = False
    pcm_bytes = 0
    started_at = time.perf_counter()
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("timeout waiting for turn_cancelled")
        frame = await asyncio.wait_for(ws.recv(), timeout=remaining)
        if isinstance(frame, bytes):
            pcm_bytes += len(frame)
            continue
        payload = json.loads(frame)
        if payload.get("type") == "error":
            raise AssertionError(f"gateway returned error: {payload}")
        if payload.get("type") == "event" and payload.get("event") == "reply_text":
            saw_reply_text = True
        if payload.get("type") == "event" and payload.get("event") == "turn_cancelled":
            payload["saw_reply_text_before_cancel"] = saw_reply_text
            payload["pcm_bytes_before_cancel"] = pcm_bytes
            payload["elapsed_ms"] = int((time.perf_counter() - started_at) * 1000)
            return payload


async def _wait_stream_progress(ws: Any, *, timeout_s: float) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("timeout waiting for reply_text or binary PCM")
        frame = await asyncio.wait_for(ws.recv(), timeout=remaining)
        if isinstance(frame, bytes):
            return {"kind": "binary", "bytes": len(frame)}
        payload = json.loads(frame)
        if payload.get("type") == "error":
            raise AssertionError(f"gateway returned error: {payload}")
        if payload.get("type") == "disconnect":
            raise AssertionError(f"gateway disconnected: {payload}")
        if payload.get("type") == "event" and payload.get("event") == "turn_cancelled":
            raise AssertionError(f"unexpected turn_cancelled while waiting for stream progress: {payload}")
        if payload.get("type") == "event" and payload.get("event") == "reply_text":
            data = payload.get("data")
            text = str(data.get("text") or "") if isinstance(data, dict) else ""
            return {"kind": "reply_text", "text": text, "payload": payload}


async def _assert_no_agent_activity(
    ws: Any,
    *,
    label: str,
    timeout_s: float,
    forbidden_events: set[str] | None = None,
    forbid_binary: bool = True,
) -> dict[str, int]:
    forbidden = forbidden_events or {"reply_text", "turn_done", "turn_cancelled"}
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
            if forbid_binary:
                raise AssertionError(f"{label}: unexpected binary PCM frame bytes={len(frame)}")
            continue
        payload = json.loads(frame)
        json_frames += 1
        if payload.get("type") == "error":
            raise AssertionError(f"{label}: gateway returned error: {payload}")
        if payload.get("type") == "disconnect":
            raise AssertionError(f"{label}: gateway disconnected: {payload}")
        event = payload.get("event") if payload.get("type") == "event" else None
        if isinstance(event, str) and event in forbidden:
            raise AssertionError(f"{label}: unexpected event {event}: {payload}")


async def _multi_turn(uri: str, wav_dir: Path, silence_ms: int) -> None:
    ws, input_config = await _connect_stream(
        uri=uri,
        wav_dir=wav_dir,
        session_id="sess_multi_real",
        stream_id="stream_multi_real",
        turn_id="turn_multi_real",
    )
    try:
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_weather1.wav", input_config=input_config, silence_ms=silence_ms)
        first = await _wait_turn_done(ws, timeout_s=180.0)
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_weather2.wav", input_config=input_config, silence_ms=silence_ms)
        second = await _wait_turn_done(ws, timeout_s=180.0)
        if not first["reply_text"] or not second["reply_text"]:
            raise AssertionError("multi-turn reply_text must be non-empty")
        if int(first["pcm_bytes"]) <= 0 or int(second["pcm_bytes"]) <= 0:
            raise AssertionError("multi-turn PCM must be non-empty")
        print(
            "[pixel-soul-scenario] multi_turn ok: "
            f"first={first['reply_text']!r} first_pcm={first['pcm_bytes']} first_ms={first['elapsed_ms']} "
            f"second={second['reply_text']!r} second_pcm={second['pcm_bytes']} second_ms={second['elapsed_ms']}",
            flush=True,
        )
        await _send_json(ws, {"type": "end", "session_id": "sess_multi_real", "trace_id": "multi-end"})
    finally:
        await ws.close()


async def _short_gap_single_turn(uri: str, wav_dir: Path, silence_ms: int, gap_ms: int, gap_watch_s: float) -> None:
    ws, input_config = await _connect_stream(
        uri=uri,
        wav_dir=wav_dir,
        session_id="sess_short_gap_real",
        stream_id="stream_short_gap_real",
        turn_id="turn_short_gap_real",
    )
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
        if not result["reply_text"]:
            raise AssertionError("short_gap reply_text must be non-empty")
        if int(result["pcm_bytes"]) <= 0:
            raise AssertionError("short_gap PCM must be non-empty")
        print(
            "[pixel-soul-scenario] short_gap_single_turn ok: "
            f"reply={result['reply_text']!r} pcm={result['pcm_bytes']} elapsed_ms={result['elapsed_ms']}",
            flush=True,
        )
        await _send_json(ws, {"type": "end", "session_id": "sess_short_gap_real", "trace_id": "short-gap-end"})
    finally:
        await ws.close()


async def _interrupt_stop(uri: str, wav_dir: Path, silence_ms: int) -> None:
    ws, input_config = await _connect_stream(
        uri=uri,
        wav_dir=wav_dir,
        session_id="sess_interrupt_real",
        stream_id="stream_interrupt_real",
        turn_id="turn_interrupt_real",
    )
    try:
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_long_story.wav", input_config=input_config, silence_ms=silence_ms)
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_control5.wav", input_config=input_config, silence_ms=silence_ms)
        cancelled = await _wait_turn_cancelled(ws, timeout_s=180.0)
        if cancelled.get("reason") != "stop_text":
            raise AssertionError(f"unexpected cancel reason: {cancelled}")
        print(
            "[pixel-soul-scenario] interrupt_stop ok: "
            f"saw_reply={cancelled.get('saw_reply_text_before_cancel')} "
            f"pcm_before_cancel={cancelled.get('pcm_bytes_before_cancel')} "
            f"elapsed_ms={cancelled.get('elapsed_ms')} "
            f"data={cancelled.get('data')}",
            flush=True,
        )
        await _send_json(ws, {"type": "end", "session_id": "sess_interrupt_real", "trace_id": "interrupt-end"})
    finally:
        await ws.close()


async def _busy_non_stop_interjection(uri: str, wav_dir: Path, silence_ms: int, post_watch_s: float) -> None:
    ws, input_config = await _connect_stream(
        uri=uri,
        wav_dir=wav_dir,
        session_id="sess_busy_interject_real",
        stream_id="stream_busy_interject_real",
        turn_id="turn_busy_interject_real",
    )
    try:
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_long_story.wav", input_config=input_config, silence_ms=silence_ms)
        progress = await _wait_stream_progress(ws, timeout_s=180.0)
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_weather1.wav", input_config=input_config, silence_ms=silence_ms)
        await _send_wav_with_silence(ws, wav_dir=wav_dir, wav_name="audio_weather2.wav", input_config=input_config, silence_ms=silence_ms)
        result = await _wait_turn_done(ws, timeout_s=180.0)
        reply_text = result["reply_text"] or progress.get("text") or ""
        if not reply_text:
            raise AssertionError("busy_non_stop_interjection reply_text must be non-empty")
        post = await _assert_no_agent_activity(
            ws,
            label="busy_non_stop_interjection_after_turn_done",
            timeout_s=post_watch_s,
            forbidden_events={"reply_text", "turn_done", "turn_cancelled"},
            forbid_binary=True,
        )
        print(
            "[pixel-soul-scenario] busy_non_stop_interjection ok: "
            f"progress={progress['kind']} reply={reply_text!r} "
            f"pcm={result['pcm_bytes']} elapsed_ms={result['elapsed_ms']} "
            f"post_json={post['json_frames']} post_binary={post['binary_frames']}",
            flush=True,
        )
        await _send_json(ws, {"type": "end", "session_id": "sess_busy_interject_real", "trace_id": "busy-interject-end"})
    finally:
        await ws.close()


async def _noise_or_silence_no_agent(
    uri: str,
    wav_dir: Path,
    silence_ms: int,
    noise_watch_s: float,
    noise_wav: str,
) -> None:
    ws, input_config = await _connect_stream(
        uri=uri,
        wav_dir=wav_dir,
        session_id="sess_noise_real",
        stream_id="stream_noise_real",
        turn_id="turn_noise_real",
    )
    try:
        await _send_silence(ws, input_config=input_config, silence_ms=silence_ms)
        silent = await _assert_no_agent_activity(
            ws,
            label="pure_silence",
            timeout_s=noise_watch_s,
            forbidden_events={"reply_text", "turn_done", "turn_cancelled"},
            forbid_binary=True,
        )
        await _send_wav_prefix_with_silence(
            ws,
            wav_dir=wav_dir,
            wav_name=noise_wav,
            input_config=input_config,
            max_ms=3000,
            silence_ms=silence_ms,
        )
        noise = await _assert_no_agent_activity(
            ws,
            label="noise_no_agent",
            timeout_s=noise_watch_s,
            forbidden_events={"reply_text", "turn_cancelled"},
            forbid_binary=True,
        )
        print(
            "[pixel-soul-scenario] noise_or_silence_no_agent ok: "
            f"silence_json={silent['json_frames']} silence_binary={silent['binary_frames']} "
            f"noise_wav={noise_wav} noise_json={noise['json_frames']} noise_binary={noise['binary_frames']}",
            flush=True,
        )
        await _send_json(ws, {"type": "end", "session_id": "sess_noise_real", "trace_id": "noise-end"})
    finally:
        await ws.close()


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Run real WebSocket streaming scenario smoke against local gateway.")
    parser.add_argument("--uri", default="ws://127.0.0.1:8765")
    parser.add_argument("--wav-dir", type=Path, default=DEFAULT_WAV_DIR)
    parser.add_argument("--silence-ms", type=int, default=1200)
    parser.add_argument("--short-gap-ms", type=int, default=300)
    parser.add_argument("--gap-watch-s", type=float, default=5.0)
    parser.add_argument("--post-watch-s", type=float, default=8.0)
    parser.add_argument("--noise-watch-s", type=float, default=5.0)
    parser.add_argument("--noise-wav", default="audio_noise_keyboard.wav")
    parser.add_argument("--skip-short-gap", action="store_true")
    parser.add_argument("--skip-interrupt", action="store_true")
    parser.add_argument("--skip-busy-interjection", action="store_true")
    parser.add_argument("--skip-noise", action="store_true")
    args = parser.parse_args()

    await _multi_turn(args.uri, args.wav_dir, args.silence_ms)
    if not args.skip_short_gap:
        await _short_gap_single_turn(args.uri, args.wav_dir, args.silence_ms, args.short_gap_ms, args.gap_watch_s)
    if not args.skip_interrupt:
        await _interrupt_stop(args.uri, args.wav_dir, args.silence_ms)
    if not args.skip_busy_interjection:
        await _busy_non_stop_interjection(args.uri, args.wav_dir, args.silence_ms, args.post_watch_s)
    if not args.skip_noise:
        await _noise_or_silence_no_agent(args.uri, args.wav_dir, args.silence_ms, args.noise_watch_s, args.noise_wav)


if __name__ == "__main__":
    asyncio.run(_main())
