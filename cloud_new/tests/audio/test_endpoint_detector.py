from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from cloud_new.audio.endpoint_detector import (
    NoopAudioEndpointDetector,
    RmsAudioEndpointDetector,
    SileroAudioEndpointDetector,
    create_endpoint_detector,
)


class NoopAudioEndpointDetectorTests(unittest.TestCase):
    def test_never_marks_endpoint(self) -> None:
        detector = NoopAudioEndpointDetector()

        first = detector.accept_audio(loud_frame() * 10)
        detector.reset_for_next_utterance()
        second = detector.accept_audio(silent_frame() * 10)

        self.assertFalse(first.is_speech)
        self.assertFalse(first.endpoint)
        self.assertFalse(second.is_speech)
        self.assertFalse(second.endpoint)

    def test_factory_defaults_to_device_side_vad_only(self) -> None:
        config = SimpleNamespace(format="pcm_s16le", sample_rate=16000, channels=1, bits_per_sample=16)

        with patch.dict("os.environ", {}, clear=True):
            detector = create_endpoint_detector(config)

        self.assertIsInstance(detector, NoopAudioEndpointDetector)


class RmsAudioEndpointDetectorTests(unittest.TestCase):
    def test_speech_then_enough_silence_marks_endpoint(self) -> None:
        detector = RmsAudioEndpointDetector(
            frame_ms=32,
            rms_threshold=80,
            min_speech_ms=64,
            min_silence_ms=96,
        )

        self.assertFalse(detector.accept_audio(loud_frame() * 2).endpoint)
        self.assertFalse(detector.accept_audio(silent_frame() * 2).endpoint)
        decision = detector.accept_audio(silent_frame())

        self.assertTrue(decision.endpoint)
        self.assertGreaterEqual(decision.silence_ms, 96)

    def test_short_silence_does_not_mark_endpoint(self) -> None:
        detector = RmsAudioEndpointDetector(
            frame_ms=32,
            rms_threshold=80,
            min_speech_ms=64,
            min_silence_ms=128,
        )

        detector.accept_audio(loud_frame() * 2)
        decision = detector.accept_audio(silent_frame() * 3)

        self.assertFalse(decision.endpoint)
        self.assertEqual(decision.silence_ms, 96)

    def test_short_gap_inside_utterance_does_not_split_turn(self) -> None:
        detector = RmsAudioEndpointDetector(
            frame_ms=32,
            rms_threshold=80,
            min_speech_ms=64,
            min_silence_ms=128,
        )

        detector.accept_audio(loud_frame() * 2)
        gap = detector.accept_audio(silent_frame() * 3)
        resumed = detector.accept_audio(loud_frame())
        ended = detector.accept_audio(silent_frame() * 4)

        self.assertFalse(gap.endpoint)
        self.assertFalse(resumed.endpoint)
        self.assertEqual(resumed.silence_ms, 0)
        self.assertTrue(ended.endpoint)

    def test_pure_silence_does_not_mark_endpoint(self) -> None:
        detector = RmsAudioEndpointDetector(
            frame_ms=32,
            rms_threshold=80,
            min_speech_ms=64,
            min_silence_ms=96,
        )

        decision = detector.accept_audio(silent_frame() * 10)

        self.assertFalse(decision.endpoint)
        self.assertFalse(decision.is_speech)


class SileroAudioEndpointDetectorTests(unittest.TestCase):
    def test_state_model_feeds_and_updates_recurrent_state(self) -> None:
        fake_session = _FakeStateOnnxSession()
        fake_ort = SimpleNamespace(
            InferenceSession=lambda _path, providers: fake_session,
            get_available_providers=lambda: ["CPUExecutionProvider"],
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            model_path = Path(temp_dir) / "silero_vad.onnx"
            model_path.write_bytes(b"fake")
            with patch.dict(sys.modules, {"onnxruntime": fake_ort}):
                detector = SileroAudioEndpointDetector(
                    model_path=str(model_path),
                    threshold=0.5,
                    min_speech_ms=32,
                    min_silence_ms=32,
                    chunk_ms=32,
                )

                first = detector.accept_audio(loud_frame())
                second = detector.accept_audio(silent_frame())

        self.assertTrue(first.is_speech)
        self.assertFalse(second.is_speech)
        self.assertEqual(len(fake_session.feeds), 2)
        self.assertEqual(fake_session.feeds[0]["input"].shape, (1, 512))
        self.assertEqual(fake_session.feeds[0]["state"].shape, (2, 1, 128))
        self.assertTrue(np.all(fake_session.feeds[0]["state"] == 0.0))
        self.assertTrue(np.all(fake_session.feeds[1]["state"] == 1.0))

    def test_reset_clears_state_model_recurrent_state(self) -> None:
        fake_session = _FakeStateOnnxSession()
        fake_ort = SimpleNamespace(
            InferenceSession=lambda _path, providers: fake_session,
            get_available_providers=lambda: ["CPUExecutionProvider"],
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            model_path = Path(temp_dir) / "silero_vad.onnx"
            model_path.write_bytes(b"fake")
            with patch.dict(sys.modules, {"onnxruntime": fake_ort}):
                detector = SileroAudioEndpointDetector(model_path=str(model_path), chunk_ms=32)
                detector.accept_audio(loud_frame())
                detector.reset_for_next_utterance()
                detector.accept_audio(loud_frame())

        self.assertEqual(len(fake_session.feeds), 2)
        self.assertTrue(np.all(fake_session.feeds[1]["state"] == 0.0))


class _FakeStateOnnxSession:
    def __init__(self) -> None:
        self.feeds: list[dict[str, np.ndarray]] = []

    def get_inputs(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(name="input", shape=[None, None]),
            SimpleNamespace(name="state", shape=[2, None, 128]),
            SimpleNamespace(name="sr", shape=[]),
        ]

    def get_outputs(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(name="output", shape=[None, 1]),
            SimpleNamespace(name="stateN", shape=[None, None, None]),
        ]

    def run(self, _outputs: object, inputs: dict[str, object]) -> list[np.ndarray]:
        if "state" not in inputs:
            raise AssertionError("state input is required")
        self.feeds.append({name: np.array(value, copy=True) for name, value in inputs.items()})
        probability = 0.9 if len(self.feeds) == 1 else 0.1
        next_state = np.asarray(inputs["state"], dtype=np.float32) + 1.0
        return [np.array([[probability]], dtype=np.float32), next_state]


def loud_frame() -> bytes:
    return (2000).to_bytes(2, "little", signed=True) * 512


def silent_frame() -> bytes:
    return b"\x00\x00" * 512


if __name__ == "__main__":
    unittest.main()
