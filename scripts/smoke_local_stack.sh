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
from cloud_new.clients.tts_client import TtsRequest, create_tts_client_from_config_file


DEVICE_ID = "device_001122334455"
SESSION_ID = "sess_local_smoke"
TURN_ID = "turn_local_smoke"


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


def wav_metadata(path: Path) -> tuple[AsrAudioMetadata, dict[str, object]]:
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        bits_per_sample = wav.getsampwidth() * 8
        frames = wav.getnframes()
    duration_ms = int(frames * 1000 / sample_rate)
    asr_metadata = AsrAudioMetadata(
        audio_format="wav",
        sample_rate=sample_rate,
        channels=channels,
        bits_per_sample=bits_per_sample,
        duration_ms=duration_ms,
        bytes_len=path.stat().st_size,
    )
    gateway_metadata = {
        "type": "audio",
        "session_id": SESSION_ID,
        "turn_id": TURN_ID,
        "trace_id": "local-smoke-audio",
        "audio_format": "wav",
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": bits_per_sample,
        "actual_bytes": path.stat().st_size,
        "duration_ms": duration_ms,
    }
    return asr_metadata, gateway_metadata


async def close_client(client: object) -> None:
    close = getattr(client, "close", None)
    if close is None:
        return
    result = close()
    if hasattr(result, "__await__"):
        await result


async def smoke_asr(audio_path: Path) -> None:
    asr_metadata, _ = wav_metadata(audio_path)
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
        result = await client.synthesize(TtsRequest(text=os.environ["PIXEL_SOUL_TTS_SMOKE_TEXT"], trace_id="local-smoke-tts"))
    finally:
        await close_client(client)
    audio = result.audio.bytes_data or (Path(result.audio.path).read_bytes() if result.audio.path else b"")
    if len(audio) < 44:
        raise AssertionError("TTS smoke returned invalid wav bytes")
    log(f"TTS smoke ok: bytes={len(audio)} latency_ms={result.timing.latency_ms}")


async def smoke_gateway(audio_path: Path) -> None:
    try:
        import websockets
    except ImportError as exc:
        raise AssertionError("websockets is required for gateway smoke") from exc

    _, audio_metadata = wav_metadata(audio_path)
    uri = f"ws://127.0.0.1:{os.environ['PIXEL_SOUL_GATEWAY_PORT']}"
    async with websockets.connect(uri, ping_interval=None) as ws:
        await ws.send(
            json.dumps(
                {
                    "type": "connect",
                    "device_id": DEVICE_ID,
                    "trace_id": "local-smoke-connect",
                    "input_audio_config": {
                        "format": "wav",
                        "sample_rate": audio_metadata["sample_rate"],
                        "channels": audio_metadata["channels"],
                        "bits_per_sample": audio_metadata["bits_per_sample"],
                    },
                    "output_audio_config": {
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
        await expect_json(ws, "connect_ack", timeout_s=10.0)

        await ws.send(
            json.dumps(
                {
                    "type": "hello",
                    "session_id": SESSION_ID,
                    "cold_start_warmup": False,
                    "trace_id": "local-smoke-hello",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        await wait_json_until(ws, "hello_ack", timeout_s=10.0)

        await ws.send(json.dumps(audio_metadata, ensure_ascii=False, separators=(",", ":")))
        await ws.send(audio_path.read_bytes())
        chunk = await wait_json_until(ws, "audio_chunk", timeout_s=180.0)
        pcm = await asyncio.wait_for(ws.recv(), timeout=30.0)
        if not isinstance(pcm, bytes) or not pcm:
            raise AssertionError("gateway smoke did not return audio binary after audio_chunk")
        if not str(chunk.get("text") or "").strip():
            raise AssertionError(f"gateway smoke returned empty chunk text: {chunk}")
        log(f"gateway smoke ok: text={chunk.get('text')!r} pcm_bytes={len(pcm)}")

        await ws.send(json.dumps({"type": "end", "session_id": SESSION_ID, "trace_id": "local-smoke-end"}, separators=(",", ":")))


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
        if payload.get("type") == expected_type:
            return payload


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
