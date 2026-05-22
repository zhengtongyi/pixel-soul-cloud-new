from __future__ import annotations

import argparse
import json
from datetime import datetime
import wave
import time
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Mapping
from urllib.request import Request, urlopen


class StreamingProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class HttpAudioProbeRequest:
    provider: str
    endpoint: str
    request_params: Mapping[str, object]
    body: bytes
    headers: Mapping[str, str]
    return_format: str


@dataclass(frozen=True)
class HttpAudioProbeResult:
    provider: str
    endpoint: str
    request_params: Mapping[str, object]
    return_format: str
    status_code: int
    content_type: str
    chunk_count: int
    first_chunk_ms: int | None
    total_ms: int
    bytes_len: int
    audio_bytes: bytes


def build_gpt_sovits_v2_probe_request(
    *,
    endpoint: str,
    text: str,
    ref_audio_path: str,
    prompt_text: str,
    streaming_mode: int,
    media_type: str,
) -> HttpAudioProbeRequest:
    payload = {
        "text": text,
        "text_lang": "zh",
        "ref_audio_path": ref_audio_path,
        "prompt_lang": "zh",
        "prompt_text": prompt_text,
        "text_split_method": "cut5",
        "batch_size": 1,
        "media_type": media_type,
        "streaming_mode": streaming_mode,
        "parallel_infer": False,
        "min_chunk_length": 16,
        "overlap_length": 2,
    }
    return HttpAudioProbeRequest(
        provider="gpt_sovits_api_v2",
        endpoint=endpoint,
        request_params=payload,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        return_format=media_type,
    )


def probe_http_audio_stream(request_obj: HttpAudioProbeRequest, *, read_size: int = 65536) -> HttpAudioProbeResult:
    if read_size <= 0:
        raise ValueError("read_size must be positive")

    started_at = time.monotonic()
    request = Request(
        request_obj.endpoint,
        data=request_obj.body,
        headers=dict(request_obj.headers),
        method="POST",
    )
    chunks: list[bytes] = []
    first_chunk_ms: int | None = None

    with urlopen(request) as response:
        while True:
            # read1() 更容易观察到服务端 flush 出来的 HTTP chunk，避免误把整段 read 当成首包。
            chunk = response.read1(read_size) if hasattr(response, "read1") else response.read(read_size)
            if not chunk:
                break
            if first_chunk_ms is None:
                first_chunk_ms = _elapsed_ms(started_at)
            chunks.append(chunk)
        status_code = int(response.status)
        content_type = response.headers.get_content_type()

    audio_bytes = b"".join(chunks)
    if not audio_bytes:
        raise StreamingProbeError(f"{request_obj.provider} returned empty audio stream")

    return HttpAudioProbeResult(
        provider=request_obj.provider,
        endpoint=request_obj.endpoint,
        request_params=request_obj.request_params,
        return_format=request_obj.return_format,
        status_code=status_code,
        content_type=content_type,
        chunk_count=len(chunks),
        first_chunk_ms=first_chunk_ms,
        total_ms=_elapsed_ms(started_at),
        bytes_len=len(audio_bytes),
        audio_bytes=audio_bytes,
    )


def audio_format_summary(audio_bytes: bytes, return_format: str) -> dict[str, object]:
    if return_format == "wav":
        with wave.open(BytesIO(audio_bytes), "rb") as wav:
            return {
                "format": "wav",
                "sample_rate": wav.getframerate(),
                "channels": wav.getnchannels(),
                "bits_per_sample": wav.getsampwidth() * 8,
            }

    if return_format == "raw":
        return {
            "format": "raw",
            "sample_rate": None,
            "channels": None,
            "bits_per_sample": 16,
        }

    return {
        "format": return_format,
        "sample_rate": None,
        "channels": None,
        "bits_per_sample": None,
    }


