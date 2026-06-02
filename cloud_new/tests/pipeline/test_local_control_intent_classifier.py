from __future__ import annotations

import unittest

from cloud_new.pipeline.local_control_intent_classifier import LocalMiniLmControlIntentClassifier


class LocalMiniLmControlIntentClassifierTests(unittest.TestCase):
    def test_predict_proba_label_maps_to_control_action(self) -> None:
        classifier = LocalMiniLmControlIntentClassifier()
        classifier._encoder = FakeEncoder()  # type: ignore[attr-defined]
        classifier._classifier = FakeSklearnClassifier("control:volume_down", 0.91)  # type: ignore[attr-defined]

        result = classifier.classify("声音小一点。")

        self.assertEqual(result.intent, "control")
        self.assertEqual(result.control_id, "volume_down")
        self.assertEqual(result.control_action, "volume_down")
        self.assertEqual(result.confidence, 0.91)

    def test_predict_proba_label_maps_to_end_session(self) -> None:
        classifier = LocalMiniLmControlIntentClassifier()
        classifier._encoder = FakeEncoder()  # type: ignore[attr-defined]
        classifier._classifier = FakeSklearnClassifier("end_session", 0.92)  # type: ignore[attr-defined]

        result = classifier.classify("bye bye。")

        self.assertEqual(result.intent, "end_session")
        self.assertEqual(result.control_id, "end_session")
        self.assertIsNone(result.control_action)


class FakeEncoder:
    def encode(self, texts: list[str], *, normalize_embeddings: bool) -> list[list[float]]:
        self.texts = texts
        self.normalize_embeddings = normalize_embeddings
        return [[1.0, 0.0]]


class FakeSklearnClassifier:
    def __init__(self, label: str, confidence: float) -> None:
        self.classes_ = ["normal", label]
        self.confidence = confidence

    def predict_proba(self, embedding: list[list[float]]) -> list[FakeProbabilities]:
        return [FakeProbabilities([1.0 - self.confidence, self.confidence])]


class FakeProbabilities:
    def __init__(self, values: list[float]) -> None:
        self.values = values

    def __getitem__(self, index: int) -> float:
        return self.values[index]

    def argmax(self) -> int:
        return max(range(len(self.values)), key=self.values.__getitem__)


if __name__ == "__main__":
    unittest.main()
