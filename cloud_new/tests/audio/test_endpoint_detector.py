from __future__ import annotations

import unittest

from cloud_new.audio.endpoint_detector import RmsAudioEndpointDetector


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


def loud_frame() -> bytes:
    return (2000).to_bytes(2, "little", signed=True) * 512


def silent_frame() -> bytes:
    return b"\x00\x00" * 512


if __name__ == "__main__":
    unittest.main()
