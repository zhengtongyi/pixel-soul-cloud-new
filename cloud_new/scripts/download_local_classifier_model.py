from __future__ import annotations

import argparse
from pathlib import Path

from cloud_new.pipeline.local_control_intent_classifier import (
    DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR,
    DEFAULT_LOCAL_CLASSIFIER_MODEL,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Download/cache the local MiniLM control classifier encoder.")
    parser.add_argument("--model", default=DEFAULT_LOCAL_CLASSIFIER_MODEL)
    parser.add_argument("--cache-dir", default=DEFAULT_LOCAL_CLASSIFIER_CACHE_DIR)
    args = parser.parse_args()

    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        from sentence_transformers import SentenceTransformer
    except Exception as exc:
        raise SystemExit("sentence-transformers is required. Install requirements-local-classifier.txt first.") from exc

    SentenceTransformer(args.model, cache_folder=str(cache_dir), device="cpu")
    print(f"downloaded model={args.model} cache_dir={cache_dir}")


if __name__ == "__main__":
    main()
