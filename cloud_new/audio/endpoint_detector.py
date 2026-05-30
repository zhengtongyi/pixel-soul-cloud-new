from __future__ import annotations

import audioop
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class AudioEndpointDecision:
    """服务端端点检测结果；只描述音频边界，不携带 ASR/业务意图。"""

    is_speech: bool = False
    endpoint: bool = False
    speech_ms: int = 0
    silence_ms: int = 0
    rms: int = 0


class AudioEndpointDetector(Protocol):
    def accept_audio(self, pcm: bytes) -> AudioEndpointDecision: ...

    def reset_for_next_utterance(self) -> None: ...

    def close(self) -> None: ...


class NoopAudioEndpointDetector:
    """Device-side VAD mode: cloud waits for upstream audio gap to finish ASR."""

    def accept_audio(self, pcm: bytes) -> AudioEndpointDecision:
        return AudioEndpointDecision()

    def reset_for_next_utterance(self) -> None:
        return

    def close(self) -> None:
        return


class RmsAudioEndpointDetector:
    """轻量 RMS 兜底 detector；真实部署优先用 Silero ONNX。"""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        bits_per_sample: int = 16,
        frame_ms: int = 32,
        rms_threshold: int = 80,
        min_speech_ms: int = 160,
        min_silence_ms: int = 900,
        prefix_ms: int = 320,
    ) -> None:
        if sample_rate <= 0 or channels != 1 or bits_per_sample != 16:
            raise ValueError("endpoint detector requires pcm_s16le mono audio")
        self.sample_rate = sample_rate
        self.channels = channels
        self.bits_per_sample = bits_per_sample
        self.frame_ms = frame_ms
        self.rms_threshold = rms_threshold
        self.min_speech_ms = min_speech_ms
        self.min_silence_ms = min_silence_ms
        self.prefix_ms = prefix_ms
        self._pending = bytearray()
        self._speech_ms = 0
        self._silence_ms = 0
        self._active = False
        self._frame_bytes = int(sample_rate * channels * (bits_per_sample // 8) * frame_ms / 1000)

    def accept_audio(self, pcm: bytes) -> AudioEndpointDecision:
        self._pending.extend(pcm)
        last = AudioEndpointDecision()
        while len(self._pending) >= self._frame_bytes:
            frame = bytes(self._pending[: self._frame_bytes])
            del self._pending[: self._frame_bytes]
            last = self._accept_frame(frame)
            if last.endpoint:
                break
        return last

    def reset_for_next_utterance(self) -> None:
        self._speech_ms = 0
        self._silence_ms = 0
        self._active = False

    def close(self) -> None:
        self._pending.clear()
        self.reset_for_next_utterance()

    def _accept_frame(self, frame: bytes) -> AudioEndpointDecision:
        rms = audioop.rms(frame, 2)
        is_speech = rms >= self.rms_threshold
        if is_speech:
            self._speech_ms += self.frame_ms
            self._silence_ms = 0
            if self._speech_ms >= self.min_speech_ms:
                self._active = True
        else:
            if self._active:
                self._silence_ms += self.frame_ms
            else:
                self._speech_ms = 0

        endpoint = self._active and self._silence_ms >= self.min_silence_ms
        return AudioEndpointDecision(
            is_speech=is_speech,
            endpoint=endpoint,
            speech_ms=self._speech_ms,
            silence_ms=self._silence_ms,
            rms=rms,
        )


def create_endpoint_detector(config: object) -> AudioEndpointDetector:
    audio_format = getattr(config, "format")
    if audio_format != "pcm_s16le":
        raise ValueError("endpoint detector requires pcm_s16le input")
    provider = os.environ.get("PIXEL_SOUL_VAD_PROVIDER", "off").strip().lower()
    if provider in {"off", "none", "disabled", "false", "0", "device", "device_side", "device-side"}:
        return NoopAudioEndpointDetector()
    if provider in {"silero", "silero_onnx", "silero-vad"}:
        return SileroAudioEndpointDetector(
            model_path=os.environ.get("PIXEL_SOUL_VAD_MODEL_PATH"),
            model_dir=os.environ.get("PIXEL_SOUL_VAD_MODEL_DIR"),
            sample_rate=int(getattr(config, "sample_rate")),
            channels=int(getattr(config, "channels")),
            bits_per_sample=int(getattr(config, "bits_per_sample")),
            threshold=float(os.environ.get("PIXEL_SOUL_VAD_THRESHOLD", "0.20")),
            min_speech_ms=int(os.environ.get("PIXEL_SOUL_VAD_MIN_SPEECH_MS", "100")),
            min_silence_ms=int(os.environ.get("PIXEL_SOUL_VAD_MIN_SILENCE_MS", "900")),
            chunk_ms=int(os.environ.get("PIXEL_SOUL_VAD_CHUNK_MS", "32")),
        )
    if provider not in {"rms", "simple", ""}:
        raise ValueError(f"unsupported endpoint detector provider: {provider}")
    return RmsAudioEndpointDetector(
        sample_rate=int(getattr(config, "sample_rate")),
        channels=int(getattr(config, "channels")),
        bits_per_sample=int(getattr(config, "bits_per_sample")),
        rms_threshold=int(os.environ.get("PIXEL_SOUL_VAD_RMS_THRESHOLD", "80")),
        min_speech_ms=int(os.environ.get("PIXEL_SOUL_VAD_MIN_SPEECH_MS", "160")),
        min_silence_ms=int(os.environ.get("PIXEL_SOUL_VAD_MIN_SILENCE_MS", "900")),
    )


class SileroAudioEndpointDetector:
    """Silero ONNX VAD detector；模型路径由环境变量提供，模型文件不进仓库。"""

    def __init__(
        self,
        *,
        model_path: str | None = None,
        model_dir: str | None = None,
        sample_rate: int = 16000,
        channels: int = 1,
        bits_per_sample: int = 16,
        threshold: float = 0.20,
        min_speech_ms: int = 100,
        min_silence_ms: int = 900,
        chunk_ms: int = 32,
    ) -> None:
        if sample_rate != 16000 or channels != 1 or bits_per_sample != 16:
            raise ValueError("Silero endpoint detector requires pcm_s16le / 16000Hz / mono / 16-bit input")
        try:
            import numpy as np
            import onnxruntime as ort
        except Exception as exc:
            raise RuntimeError("Silero endpoint detector requires numpy and onnxruntime") from exc

        self._np = np
        self.sample_rate = sample_rate
        self.threshold = threshold
        self.min_speech_ms = min_speech_ms
        self.min_silence_ms = min_silence_ms
        self.chunk_ms = chunk_ms
        self._pending = bytearray()
        self._speech_ms = 0
        self._silence_ms = 0
        self._active = False
        self._frame_bytes = int(sample_rate * 2 * chunk_ms / 1000)
        self._sr = np.array(sample_rate, dtype=np.int64)

        path = _resolve_silero_model_path(model_path=model_path, model_dir=model_dir)
        providers = _ort_providers(ort)
        self._session = ort.InferenceSession(str(path), providers=providers)
        self._inputs_meta = list(self._session.get_inputs())
        self._outputs_meta = list(self._session.get_outputs())
        self._input_names = [item.name for item in self._inputs_meta]
        self._output_names = [item.name for item in self._outputs_meta]
        self._uses_state = any(name.lower() == "state" for name in self._input_names)
        self._state = self._initial_state()
        self._h = np.zeros((2, 1, 64), dtype=np.float32)
        self._c = np.zeros((2, 1, 64), dtype=np.float32)
        self._context_size = 0 if self._uses_state else 64
        self._context = np.zeros((1, self._context_size), dtype=np.float32)

    def accept_audio(self, pcm: bytes) -> AudioEndpointDecision:
        self._pending.extend(pcm)
        last = AudioEndpointDecision()
        while len(self._pending) >= self._frame_bytes:
            frame = bytes(self._pending[: self._frame_bytes])
            del self._pending[: self._frame_bytes]
            last = self._accept_frame(frame)
            if last.endpoint:
                break
        return last

    def reset_for_next_utterance(self) -> None:
        self._speech_ms = 0
        self._silence_ms = 0
        self._active = False
        self._reset_model_state()

    def close(self) -> None:
        self._pending.clear()
        self.reset_for_next_utterance()

    def _accept_frame(self, frame: bytes) -> AudioEndpointDecision:
        prob = self._infer_prob(frame)
        is_speech = prob >= self.threshold
        if is_speech:
            self._speech_ms += self.chunk_ms
            self._silence_ms = 0
            if self._speech_ms >= self.min_speech_ms:
                self._active = True
        else:
            if self._active:
                self._silence_ms += self.chunk_ms
            else:
                self._speech_ms = 0

        return AudioEndpointDecision(
            is_speech=is_speech,
            endpoint=self._active and self._silence_ms >= self.min_silence_ms,
            speech_ms=self._speech_ms,
            silence_ms=self._silence_ms,
            rms=audioop.rms(frame, 2),
        )

    def _infer_prob(self, frame: bytes) -> float:
        np = self._np
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32).reshape(1, -1) / 32768.0
        if self._context_size > 0:
            x = np.concatenate([self._context, x], axis=1)
        outputs = self._session.run(None, self._inputs(x))
        prob = float(np.asarray(outputs[0]).reshape(-1)[0])
        self._update_model_state(outputs)
        if self._context_size > 0:
            self._context = x[:, -self._context_size :].astype(np.float32, copy=True)
        return prob

    def _inputs(self, x: object) -> dict[str, object]:
        inputs: dict[str, object] = {}
        for name in self._input_names:
            lname = name.lower()
            if lname in {"input", "x"}:
                inputs[name] = x
            elif lname in {"sr", "sample_rate"}:
                inputs[name] = self._sr
            elif lname == "state":
                inputs[name] = self._state
            elif lname == "h":
                inputs[name] = self._h
            elif lname == "c":
                inputs[name] = self._c
        return inputs or {"input": x, "sr": self._sr, "h": self._h, "c": self._c}

    def _reset_model_state(self) -> None:
        if self._state is not None:
            self._state.fill(0.0)
        self._h.fill(0.0)
        self._c.fill(0.0)
        self._context.fill(0.0)

    def _initial_state(self) -> object | None:
        if not self._uses_state:
            return None
        np = self._np
        state_meta = next(item for item in self._inputs_meta if item.name.lower() == "state")
        shape = getattr(state_meta, "shape", None) or [2, 1, 128]
        dims = [int(dim) if isinstance(dim, int) and dim > 0 else 1 for dim in shape]
        if len(dims) != 3:
            dims = [2, 1, 128]
        if dims[0] == 1:
            dims[0] = 2
        if dims[2] == 1:
            dims[2] = 128
        return np.zeros(tuple(dims), dtype=np.float32)

    def _update_model_state(self, outputs: list[object]) -> None:
        np = self._np
        if self._uses_state:
            for name, value in zip(self._output_names, outputs):
                if name.lower() in {"staten", "state", "state_out", "state_output"}:
                    self._state = np.asarray(value, dtype=np.float32)
                    return
            if len(outputs) > 1:
                self._state = np.asarray(outputs[1], dtype=np.float32)
            return
        if len(outputs) > 1:
            self._h = np.asarray(outputs[1], dtype=np.float32)
        if len(outputs) > 2:
            self._c = np.asarray(outputs[2], dtype=np.float32)


def _resolve_silero_model_path(*, model_path: str | None, model_dir: str | None) -> Path:
    if model_path:
        path = Path(model_path)
        if path.exists():
            return path
        raise FileNotFoundError(f"Silero VAD model not found: {path}")

    search_dir = Path(model_dir or "models/silero-vad-onnx")
    direct = search_dir / "silero_vad.onnx"
    if direct.exists():
        return direct
    candidates = sorted(search_dir.glob("*.onnx"))
    if len(candidates) == 1:
        return candidates[0]
    raise FileNotFoundError(f"Silero VAD ONNX model not found in {search_dir}")


def _ort_providers(ort: object) -> list[str]:
    available = set(ort.get_available_providers())
    if "CUDAExecutionProvider" in available:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]
