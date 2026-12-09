"""
Pre-download embedding and cross-encoder models into MODEL_CACHE_DIR
so runtime startup works without network access.

Usage:
    python scripts/download_models.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config.settings import get_settings


def main() -> int:
    settings = get_settings()
    cache_dir = os.path.abspath(settings.model_cache_dir)
    os.makedirs(cache_dir, exist_ok=True)
    os.environ["SENTENCE_TRANSFORMERS_HOME"] = cache_dir
    os.environ["HF_HOME"] = cache_dir

    print(f"Downloading embedding model '{settings.embedding_model}' to {cache_dir}...")
    from sentence_transformers import SentenceTransformer, CrossEncoder

    SentenceTransformer(settings.embedding_model, cache_folder=cache_dir)
    print(f"Downloaded embedding model: {settings.embedding_model}")

    if settings.reranker_enabled:
        print(f"Downloading cross-encoder '{settings.reranker_model}' to {cache_dir}...")
        CrossEncoder(settings.reranker_model)
        print(f"Downloaded cross-encoder: {settings.reranker_model}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