def write_probe_record(result: HttpAudioProbeResult, run_dir: Path, *, case_id: str) -> Path:
    artifacts_dir = run_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    suffix = "wav" if result.return_format == "wav" else result.return_format
    artifact_rel = f"artifacts/{case_id}.{suffix}"
    (run_dir / artifact_rel).write_bytes(result.audio_bytes)

    payload = {
        "case_id": case_id,
        "provider": result.provider,
        "endpoint": result.endpoint,
        "request_params": result.request_params,
        "return_format": result.return_format,
        "status_code": result.status_code,
        "content_type": result.content_type,
        "chunk_count": result.chunk_count,
        "first_chunk_ms": result.first_chunk_ms,
        "total_ms": result.total_ms,
        "bytes_len": result.bytes_len,
        "audio_format": audio_format_summary(result.audio_bytes, result.return_format),
        "audio_artifact": artifact_rel,
    }
    case_path = run_dir / f"{case_id}.json"
    case_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return case_path


def main() -> None:
    args = _parse_args()
    run_dir = args.record_dir / datetime.now().strftime("tts_streaming_%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)

    cases = _build_probe_cases(args)
    summaries = []
    for case_id, request_obj in cases:
        try:
            result = probe_http_audio_stream(request_obj, read_size=args.read_size)
            case_path = write_probe_record(result, run_dir, case_id=case_id)
            summaries.append(
                {
                    "case_id": case_id,
                    "result": "passed",
                    "provider": result.provider,
                    "chunk_count": result.chunk_count,
                    "first_chunk_ms": result.first_chunk_ms,
                    "total_ms": result.total_ms,
                    "bytes_len": result.bytes_len,
                    "case_file": case_path.name,
                }
            )
            print(
                f"PASS {case_id} provider={result.provider} chunks={result.chunk_count} "
                f"first={result.first_chunk_ms}ms total={result.total_ms}ms bytes={result.bytes_len}"
            )
        except Exception as exc:  # pragma: no cover - real provider smoke boundary
            summaries.append({"case_id": case_id, "result": "failed", "error": str(exc)})
            print(f"FAIL {case_id}: {exc}")

    summary = {
        "run_dir": str(run_dir),
        "input_texts": {"short": args.short_text, "long": args.long_text},
        "cases": summaries,
        "result": "passed" if all(item["result"] == "passed" for item in summaries) else "failed",
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if summary["result"] != "passed":
        raise SystemExit(1)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Probe real TTS provider HTTP streaming behavior.")
    parser.add_argument(
        "--provider",
        choices=("gpt-sovits-v2",),
        required=True,
    )
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--prompt-wav", type=Path, default=Path("cloud_new/clients/tts_client/voice/voice0_template.wav"))
    parser.add_argument("--prompt-text", default="你好，小智，咋们明天去哪里玩啊")
    parser.add_argument("--short-text", default="你好，我是像素魂。")
    parser.add_argument(
        "--long-text",
        default="今天天气不错，我们可以先看看网络状态，再聊聊你想做的事情，我会尽量用简短自然的话回答你。",
    )
    parser.add_argument("--streaming-modes", default="0,1,2,3")
    parser.add_argument("--media-types", default="raw,wav")
    parser.add_argument("--read-size", type=int, default=65536)
    parser.add_argument("--record-dir", type=Path, default=Path("cloud_new/tests/record/v0.6/tts_streaming_provider"))
    return parser.parse_args()


def _build_probe_cases(args: argparse.Namespace) -> list[tuple[str, HttpAudioProbeRequest]]:
    texts = [("short", args.short_text), ("long", args.long_text)]
    cases: list[tuple[str, HttpAudioProbeRequest]] = []

    if args.provider == "gpt-sovits-v2":
        for mode in _csv_ints(args.streaming_modes):
            for media_type in _csv_strings(args.media_types):
                for text_id, text in texts:
                    case_id = f"gpt_sovits_v2_m{mode}_{media_type}_{text_id}"
                    cases.append(
                        (
                            case_id,
                            build_gpt_sovits_v2_probe_request(
                                endpoint=args.endpoint,
                                text=text,
                                ref_audio_path=str(args.prompt_wav),
                                prompt_text=args.prompt_text,
                                streaming_mode=mode,
                                media_type=media_type,
                            ),
                        )
                    )
        return cases

    return cases


def _csv_strings(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _csv_ints(value: str) -> list[int]:
    return [int(part) for part in _csv_strings(value)]


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


if __name__ == "__main__":
    main()
