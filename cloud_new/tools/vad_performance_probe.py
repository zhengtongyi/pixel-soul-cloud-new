from __future__ import annotations

import argparse
import asyncio
import audioop
import csv
import json
import math
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

from cloud_new.audio.endpoint_detector import AudioEndpointDecision, SileroAudioEndpointDetector
from cloud_new.audio.input_enhancer import BypassInputAudioEnhancer, FfmpegInputAudioEnhancer, InputEnhancerConfig


SAMPLE_RATE = 16000
CHANNELS = 1
BITS_PER_SAMPLE = 16
FRAME_MS = 32
STREAM_CHUNK_MS = 100
FRAME_BYTES = SAMPLE_RATE * CHANNELS * (BITS_PER_SAMPLE // 8) * FRAME_MS // 1000
STREAM_CHUNK_BYTES = SAMPLE_RATE * CHANNELS * (BITS_PER_SAMPLE // 8) * STREAM_CHUNK_MS // 1000


@dataclass(frozen=True)
class Segment:
    label: str
    pcm: bytes
    expected_speech: bool


@dataclass(frozen=True)
class Scenario:
    name: str
    segments: list[Segment]
    expected_endpoints: int

    @property
    def pcm(self) -> bytes:
        return b"".join(segment.pcm for segment in self.segments)

    @property
    def duration_ms(self) -> int:
        return bytes_to_ms(len(self.pcm))


@dataclass
class RunResult:
    scenario: str
    enhancer: str
    duration_ms: int
    processed_duration_ms: int
    elapsed_ms: int
    realtime_factor: float
    speech_ms: int
    noise_speech_ms: int
    endpoint_count: int
    first_speech_ms: int | None
    first_endpoint_ms: int | None
    raw_rms_dbfs: float
    processed_rms_dbfs: float
    avg_gain_db: float
    max_processed_peak_dbfs: float
    clip_count: int
    bypass_reasons: list[str]
    verdict: str
    notes: list[str]


def main() -> None:
    args = parse_args()
    out_dir = args.output_root / f"vad_probe_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_dir.mkdir(parents=True, exist_ok=True)
    result = asyncio.run(run_probe(args, out_dir))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"VAD probe artifacts: {out_dir}")


async def run_probe(args: argparse.Namespace, out_dir: Path) -> dict[str, object]:
    scenarios = build_scenarios(args.input_dir)
    rows: list[RunResult] = []
    for scenario in scenarios:
        write_wav(out_dir / f"{scenario.name}_input.wav", scenario.pcm)
        for enhancer in ("off", "ffmpeg"):
            rows.append(await run_scenario(scenario, enhancer=enhancer, args=args, out_dir=out_dir))

    write_summary_json(out_dir / "summary.json", rows)
    write_summary_csv(out_dir / "summary.csv", rows)
    write_report(out_dir / "report.md", rows, args, out_dir)
    return {
        "output_dir": str(out_dir),
        "case_count": len(rows),
        "pass_count": sum(1 for row in rows if row.verdict == "PASS"),
        "warn_count": sum(1 for row in rows if row.verdict == "WARN"),
        "fail_count": sum(1 for row in rows if row.verdict == "FAIL"),
    }


async def run_scenario(
    scenario: Scenario,
    *,
    enhancer: str,
    args: argparse.Namespace,
    out_dir: Path,
) -> RunResult:
    detector = SileroAudioEndpointDetector(
        model_path=str(args.model_path),
        threshold=args.threshold,
        min_speech_ms=args.min_speech_ms,
        min_silence_ms=args.min_silence_ms,
        chunk_ms=args.vad_chunk_ms,
    )
    enhancer_client = create_enhancer(enhancer, args)
    processed = bytearray()
    events_path = out_dir / f"{scenario.name}_{enhancer}_events.jsonl"
    endpoint_count = 0
    speech_ms = 0
    noise_speech_ms = 0
    first_speech_ms: int | None = None
    first_endpoint_ms: int | None = None
    processed_cursor_ms = 0
    raw_rms_values: list[float] = []
    processed_rms_values: list[float] = []
    gain_values: list[float] = []
    processed_peak_values: list[float] = []
    clip_count = 0
    bypass_reasons: set[str] = set()
    started = time.perf_counter()

    try:
        with events_path.open("w", encoding="utf-8") as events_file:
            for chunk in chunked(scenario.pcm, STREAM_CHUNK_BYTES):
                result = await enhancer_client.accept_audio(chunk)
                metrics = result.metrics
                raw_rms_values.append(metrics.raw_rms_dbfs)
                processed_rms_values.append(metrics.processed_rms_dbfs)
                gain_values.append(metrics.gain_db)
                processed_peak_values.append(metrics.processed_peak_dbfs)
                clip_count += metrics.clip_count
                if metrics.bypass_reason:
                    bypass_reasons.add(metrics.bypass_reason)
                if not result.pcm:
                    continue
                processed.extend(result.pcm)
                for frame in chunked(result.pcm, FRAME_BYTES):
                    if len(frame) < FRAME_BYTES:
                        continue
                    decision = detector.accept_audio(frame)
                    label = label_at(scenario, processed_cursor_ms)
                    if decision.is_speech:
                        speech_ms += args.vad_chunk_ms
                        if not label.startswith("speech"):
                            noise_speech_ms += args.vad_chunk_ms
                        if first_speech_ms is None:
                            first_speech_ms = processed_cursor_ms
                    if decision.endpoint:
                        endpoint_count += 1
                        if first_endpoint_ms is None:
                            first_endpoint_ms = processed_cursor_ms
                        detector.reset_for_next_utterance()
                    events_file.write(
                        json.dumps(
                            {
                                "t_ms": processed_cursor_ms,
                                "label": label,
                                "is_speech": decision.is_speech,
                                "endpoint": decision.endpoint,
                                "speech_ms": decision.speech_ms,
                                "silence_ms": decision.silence_ms,
                                "rms": decision.rms,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    processed_cursor_ms += args.vad_chunk_ms
    finally:
        detector.close()
        await enhancer_client.close()

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    processed_pcm = bytes(processed)
    write_wav(out_dir / f"{scenario.name}_{enhancer}_processed.wav", processed_pcm)
    notes = evaluate_notes(
        scenario=scenario,
        endpoint_count=endpoint_count,
        noise_speech_ms=noise_speech_ms,
        first_endpoint_ms=first_endpoint_ms,
    )
    verdict = "PASS" if not notes else ("WARN" if endpoint_count >= scenario.expected_endpoints else "FAIL")
    return RunResult(
        scenario=scenario.name,
        enhancer=enhancer,
        duration_ms=scenario.duration_ms,
        processed_duration_ms=bytes_to_ms(len(processed_pcm)),
        elapsed_ms=elapsed_ms,
        realtime_factor=round(scenario.duration_ms / max(1, elapsed_ms), 2),
        speech_ms=speech_ms,
        noise_speech_ms=noise_speech_ms,
        endpoint_count=endpoint_count,
        first_speech_ms=first_speech_ms,
        first_endpoint_ms=first_endpoint_ms,
        raw_rms_dbfs=round(avg(raw_rms_values), 2),
        processed_rms_dbfs=round(avg(processed_rms_values), 2),
        avg_gain_db=round(avg(gain_values), 2),
        max_processed_peak_dbfs=round(max(processed_peak_values or [-120.0]), 2),
        clip_count=clip_count,
        bypass_reasons=sorted(bypass_reasons),
        verdict=verdict,
        notes=notes,
    )


def create_enhancer(enhancer: str, args: argparse.Namespace) -> BypassInputAudioEnhancer | FfmpegInputAudioEnhancer:
    if enhancer == "off":
        return BypassInputAudioEnhancer(reason="disabled")
    return FfmpegInputAudioEnhancer(
        InputEnhancerConfig(
            provider="ffmpeg",
            sample_rate=SAMPLE_RATE,
            channels=CHANNELS,
            bits_per_sample=BITS_PER_SAMPLE,
            filter_chain=args.enhancer_filter,
            enable_afftdn=args.enable_afftdn,
            min_buffer_ms=args.enhancer_min_buffer_ms,
            read_timeout_s=args.enhancer_read_timeout_s,
        )
    )


def build_scenarios(input_dir: Path) -> list[Scenario]:
    brownian = read_pcm(input_dir / "audio_brownian_noise.pcm")
    keyboard = read_pcm(input_dir / "audio_noise_keyboard.pcm")
    t3 = read_pcm(input_dir / "audio_t3.pcm")
    weather1 = read_pcm(input_dir / "audio_weather1.pcm")
    long_story = read_pcm(input_dir / "audio_long_story.pcm")
    return [
        Scenario(
            name="silence_10s",
            segments=[Segment("silence", silence_ms(10_000), expected_speech=False)],
            expected_endpoints=0,
        ),
        Scenario(
            name="brownian_noise_20s",
            segments=[Segment("brownian_noise", take_ms(brownian, 20_000), expected_speech=False)],
            expected_endpoints=0,
        ),
        Scenario(
            name="keyboard_noise_5s",
            segments=[Segment("keyboard_noise", take_ms(keyboard, 5_000), expected_speech=False)],
            expected_endpoints=0,
        ),
        Scenario(
            name="single_dialog_with_noise_tail",
            segments=[
                Segment("silence", silence_ms(1_000), expected_speech=False),
                Segment("brownian_noise", take_ms(brownian, 1_500), expected_speech=False),
                Segment("speech_audio_t3", t3, expected_speech=True),
                Segment("brownian_noise", take_ms(brownian, 2_000, offset_ms=1_500), expected_speech=False),
                Segment("silence", silence_ms(1_500), expected_speech=False),
            ],
            expected_endpoints=1,
        ),
        Scenario(
            name="multi_turn_dialog",
            segments=[
                Segment("silence", silence_ms(1_000), expected_speech=False),
                Segment("speech_audio_t3", t3, expected_speech=True),
                Segment("brownian_noise", take_ms(brownian, 1_500, offset_ms=3_500), expected_speech=False),
                Segment("speech_weather1", weather1, expected_speech=True),
                Segment("silence", silence_ms(3_000), expected_speech=False),
            ],
            expected_endpoints=2,
        ),
        Scenario(
            name="long_dialog_with_tail_silence",
            segments=[
                Segment("silence", silence_ms(1_000), expected_speech=False),
                Segment("speech_long_story", long_story, expected_speech=True),
                Segment("silence", silence_ms(2_000), expected_speech=False),
            ],
            expected_endpoints=1,
        ),
    ]


def evaluate_notes(
    *,
    scenario: Scenario,
    endpoint_count: int,
    noise_speech_ms: int,
    first_endpoint_ms: int | None,
) -> list[str]:
    notes: list[str] = []
    if scenario.expected_endpoints == 0:
        if endpoint_count != 0:
            notes.append(f"noise/silence scenario produced endpoints={endpoint_count}")
        if noise_speech_ms > 500:
            notes.append(f"noise/silence speech_ms={noise_speech_ms} exceeds 500ms")
        return notes
    if endpoint_count < scenario.expected_endpoints:
        notes.append(f"expected endpoints>={scenario.expected_endpoints}, got {endpoint_count}")
    if noise_speech_ms > 1500:
        notes.append(f"non-speech segments counted as speech for {noise_speech_ms}ms")
    speech_end = first_speech_segment_end_ms(scenario)
    if first_endpoint_ms is not None and first_endpoint_ms < speech_end:
        notes.append(f"first endpoint {first_endpoint_ms}ms happened before first speech segment ended {speech_end}ms")
    return notes


def first_speech_segment_end_ms(scenario: Scenario) -> int:
    cursor = 0
    for segment in scenario.segments:
        cursor += bytes_to_ms(len(segment.pcm))
        if segment.expected_speech:
            return cursor
    return 0


def label_at(scenario: Scenario, t_ms: int) -> str:
    cursor = 0
    for segment in scenario.segments:
        end = cursor + bytes_to_ms(len(segment.pcm))
        if t_ms < end:
            return segment.label
        cursor = end
    return scenario.segments[-1].label


def read_pcm(path: Path) -> bytes:
    data = path.read_bytes()
    if len(data) % 2:
        data = data[:-1]
    return data


def silence_ms(duration_ms: int) -> bytes:
    return b"\x00\x00" * int(SAMPLE_RATE * duration_ms / 1000)


def take_ms(pcm: bytes, duration_ms: int, *, offset_ms: int = 0) -> bytes:
    start = ms_to_bytes(offset_ms)
    length = ms_to_bytes(duration_ms)
    if start >= len(pcm):
        start = 0
    out = pcm[start : start + length]
    if len(out) < length:
        out += pcm[: length - len(out)]
    return out


def ms_to_bytes(duration_ms: int) -> int:
    value = int(SAMPLE_RATE * CHANNELS * (BITS_PER_SAMPLE // 8) * duration_ms / 1000)
    return value - (value % 2)


def bytes_to_ms(byte_len: int) -> int:
    return int(byte_len * 1000 / (SAMPLE_RATE * CHANNELS * (BITS_PER_SAMPLE // 8)))


def chunked(data: bytes, size: int) -> Iterable[bytes]:
    for offset in range(0, len(data), size):
        yield data[offset : offset + size]


def avg(values: list[float]) -> float:
    values = [value for value in values if math.isfinite(value)]
    return sum(values) / len(values) if values else -120.0


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(BITS_PER_SAMPLE // 8)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)


def write_summary_json(path: Path, rows: list[RunResult]) -> None:
    path.write_text(json.dumps([row.__dict__ for row in rows], ensure_ascii=False, indent=2), encoding="utf-8")


def write_summary_csv(path: Path, rows: list[RunResult]) -> None:
    fieldnames = list(RunResult.__dataclass_fields__.keys())
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            payload = row.__dict__.copy()
            payload["bypass_reasons"] = ",".join(row.bypass_reasons)
            payload["notes"] = "; ".join(row.notes)
            writer.writerow(payload)


def write_report(path: Path, rows: list[RunResult], args: argparse.Namespace, out_dir: Path) -> None:
    lines = [
        "# VAD Performance Probe",
        "",
        f"- input_dir: `{args.input_dir}`",
        f"- model_path: `{args.model_path}`",
        f"- threshold: `{args.threshold}`",
        f"- min_speech_ms: `{args.min_speech_ms}`",
        f"- min_silence_ms: `{args.min_silence_ms}`",
        f"- enhancer_filter: `{args.enhancer_filter}`",
        f"- artifacts: `{out_dir}`",
        "",
        "| scenario | enhancer | verdict | endpoints | speech_ms | noise_speech_ms | first_speech_ms | first_endpoint_ms | raw_rms | processed_rms | gain_db | rt_factor | notes |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in rows:
        lines.append(
            "| {scenario} | {enhancer} | {verdict} | {endpoint_count} | {speech_ms} | {noise_speech_ms} | {first_speech_ms} | {first_endpoint_ms} | {raw_rms_dbfs} | {processed_rms_dbfs} | {avg_gain_db} | {realtime_factor} | {notes} |".format(
                **{
                    **row.__dict__,
                    "first_speech_ms": "" if row.first_speech_ms is None else row.first_speech_ms,
                    "first_endpoint_ms": "" if row.first_endpoint_ms is None else row.first_endpoint_ms,
                    "notes": "<br>".join(row.notes),
                }
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Probe Silero VAD behavior with and without input enhancer.")
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=Path(r"D:\Tools\ESP-IDF\projects\worktrees\.claude\device-audio-test\audio_test2_pcm16k"),
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path(r"D:\Tools\ESP-IDF\projects\worktrees\.claude\device-audio-test"),
    )
    parser.add_argument("--model-path", type=Path, default=Path("models/silero-vad-onnx/silero_vad.onnx"))
    parser.add_argument("--threshold", type=float, default=0.20)
    parser.add_argument("--min-speech-ms", type=int, default=100)
    parser.add_argument("--min-silence-ms", type=int, default=900)
    parser.add_argument("--vad-chunk-ms", type=int, default=FRAME_MS)
    parser.add_argument("--enhancer-min-buffer-ms", type=int, default=200)
    parser.add_argument("--enhancer-read-timeout-s", type=float, default=1.0)
    parser.add_argument(
        "--enhancer-filter",
        default="speechnorm=e=6.0:c=2.0:r=0.0005:f=0.0005:t=0.005,alimiter=limit=0.707:level=0",
    )
    parser.add_argument("--enable-afftdn", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    main()
