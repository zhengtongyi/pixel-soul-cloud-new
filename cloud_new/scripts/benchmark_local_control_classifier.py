from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from cloud_new.pipeline.local_control_intent_classifier import (
    DEFAULT_LOCAL_CLASSIFIER_ARTIFACT,
    DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR,
    DEFAULT_LOCAL_CLASSIFIER_MODEL,
    LocalMiniLmClassifierConfig,
    LocalMiniLmControlIntentClassifier,
)
from cloud_new.scripts.train_local_control_classifier import DEFAULT_DATASET


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark local MiniLM control intent classifier latency and accuracy.")
    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    parser.add_argument("--model", default=DEFAULT_LOCAL_CLASSIFIER_MODEL)
    parser.add_argument("--cache-dir", default=DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR)
    parser.add_argument("--artifact", default=DEFAULT_LOCAL_CLASSIFIER_ARTIFACT)
    parser.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda"])
    args = parser.parse_args()

    samples = _load_dataset(Path(args.dataset))
    classifier = LocalMiniLmControlIntentClassifier(
        LocalMiniLmClassifierConfig(
            model_name=args.model,
            cache_dir=args.cache_dir,
            artifact_path=args.artifact,
            device=args.device,
        )
    )

    latencies_ms: list[float] = []
    correct = 0
    for sample in samples:
        started = time.perf_counter()
        result = classifier.classify(sample["text"])
        latencies_ms.append((time.perf_counter() - started) * 1000)
        predicted = _label_from_result(result.intent, result.control_action)
        if predicted == sample["label"]:
            correct += 1

    latencies = sorted(latencies_ms)
    print(f"samples={len(samples)} correct={correct} accuracy={correct / len(samples):.3f}")
    print(f"avg_ms={sum(latencies_ms) / len(latencies_ms):.1f}")
    print(f"median_ms={_percentile(latencies, 0.50):.1f}")
    print(f"p95_ms={_percentile(latencies, 0.95):.1f}")
    print(f"peak_ms={max(latencies):.1f}")


def _load_dataset(path: Path) -> list[dict[str, str]]:
    samples: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            payload = json.loads(line)
            samples.append({"text": str(payload["text"]), "label": str(payload["label"])})
    return samples


def _label_from_result(intent: str | None, control_action: str | None) -> str:
    if intent == "control" and control_action:
        return f"control:{control_action}"
    return intent or "normal"


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    index = int(round((len(values) - 1) * percentile))
    return values[index]


if __name__ == "__main__":
    main()
