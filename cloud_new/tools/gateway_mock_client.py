from __future__ import annotations

import argparse
import asyncio
import array
import json
import math
import sys
import time
import wave
from pathlib import Path
from typing import Any

import websockets


DEFAULT_URI = "ws://127.0.0.1:8770"
DEFAULT_INPUT_WAV = Path(
    r"D:\Tools\ESP-IDF\projects\pixel-soul-manga-esp32\cloud_new\tests\wav\audio_test2\audio_t3.wav"
)
DEFAULT_TAIL_NOISE_WAV = Path(
    r"D:\Tools\ESP-IDF\projects\pixel-soul-manga-esp32\cloud_new\tests\wav\audio_test2\audio_brownian_noise.wav"
)


def main() -> None:
    args = _parse_args()
    result = asyncio.run(run_once(args))
    print(json.dumps(result, ensure_ascii=False, indent=2))


async def run_once(args: argparse.Namespace) -> dict[str, Any]:
    input_wav = Path(args.wav)
    pcm, input_info = _read_pcm_wav(input_wav)
    output_path = Path(args.out) if args.out else _default_output_path(input_wav)
    record_path = Path(args.record) if args.record else output_path.with_suffix(".json")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.parent.mkdir(parents=True, exist_ok=True)

    output_pcm = bytearray()
    events: list[dict[str, Any]] = []
    output_texts: list[dict[str, Any]] = []
    started = time.monotonic()
    session_id: str | None = None
    output_info = {
        "sample_rate": int(args.output_sample_rate),
        "channels": 1,
        "bits_per_sample": 16,
    }

    async with websockets.connect(args.uri, ping_interval=None, max_size=None) as ws:
        await _send_json(ws, _session_start_payload(args, input_info, output_info))
        ack = await _recv_json(ws, timeout_s=args.recv_timeout_s)
        events.append(_event("json", started, payload=ack))
        if ack.get("type") != "session_start_ack":
            raise RuntimeError(f"expected session_start_ack, got {ack}")
        session_id = str(ack["session_id"])
        output_info = _output_info_from_ack(ack, output_info)
        if args.wake_start:
            wake_payload = {
                "type": "wake_start",
                "session_id": session_id,
                "cold_start_warmup": bool(args.cold_start_warmup),
            }
            await _send_json(ws, wake_payload)
            events.append(_event("wake_start", started, payload=wake_payload))

        receiver = asyncio.create_task(_receive_output(ws, output_pcm, output_texts, events, started, args.recv_timeout_s))
        await _send_pcm_frames(ws, pcm, input_info, args.frame_ms, realtime=args.realtime)
        tail_noise_ms = _tail_noise_duration_ms(args)
        tail_noise_bytes = 0
        if tail_noise_ms > 0:
            tail_noise = _tail_noise_pcm(
                Path(args.tail_noise_wav),
                input_info,
                tail_noise_ms,
                target_rms_dbfs=args.tail_noise_rms_dbfs,
            )
            tail_noise_bytes = len(tail_noise)
            await _send_pcm_frames(ws, tail_noise, input_info, args.frame_ms, realtime=args.realtime)
        events.append(
            _event(
                "input_done",
                started,
                bytes=len(pcm),
                tail_noise_ms=tail_noise_ms,
                tail_noise_wav=str(Path(args.tail_noise_wav)),
                tail_noise_bytes=tail_noise_bytes,
            )
        )

        receive_result = await receiver
        if receive_result.get("turn_done") and session_id:
            await _send_json(ws, {"type": "session_close", "session_id": session_id, "reason": "client_request"})

    if output_pcm:
        _write_pcm_wav(output_path, bytes(output_pcm), output_info)

    result = {
        "uri": args.uri,
        "client_id": args.client_id,
        "input_wav": str(input_wav),
        "input": input_info,
        "output_wav": str(output_path) if output_pcm else None,
        "record": str(record_path),
        "output": {
            **output_info,
            "bytes": len(output_pcm),
            "duration_ms": _duration_ms(len(output_pcm), output_info),
        },
        "output_texts": output_texts,
        "events": events,
        "receive_result": receive_result,
        "tail_noise": {
            "wav": str(Path(args.tail_noise_wav)),
            "duration_ms": _tail_noise_duration_ms(args),
            "target_rms_dbfs": args.tail_noise_rms_dbfs,
        },
    }
    record_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if not output_pcm:
        raise RuntimeError(f"gateway returned no output PCM; record={record_path}")
    return result


