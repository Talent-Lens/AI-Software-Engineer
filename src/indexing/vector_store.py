"""
Vector Store Module — tenant- and repo-scoped ChromaDB collections
configured via pydantic-settings (PersistentClient or HttpClient).
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
from typing import Any, cast

import chromadb
from chromadb.utils import embedding_functions

from src.config.settings import get_settings

DEFAULT_PERSIST_PATH = get_settings().chroma_persist_path
_EF_LOCK = threading.Lock()
_EF_CACHE: dict[str, Any] = {}


def make_repo_collection_name(tenant_id: str, repo_id: str) -> str:
    """
    Build a deterministic, sanitized ChromaDB collection name `repo_{tenant}_{repo}`
    within Chroma's 3-63 char `[a-zA-Z0-9_-]` constraints.
    """
    t = re.sub(r"[^a-zA-Z0-9_-]+", "_", (tenant_id or "default").strip()).strip("_") or "default"
    r = re.sub(r"[^a-zA-Z0-9_-]+", "_", (repo_id or "default").strip()).strip("_") or "default"
    raw = f"repo_{t}_{r}"
    if len(raw) <= 63:
        return raw
    digest = hashlib.sha256(f"{tenant_id}:{repo_id}".encode("utf-8")).hexdigest()[:8]
    return f"{raw[:54]}_{digest}"


def get_chroma_client(persist_path: str | None = None) -> Any:
    """Return ChromaDB HttpClient if CHROMA_HOST is configured, else PersistentClient."""
    settings = get_settings()
    if settings.chroma_host:
        return chromadb.HttpClient(host=settings.chroma_host, port=settings.chroma_port)
    path = persist_path or settings.chroma_persist_path
    return chromadb.PersistentClient(path=path)


def _build_embedding_function(model_name: str | None = None) -> Any:
    settings = get_settings()
    chosen_model = model_name or settings.embedding_model
    with _EF_LOCK:
        if chosen_model in _EF_CACHE:
            return _EF_CACHE[chosen_model]

    ef = None
    # Prefer local cache without blocking 50s on huggingface.co network retries
    try:
        ef = embedding_functions.SentenceTransformerEmbeddingFunction(
            model_name=chosen_model,
            local_files_only=True,
        )
    except Exception:
        if os.getenv("HF_HUB_OFFLINE", "").strip() != "1":
            try:
                ef = embedding_functions.DefaultEmbeddingFunction()
            except Exception:
                ef = None
    if ef is None:
        ef = embedding_functions.DefaultEmbeddingFunction()

    with _EF_LOCK:
        _EF_CACHE[chosen_model] = ef
    return ef


def get_collection(
    name: str | None = None,
    persist_path: str | None = None,
    reset: bool = False,
    model_name: str | None = None,
    tenant_id: str = "default",
    repo_id: str | None = None,
) -> Any:
    """
    Retrieve or create a tenant/repo-scoped ChromaDB collection.
    If `name` is omitted, derives `repo_{tenant_id}_{repo_id}` via `make_repo_collection_name`.
    """
    collection_name = name or make_repo_collection_name(tenant_id, repo_id or "default")
    client = get_chroma_client(persist_path=persist_path)

    if reset:
        try:
            client.delete_collection(collection_name)
        except Exception:
            pass

    ef = _build_embedding_function(model_name=model_name)
    return client.get_or_create_collection(
        name=collection_name,
        embedding_function=cast(Any, ef),
    )


def chroma_health_check() -> dict[str, Any]:
    settings = get_settings()
    try:
        client = get_chroma_client()
        client.heartbeat()
        return {
            "available": True,
            "mode": "http" if settings.chroma_host else "persistent",
            "location": f"{settings.chroma_host}:{settings.chroma_port}" if settings.chroma_host else settings.chroma_persist_path,
        }
    except Exception as err:
        return {"available": False, "reason": str(err)}
