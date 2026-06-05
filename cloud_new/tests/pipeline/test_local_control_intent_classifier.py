from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from cloud_new.pipeline.local_control_intent_classifier import (
    LocalControlIntentClassifierError,
    LocalMiniLmClassifierConfig,
    LocalMiniLmControlIntentClassifier,
)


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

    def test_warmup_loads_configured_local_model_path_first(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            model_path = root / "local-model"
            model_path.mkdir()
            artifact_path = root / "classifier.joblib"
            artifact_path.write_bytes(b"fake")
            sentence_transformer = RecordingSentenceTransformer()

            classifier = LocalMiniLmControlIntentClassifier(
                LocalMiniLmClassifierConfig(
                    model_path=str(model_path),
                    remote_model="sentence-transformers/remote-model",
                    artifact_path=str(artifact_path),
                    allow_download=False,
                    device="cpu",
                )
            )

            with _fake_local_classifier_modules(sentence_transformer):
                classifier.warmup()

            self.assertEqual(sentence_transformer.calls[0]["model"], str(model_path))
            self.assertNotIn("cache_folder", sentence_transformer.calls[0])

    def test_missing_local_model_path_without_download_raises(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            artifact_path = root / "classifier.joblib"
            artifact_path.write_bytes(b"fake")
            sentence_transformer = RecordingSentenceTransformer()
            classifier = LocalMiniLmControlIntentClassifier(
                LocalMiniLmClassifierConfig(
                    model_path=str(root / "missing-model"),
                    remote_model="sentence-transformers/remote-model",
                    artifact_path=str(artifact_path),
                    allow_download=False,
                )
            )

            with _fake_local_classifier_modules(sentence_transformer):
                with self.assertRaises(LocalControlIntentClassifierError):
                    classifier.warmup()

            self.assertEqual(sentence_transformer.calls, [])

    def test_local_model_failure_can_fallback_to_remote_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            model_path = root / "local-model"
            model_path.mkdir()
            artifact_path = root / "classifier.joblib"
            artifact_path.write_bytes(b"fake")
            sentence_transformer = RecordingSentenceTransformer(fail_models={str(model_path)})

            classifier = LocalMiniLmControlIntentClassifier(
                LocalMiniLmClassifierConfig(
                    model_path=str(model_path),
                    remote_model="sentence-transformers/remote-model",
                    cache_dir="deploy/local/models/hf",
                    artifact_path=str(artifact_path),
                    allow_download=True,
                    device="cpu",
                )
            )

            with _fake_local_classifier_modules(sentence_transformer):
                classifier.warmup()

            self.assertEqual(
                [call["model"] for call in sentence_transformer.calls],
                [str(model_path), "sentence-transformers/remote-model"],
            )
            self.assertEqual(sentence_transformer.calls[1]["cache_folder"], "deploy/local/models/hf")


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


class RecordingSentenceTransformer:
    def __init__(self, fail_models: set[str] | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.fail_models = fail_models or set()

    def __call__(self, model: str, **kwargs: object) -> FakeEncoder:
        self.calls.append({"model": model, **kwargs})
        if model in self.fail_models:
            raise RuntimeError("load failed")
        return FakeEncoder()


def _fake_local_classifier_modules(sentence_transformer: RecordingSentenceTransformer):
    sentence_transformers_module = types.SimpleNamespace(SentenceTransformer=sentence_transformer)
    joblib_module = types.SimpleNamespace(load=lambda path: {"classifier": FakeSklearnClassifier("normal", 0.99)})
    return patch.dict(
        sys.modules,
        {
            "sentence_transformers": sentence_transformers_module,
            "joblib": joblib_module,
        },
    )


if __name__ == "__main__":
    unittest.main()
