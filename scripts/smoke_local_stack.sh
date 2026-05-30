#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../deploy/local/bin/common.sh
source "$ROOT_DIR/deploy/local/bin/common.sh"

if [[ ! -x "$(venv_python "$GATEWAY_VENV")" ]]; then
  log "missing gateway venv; run scripts/bootstrap_local_stack.sh first"
  exit 1
fi

export PYTHONPATH="$ROOT_DIR"
export PIXEL_SOUL_ASR_CONFIG="$CONFIG_DIR/asr_client.config.json"
export PIXEL_SOUL_TTS_CONFIG="$CONFIG_DIR/tts_client.config.json"
export PIXEL_SOUL_AGENT_CONFIG="$CONFIG_DIR/agent_client.config.json"
export PIXEL_SOUL_ASR_SMOKE_WAV="${PIXEL_SOUL_ASR_SMOKE_WAV:-$ROOT_DIR/cloud_new/tests/wav/audio_weather1.wav}"
export PIXEL_SOUL_TTS_SMOKE_TEXT="${PIXEL_SOUL_TTS_SMOKE_TEXT:-你好}"
export PIXEL_SOUL_GATEWAY_PORT="$GATEWAY_PORT"
export PIXEL_SOUL_ASR_PORT="$ASR_PORT"
export PIXEL_SOUL_TTS_PORT="$TTS_PORT"
export PIXEL_SOUL_SMOKE_TAIL_NOISE_WAV="${PIXEL_SOUL_SMOKE_TAIL_NOISE_WAV:-$ROOT_DIR/cloud_new/tests/wav/audio_noise_keyboard.wav}"
export PIXEL_SOUL_SMOKE_TAIL_NOISE_RMS="${PIXEL_SOUL_SMOKE_TAIL_NOISE_RMS:-20}"
export PIXEL_SOUL_SMOKE_NOISE_FRAME_MS="${PIXEL_SOUL_SMOKE_NOISE_FRAME_MS:-100}"

"$(venv_python "$GATEWAY_VENV")" - <<'PY'
from __future__ import annotations

import asyncio
import json
import os
import sys
import wave
from pathlib import Path
from urllib import request

from cloud_new.clients.asr_client import AsrAudioMetadata, AsrRequest, create_asr_client_from_config_file
from cloud_new.clients.tts_client import TtsOutputConfig, TtsRequest, create_tts_client_from_config_file


DEVICE_ID = "device_001122334455"


def log(message: str) -> None:
    print(f"[pixel-soul-local] {message}", flush=True)