async def _receive_output(
    ws: Any,
    output_pcm: bytearray,
    output_texts: list[dict[str, Any]],
    events: list[dict[str, Any]],
    started: float,
    timeout_s: float,
) -> dict[str, Any]:
    turn_done = False
    session_close: dict[str, Any] | None = None
    while True:
        try:
            frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
        except asyncio.TimeoutError:
            return {"turn_done": turn_done, "timeout": True, "session_close": session_close}

        if isinstance(frame, bytes):
            output_pcm.extend(frame)
            events.append(_event("binary_pcm", started, bytes=len(frame)))
            continue

        payload = json.loads(frame)
        events.append(_event("json", started, payload=payload))
        msg_type = payload.get("type")
        if msg_type == "output_text":
            output_texts.append(
                {
                    "chunk_index": payload.get("chunk_index"),
                    "turn_id": payload.get("turn_id"),
                    "text": payload.get("text"),
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                }
            )
        elif msg_type == "turn_done":
            turn_done = True
            return {"turn_done": True, "timeout": False, "session_close": session_close}
        elif msg_type == "session_close":
            session_close = payload
            return {"turn_done": turn_done, "timeout": False, "session_close": session_close}
        elif msg_type == "error":
            return {"turn_done": turn_done, "timeout": False, "error": payload, "session_close": session_close}


async def _send_pcm_frames(ws: Any, pcm: bytes, input_info: dict[str, int], frame_ms: int, *, realtime: bool) -> None:
    frame_bytes = _bytes_for_ms(input_info, frame_ms)
    for offset in range(0, len(pcm), frame_bytes):
        await ws.send(pcm[offset : offset + frame_bytes])
        if realtime:
            await asyncio.sleep(frame_ms / 1000)


