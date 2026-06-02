from __future__ import annotations

import argparse
import json
from pathlib import Path

from cloud_new.pipeline.control_intent_classifier import CONTROL_LABELS
from cloud_new.pipeline.local_control_intent_classifier import (
    DEFAULT_LOCAL_CLASSIFIER_ARTIFACT,
    DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR,
    DEFAULT_LOCAL_CLASSIFIER_MODEL,
)


DEFAULT_DATASET = "cloud_new/data/control_intent_seed.jsonl"


def main() -> None:
    parser = argparse.ArgumentParser(description="Train the local MiniLM control intent classifier head.")
    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    parser.add_argument("--model", default=DEFAULT_LOCAL_CLASSIFIER_MODEL)
    parser.add_argument("--cache-dir", default=DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR)
    parser.add_argument("--output", default=DEFAULT_LOCAL_CLASSIFIER_ARTIFACT)
    parser.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda"])
    parser.add_argument("--classifier-c", type=float, default=100.0)
    args = parser.parse_args()

    samples = _load_dataset(Path(args.dataset))
    try:
        from sentence_transformers import SentenceTransformer
        from sklearn.linear_model import LogisticRegression
        import joblib
    except Exception as exc:
        raise SystemExit("sentence-transformers, scikit-learn and joblib are required.") from exc

    encoder = SentenceTransformer(args.model, cache_folder=args.cache_dir, device=None if args.device == "auto" else args.device)
    texts = [sample["text"] for sample in samples]
    labels = [sample["label"] for sample in samples]
    embeddings = encoder.encode(texts, normalize_embeddings=True, show_progress_bar=True)

    classifier = LogisticRegression(max_iter=2000, class_weight="balanced", C=args.classifier_c)
    classifier.fit(embeddings, labels)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "version": 1,
            "model_name": args.model,
            "classifier_c": args.classifier_c,
            "labels": sorted(set(labels)),
            "classifier": classifier,
        },
        output,
    )
    print(f"trained samples={len(samples)} labels={len(set(labels))} output={output}")


def _load_dataset(path: Path) -> list[dict[str, str]]:
    samples: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            payload = json.loads(stripped)
            text = payload.get("text")
            label = payload.get("label")
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"dataset line {line_no} missing text")
            if label not in CONTROL_LABELS:
                raise ValueError(f"dataset line {line_no} has unsupported label: {label}")
            samples.append({"text": text.strip(), "label": str(label)})
    if not samples:
        raise ValueError(f"dataset is empty: {path}")
    return samples


if __name__ == "__main__":
    main()
