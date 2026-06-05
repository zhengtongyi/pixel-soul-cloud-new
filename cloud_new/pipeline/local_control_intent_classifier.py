from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cloud_new.pipeline.control_intent_classifier import ControlProbeResult, result_from_label


DEFAULT_LOCAL_CLASSIFIER_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_LOCAL_CLASSIFIER_REMOTE_MODEL = DEFAULT_LOCAL_CLASSIFIER_MODEL
DEFAULT_LOCAL_CLASSIFIER_MODEL_PATH = (
    "deploy/local/models/hf/models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2/"
    "snapshots/e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
)
DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR = "deploy/local/models/hf"
DEFAULT_LOCAL_CLASSIFIER_ARTIFACT = "deploy/local/models/control_intent_minilm.joblib"
_LOG = logging.getLogger(__name__)


class LocalControlIntentClassifierError(RuntimeError):
    pass


@dataclass(frozen=True)
class LocalMiniLmClassifierConfig:
    model_name: str = DEFAULT_LOCAL_CLASSIFIER_MODEL
    cache_dir: str | None = DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR
    artifact_path: str = DEFAULT_LOCAL_CLASSIFIER_ARTIFACT
    device: str = "auto"
    model_path: str | None = DEFAULT_LOCAL_CLASSIFIER_MODEL_PATH
    remote_model: str | None = None
    allow_download: bool = False


class LocalMiniLmControlIntentClassifier:
    """MiniLM embedding + local sklearn head for short control intent text."""

    def __init__(self, config: LocalMiniLmClassifierConfig | None = None) -> None:
        self._config = config or LocalMiniLmClassifierConfig()
        self._encoder: Any | None = None
        self._classifier: Any | None = None

    @classmethod
    def from_env(cls) -> LocalMiniLmControlIntentClassifier:
        legacy_model = os.environ.get("PIXEL_SOUL_LOCAL_CLASSIFIER_MODEL")
        remote_model = (
            os.environ.get("PIXEL_SOUL_LOCAL_CLASSIFIER_REMOTE_MODEL")
            or legacy_model
            or DEFAULT_LOCAL_CLASSIFIER_REMOTE_MODEL
        )
        return cls(
            LocalMiniLmClassifierConfig(
                model_name=remote_model,
                cache_dir=os.environ.get("PIXEL_SOUL_LOCAL_CLASSIFIER_CACHE_DIR", DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR),
                artifact_path=os.environ.get("PIXEL_SOUL_LOCAL_CLASSIFIER_ARTIFACT", DEFAULT_LOCAL_CLASSIFIER_ARTIFACT),
                device=os.environ.get("PIXEL_SOUL_LOCAL_CLASSIFIER_DEVICE", "auto"),
                model_path=os.environ.get("PIXEL_SOUL_LOCAL_CLASSIFIER_MODEL_PATH") or DEFAULT_LOCAL_CLASSIFIER_MODEL_PATH,
                remote_model=remote_model,
                allow_download=_env_enabled("PIXEL_SOUL_LOCAL_CLASSIFIER_ALLOW_DOWNLOAD"),
            )
        )

    def classify(self, user_text: str) -> ControlProbeResult:
        self._ensure_loaded()
        assert self._encoder is not None
        assert self._classifier is not None

        embedding = self._encoder.encode([user_text], normalize_embeddings=True)
        if hasattr(self._classifier, "predict_proba"):
            probabilities = self._classifier.predict_proba(embedding)[0]
            index = int(probabilities.argmax())
            label = str(self._classifier.classes_[index])
            confidence = float(probabilities[index])
        else:
            label = str(self._classifier.predict(embedding)[0])
            confidence = 1.0
        return result_from_label(label, confidence=confidence, reason="local_minilm")

    def warmup(self) -> None:
        self._ensure_loaded()

    def _ensure_loaded(self) -> None:
        if self._encoder is not None and self._classifier is not None:
            return

        artifact_path = Path(self._config.artifact_path)
        if not artifact_path.is_file():
            raise LocalControlIntentClassifierError(f"local classifier artifact not found: {artifact_path}")
        try:
            from sentence_transformers import SentenceTransformer
            import joblib
        except Exception as exc:
            raise LocalControlIntentClassifierError(
                "sentence-transformers and joblib are required for local MiniLM classifier"
            ) from exc

        self._encoder = self._load_encoder(SentenceTransformer)
        artifact = joblib.load(artifact_path)
        self._classifier = _extract_classifier(artifact)

    def _load_encoder(self, sentence_transformer: Any) -> Any:
        model_path = self._config.model_path
        if model_path:
            path = Path(model_path)
            if path.exists():
                try:
                    encoder = sentence_transformer(str(path), device=_resolve_device(self._config.device))
                except Exception as exc:
                    _LOG.info("control local classifier local_path_failed path=%s", path, exc_info=True)
                    if not self._config.allow_download:
                        raise LocalControlIntentClassifierError(
                            f"local classifier model path failed: {path}"
                        ) from exc
                else:
                    _LOG.info("control local classifier local_path_loaded path=%s", path)
                    return encoder
            else:
                _LOG.info("control local classifier local_path_missing path=%s", path)
                if not self._config.allow_download:
                    raise LocalControlIntentClassifierError(f"local classifier model path not found: {path}")

        if not self._config.allow_download:
            raise LocalControlIntentClassifierError(
                "local classifier model path must be configured or remote download must be enabled"
            )

        remote_model = self._config.remote_model or self._config.model_name or DEFAULT_LOCAL_CLASSIFIER_REMOTE_MODEL
        _LOG.info("control local classifier remote_download_enabled model=%s", remote_model)
        encoder = sentence_transformer(
            remote_model,
            cache_folder=self._config.cache_dir or None,
            device=_resolve_device(self._config.device),
        )
        _LOG.info("control local classifier remote_model_loaded model=%s", remote_model)
        return encoder


def _extract_classifier(artifact: Any) -> Any:
    if isinstance(artifact, dict) and "classifier" in artifact:
        return artifact["classifier"]
    return artifact


def _resolve_device(device: str) -> str | None:
    normalized = device.strip().lower()
    if normalized in {"", "auto"}:
        return None
    if normalized in {"cpu", "cuda"}:
        return normalized
    return None


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}