async def _send_json(ws: Any, payload: dict[str, Any]) -> None:
    await ws.send(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


async def _recv_json(ws: Any, *, timeout_s: float) -> dict[str, Any]:
    frame = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
    if not isinstance(frame, str):
        raise RuntimeError(f"expected JSON text frame, got {type(frame).__name__}")
    return json.loads(frame)


def _session_start_payload(
    args: argparse.Namespace,
    input_info: dict[str, int],
    output_info: dict[str, int],
) -> dict[str, Any]:
    return {
        "type": "session_start",
        "protocol_version": "ai-session-ws/1",
        "client_id": args.client_id,
        "input_media_config": {
            "media_type": "audio",
            "format": "pcm_s16le",
            "sample_rate": input_info["sample_rate"],
            "channels": input_info["channels"],
            "bits_per_sample": input_info["bits_per_sample"],
            "frame_duration_ms": args.frame_ms,
        },
        "output_media_config": {
            "media_type": "audio",
            "format": "pcm_s16le",
            "sample_rate": output_info["sample_rate"],
            "channels": output_info["channels"],
            "bits_per_sample": output_info["bits_per_sample"],
            "gain_db": 0,
        },
    }


def _read_pcm_wav(path: Path) -> tuple[bytes, dict[str, int]]:
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        sample_rate = wav.getframerate()
        sample_width = wav.getsampwidth()
        frames = wav.getnframes()
        pcm = wav.readframes(frames)
    if channels != 1 or sample_width != 2:
        raise ValueError(f"input wav must be pcm_s16le mono, got channels={channels}, sample_width={sample_width}")
    return pcm, {
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": sample_width * 8,
        "bytes": len(pcm),
        "duration_ms": int(frames * 1000 / sample_rate),
    }


def _write_pcm_wav(path: Path, pcm: bytes, info: dict[str, int]) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(info["channels"])
        wav.setsampwidth(info["bits_per_sample"] // 8)
        wav.setframerate(info["sample_rate"])
        wav.writeframes(pcm)


def _output_info_from_ack(ack: dict[str, Any], fallback: dict[str, int]) -> dict[str, int]:
    payload = ack.get("output_media_config")
    if not isinstance(payload, dict):
        return fallback
    return {
        "sample_rate": int(payload.get("sample_rate") or fallback["sample_rate"]),
        "channels": int(payload.get("channels") or fallback["channels"]),
        "bits_per_sample": int(payload.get("bits_per_sample") or fallback["bits_per_sample"]),
    }


def _tail_noise_duration_ms(args: argparse.Namespace) -> int:
    if args.tail_silence_ms is not None:
        return int(args.tail_silence_ms)
    return int(args.tail_noise_ms)


def _tail_noise_pcm(
    noise_wav: Path,
    input_info: dict[str, int],
    duration_ms: int,
    *,
    target_rms_dbfs: float | None = -55.0,
) -> bytes:
    if duration_ms <= 0:
        return b""
    noise_pcm, noise_info = _read_pcm_wav_any_channels(noise_wav)
    samples = _mono_samples(noise_pcm, noise_info)
    if not samples:
        raise ValueError(f"tail noise wav has no samples: {noise_wav}")
    samples = _resample_nearest(samples, noise_info["sample_rate"], input_info["sample_rate"])
    samples = _scale_to_rms(samples, target_rms_dbfs)
    frames_needed = max(1, int(input_info["sample_rate"] * duration_ms / 1000))
    out = array.array("h")
    while len(out) < frames_needed:
        remaining = frames_needed - len(out)
        out.extend(samples[:remaining])
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def _read_pcm_wav_any_channels(path: Path) -> tuple[bytes, dict[str, int]]:
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        sample_rate = wav.getframerate()
        sample_width = wav.getsampwidth()
        frames = wav.getnframes()
        pcm = wav.readframes(frames)
    if sample_width != 2:
        raise ValueError(f"tail noise wav must be pcm_s16le, got sample_width={sample_width}: {path}")
    return pcm, {
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": sample_width * 8,
        "bytes": len(pcm),
        "duration_ms": int(frames * 1000 / sample_rate),
    }


def _mono_samples(pcm: bytes, info: dict[str, int]) -> array.array:
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    channels = int(info["channels"])
    if channels == 1:
        return samples
    mono = array.array("h")
    for offset in range(0, len(samples) - channels + 1, channels):
        mono.append(int(sum(samples[offset : offset + channels]) / channels))
    return mono


def _resample_nearest(samples: array.array, source_rate: int, target_rate: int) -> array.array:
    if source_rate == target_rate:
        return samples
    if source_rate <= 0 or target_rate <= 0:
        raise ValueError(f"invalid sample rate source={source_rate}, target={target_rate}")
    output_len = max(1, int(len(samples) * target_rate / source_rate))
    ratio = source_rate / target_rate
    resampled = array.array("h")
    for index in range(output_len):
        resampled.append(samples[min(len(samples) - 1, int(index * ratio))])
    return resampled


def _scale_to_rms(samples: array.array, target_rms_dbfs: float | None) -> array.array:
    if target_rms_dbfs is None:
        return samples
    if not samples:
        return samples
    square_sum = sum(sample * sample for sample in samples)
    rms = math.sqrt(square_sum / len(samples))
    if rms <= 0:
        return samples
    target_rms = 32767.0 * (10 ** (target_rms_dbfs / 20.0))
    gain = target_rms / rms
    scaled = array.array("h")
    for sample in samples:
        value = int(round(sample * gain))
        scaled.append(max(-32768, min(32767, value)))
    return scaled


def _bytes_for_ms(info: dict[str, int], duration_ms: int) -> int:
    frame_bytes = info["channels"] * (info["bits_per_sample"] // 8)
    size = int(info["sample_rate"] * frame_bytes * duration_ms / 1000)
    return max(frame_bytes, size - (size % frame_bytes))


def _duration_ms(bytes_len: int, info: dict[str, int]) -> int:
    frame_bytes = info["channels"] * (info["bits_per_sample"] // 8)
    return int(bytes_len * 1000 / max(1, info["sample_rate"] * frame_bytes))


def _default_output_path(input_wav: Path) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return Path("cloud_new/tests/_artifacts") / f"gateway_mock_{input_wav.stem}_{stamp}.wav"


def _event(event: str, started: float, **kwargs: Any) -> dict[str, Any]:
    return {"event": event, "elapsed_ms": int((time.monotonic() - started) * 1000), **kwargs}


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Send one WAV to ai-session-ws/1 gateway and save returned PCM as WAV.")
    parser.add_argument("--uri", default=DEFAULT_URI)
    parser.add_argument("--wav", default=str(DEFAULT_INPUT_WAV))
    parser.add_argument("--out", default=None)
    parser.add_argument("--record", default=None)
    parser.add_argument("--client-id", default="mock_client_wav_once")
    parser.add_argument("--frame-ms", type=int, default=20)
    parser.add_argument("--tail-noise-ms", type=int, default=1200)
    parser.add_argument("--tail-noise-wav", default=str(DEFAULT_TAIL_NOISE_WAV))
    parser.add_argument("--tail-noise-rms-dbfs", type=float, default=-55.0)
    parser.add_argument("--tail-silence-ms", type=int, default=None, help="Deprecated alias for --tail-noise-ms.")
    parser.add_argument("--recv-timeout-s", type=float, default=240.0)
    parser.add_argument("--output-sample-rate", type=int, default=16000)
    parser.add_argument("--no-wake-start", action="store_false", dest="wake_start")
    parser.add_argument("--cold-start-warmup", action="store_true")
    parser.add_argument("--no-realtime", action="store_false", dest="realtime")
    parser.set_defaults(wake_start=True, realtime=True)
    return parser.parse_args()


if __name__ == "__main__":
    main()