def health(name: str, port: str) -> None:
    url = f"http://127.0.0.1:{port}/health"
    with request.urlopen(url, timeout=5.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("ok") is not True:
        raise AssertionError(f"{name} health failed: {payload}")
    log(f"{name} health ok: {url}")


def tcp_ready(name: str, port: str) -> None:
    import socket

    sock = socket.socket()
    sock.settimeout(2.0)
    try:
        if sock.connect_ex(("127.0.0.1", int(port))) != 0:
            raise AssertionError(f"{name} tcp port is not ready: {port}")
    finally:
        sock.close()
    log(f"{name} tcp ok: 127.0.0.1:{port}")


def wav_metadata(path: Path) -> AsrAudioMetadata:
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        bits_per_sample = wav.getsampwidth() * 8
        frames = wav.getnframes()
    duration_ms = int(frames * 1000 / sample_rate)
    return AsrAudioMetadata(
        audio_format="wav",
        sample_rate=sample_rate,
        channels=channels,
        bits_per_sample=bits_per_sample,
        duration_ms=duration_ms,
        bytes_len=path.stat().st_size,
    )


def wav_stream_input(path: Path) -> tuple[bytes, dict[str, object], int]:
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        bits_per_sample = wav.getsampwidth() * 8
        frames = wav.getnframes()
        pcm = wav.readframes(frames)
    if channels != 1 or bits_per_sample != 16:
        raise AssertionError(
            f"gateway streaming smoke requires mono 16-bit wav, got channels={channels} bits={bits_per_sample}"
        )
    config = {
        "media_type": "audio",
        "format": "pcm_s16le",
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": bits_per_sample,
    }
    return pcm, config, frames


def match_pcm_config(pcm: bytes, source_config: dict[str, object], target_config: dict[str, object]) -> bytes:
    if source_config["channels"] != target_config["channels"] or source_config["bits_per_sample"] != target_config["bits_per_sample"]:
        raise AssertionError(f"tail noise wav media config must match smoke input: {source_config} != {target_config}")
    source_rate = int(source_config["sample_rate"])
    target_rate = int(target_config["sample_rate"])
    if source_rate == target_rate:
        return pcm
    if source_rate <= 0 or target_rate <= 0:
        raise AssertionError(f"invalid tail noise sample rate: source={source_rate} target={target_rate}")
    samples = memoryview(pcm).cast("h")
    output_len = max(1, int(len(samples) * target_rate / source_rate))
    ratio = source_rate / target_rate
    out = bytearray()
    for index in range(output_len):
        out.extend(int(samples[min(len(samples) - 1, int(index * ratio))]).to_bytes(2, byteorder=sys.byteorder, signed=True))
    return bytes(out)


def scale_pcm_rms(pcm: bytes, target_rms: int) -> bytes:
    if target_rms <= 0 or not pcm:
        return pcm
    samples = memoryview(pcm).cast("h")
    rms = int((sum(int(sample) * int(sample) for sample in samples) / max(1, len(samples))) ** 0.5)
    if rms <= 0:
        return pcm
    gain = target_rms / rms
    out = bytearray()
    for sample in samples:
        value = int(round(int(sample) * gain))
        out.extend(max(-32768, min(32767, value)).to_bytes(2, byteorder=sys.byteorder, signed=True))
    return bytes(out)


async def close_client(client: object) -> None:
    close = getattr(client, "close", None)
    if close is None:
        return
    result = close()
    if hasattr(result, "__await__"):
        await result


async def smoke_asr(audio_path: Path) -> None:
    asr_metadata = wav_metadata(audio_path)
    client = create_asr_client_from_config_file(os.environ["PIXEL_SOUL_ASR_CONFIG"])
    try:
        result = await client.transcribe(
            AsrRequest(
                metadata=asr_metadata,
                audio_path=str(audio_path),
                trace_id="local-smoke-asr",
            )
        )
    finally:
        await close_client(client)
    if not result.transcript.strip():
        raise AssertionError("ASR smoke returned empty transcript")
    log(f"ASR smoke ok: transcript={result.transcript.strip()!r} latency_ms={result.timing.latency_ms}")


async def smoke_tts() -> None:
    client = create_tts_client_from_config_file(os.environ["PIXEL_SOUL_TTS_CONFIG"])
    try:
        chunks = [
            chunk
            async for chunk in client.stream_synthesize(
                TtsRequest(
                    text=os.environ["PIXEL_SOUL_TTS_SMOKE_TEXT"],
                    output=TtsOutputConfig(mode="bytes", preferred_format="raw"),
                    trace_id="local-smoke-tts",
                )
            )
        ]
    finally:
        await close_client(client)
    audio_len = sum(len(chunk.bytes_data or b"") for chunk in chunks)
    if audio_len <= 0:
        raise AssertionError("TTS streaming smoke returned empty audio")
    log(f"TTS streaming smoke ok: chunks={len(chunks)} bytes={audio_len}")


async def smoke_gateway(audio_path: Path) -> None:
    try:
        import websockets
    except ImportError as exc:
        raise AssertionError("websockets is required for gateway smoke") from exc

    pcm, input_config, _frame_count = wav_stream_input(audio_path)
    uri = f"ws://127.0.0.1:{os.environ['PIXEL_SOUL_GATEWAY_PORT']}"
    async with websockets.connect(uri, ping_interval=None) as ws:
        await ws.send(
            json.dumps(
                {
                    "type": "session_start",
                    "protocol_version": "ai-session-ws/1",
                    "client_id": DEVICE_ID,
                    "trace_id": "local-smoke-session-start",
                    "input_media_config": input_config,
                    "output_media_config": {
                        "media_type": "audio",
                        "format": "pcm_s16le",
                        "sample_rate": 16000,
                        "channels": 1,
                        "bits_per_sample": 16,
                    },
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        ack = await expect_json(ws, "session_start_ack", timeout_s=10.0)
        session_id = str(ack["session_id"])
        await ws.send(json.dumps({"type": "wake_start", "session_id": session_id, "trace_id": "local-smoke-wake"}, separators=(",", ":")))
        chunk_bytes = max(3200, input_config["sample_rate"] * input_config["channels"] * 2 // 10)
        for offset in range(0, len(pcm), chunk_bytes):
            await ws.send(pcm[offset : offset + chunk_bytes])
        noise_path = Path(os.environ["PIXEL_SOUL_SMOKE_TAIL_NOISE_WAV"])
        if not noise_path.is_file():
            raise AssertionError(f"smoke tail noise wav not found: {noise_path}")
        noise_pcm, noise_config, _ = wav_stream_input(noise_path)
        noise_pcm = match_pcm_config(noise_pcm, noise_config, input_config)
        noise_pcm = scale_pcm_rms(noise_pcm, int(os.environ["PIXEL_SOUL_SMOKE_TAIL_NOISE_RMS"]))

        tail_noise_task = asyncio.create_task(send_tail_noise_until_done(ws, noise_pcm, input_config))
        try:
            result = await wait_stream_reply(ws, timeout_s=180.0)
        finally:
            tail_noise_task.cancel()
            try:
                await tail_noise_task
            except asyncio.CancelledError:
                pass
        log(
            "gateway smoke ok: text=%r pcm_bytes=%s binary_frames=%s"
            % (result["text"], result["pcm_bytes"], result["binary_frames"])
        )

        await ws.send(json.dumps({"type": "session_close", "session_id": session_id, "trace_id": "local-smoke-close", "reason": "client_request"}, separators=(",", ":")))


async def send_tail_noise_until_done(ws: object, noise_pcm: bytes, input_config: dict[str, object]) -> None:
    frame_ms = int(os.environ["PIXEL_SOUL_SMOKE_NOISE_FRAME_MS"])
    chunk_bytes = max(2, int(input_config["sample_rate"]) * int(input_config["channels"]) * 2 * frame_ms // 1000)
    offset = 0
    while True:
        if offset >= len(noise_pcm):
            offset = 0
        frame = noise_pcm[offset : offset + chunk_bytes]
        offset += chunk_bytes
        if not frame:
            continue
        await ws.send(frame)
        await asyncio.sleep(frame_ms / 1000)


async def expect_json(ws: object, expected_type: str, *, timeout_s: float) -> dict[str, object]:
    payload = await recv_json(ws, timeout_s=timeout_s)
    if payload.get("type") != expected_type:
        raise AssertionError(f"expected {expected_type}, got {payload}")
    return payload


async def wait_json_until(ws: object, expected_type: str, *, timeout_s: float) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError(f"timeout waiting for {expected_type}")
        payload = await recv_json(ws, timeout_s=remaining)
        if payload.get("type") == "error":
            raise AssertionError(f"gateway returned error: {payload}")
        if payload.get("type") == "session_close":
            raise AssertionError(f"gateway closed session during smoke: {payload}")
        if payload.get("type") == expected_type:
            return payload


async def wait_stream_reply(ws: object, *, timeout_s: float) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    reply_text = ""
    pcm_bytes = 0
    binary_frames = 0
    turn_done = False
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("timeout waiting for reply_text + stream PCM + turn_done")
        frame = await asyncio.wait_for(ws.recv(), timeout=remaining)
        if isinstance(frame, bytes):
            if frame:
                pcm_bytes += len(frame)
                binary_frames += 1
            continue
        payload = json.loads(frame)
        if not isinstance(payload, dict):
            raise AssertionError(f"JSON frame must be object: {payload}")
        if payload.get("type") == "error":
            raise AssertionError(f"gateway returned error: {payload}")
        if payload.get("type") == "session_close":
            raise AssertionError(f"gateway closed session during smoke: {payload}")
        if payload.get("type") == "output_text":
            reply_text += str(payload.get("text") or "")
        if payload.get("type") == "turn_done":
            turn_done = True
        if reply_text.strip() and pcm_bytes > 0 and turn_done:
            return {"text": reply_text.strip(), "pcm_bytes": pcm_bytes, "binary_frames": binary_frames}


async def recv_json(ws: object, *, timeout_s: float) -> dict[str, object]:
    frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    if not isinstance(frame, str):
        raise AssertionError(f"expected JSON text frame, got {type(frame).__name__}")
    payload = json.loads(frame)
    if not isinstance(payload, dict):
        raise AssertionError(f"JSON frame must be object: {payload}")
    return payload


async def main() -> None:
    audio_path = Path(os.environ["PIXEL_SOUL_ASR_SMOKE_WAV"])
    if not audio_path.is_file():
        raise AssertionError(f"smoke wav not found: {audio_path}")
    health("asr", os.environ["PIXEL_SOUL_ASR_PORT"])
    tcp_ready("tts", os.environ["PIXEL_SOUL_TTS_PORT"])
    await smoke_asr(audio_path)
    await smoke_tts()
    await smoke_gateway(audio_path)
    log("local stack smoke done")


try:
    asyncio.run(main())
except Exception as exc:
    print(f"[pixel-soul-local] smoke failed: {exc}", file=sys.stderr, flush=True)
    raise
PY
