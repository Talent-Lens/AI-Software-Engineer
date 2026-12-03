"""
Vector Store Module — tenant- and repo-scoped ChromaDB collections with
explicit embedding provenance, mismatch detection, and zero silent fallback.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from typing import Any, Optional, Tuple, cast

import chromadb
from chromadb.utils import embedding_functions

from src.config.settings import get_settings

logger = logging.getLogger("ai_engineer.indexing.vector_store")

DEFAULT_PERSIST_PATH = get_settings().chroma_persist_path
EMBEDDING_SCHEMA_VERSION = "1"

_EF_LOCK = threading.Lock()
_EF_CACHE: dict[tuple[str, bool, str], tuple[Any, dict[str, Any]]] = {}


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


def release_chroma_client(client_or_collection: Any = None) -> None:
    """
    Explicitly stop ChromaDB's backing system and clear SharedSystemClient caches so
    SQLite / HNSW file handles (e.g., data_level0.bin) are released on Windows before cleanup.
    """
    import gc

    client = client_or_collection
    if client is not None and hasattr(client, "_client"):
        client = getattr(client, "_client", None)

    systems: list[Any] = []
    if client is not None:
        sys_obj = getattr(client, "_system", None)
        if sys_obj is not None:
            systems.append(sys_obj)

    try:
        from chromadb.api.client import SharedSystemClient

        for attr in ("_identifier_to_system", "_identifer_to_system"):
            reg = getattr(SharedSystemClient, attr, None)
            if isinstance(reg, dict):
                systems.extend(list(reg.values()))
                reg.clear()
    except Exception:
        pass

    try:
        from chromadb.api import shared_system_client

        cls = getattr(shared_system_client, "SharedSystemClient", None)
        if cls is not None:
            for attr in ("_identifier_to_system", "_identifer_to_system"):
                reg = getattr(cls, attr, None)
                if isinstance(reg, dict):
                    systems.extend(list(reg.values()))
                    reg.clear()
    except Exception:
        pass

    for sys_obj in systems:
        try:
            if hasattr(sys_obj, "stop"):
                sys_obj.stop()
        except Exception:
            pass

    gc.collect()


def _probe_embedding_dim(ef: Any) -> int:
    try:
        vecs = ef(["probe"])
        if vecs and len(vecs[0]) > 0:
            return int(len(vecs[0]))
    except Exception:
        pass
    return 0


def build_embedding_function_with_meta(
    model_name: str | None = None,
    allow_fallback: bool | None = None,
) -> Tuple[Any, dict[str, Any]]:
    """
    Build the configured embedding function and return `(ef, provenance_metadata)`.
    Never silently switches to DefaultEmbeddingFunction unless `EMBEDDING_ALLOW_FALLBACK=true`.
    """
    settings = get_settings()
    chosen_model = model_name or settings.embedding_model
    eff_fallback = settings.embedding_allow_fallback if allow_fallback is None else allow_fallback
    cache_dir = settings.model_cache_dir

    cache_key = (chosen_model, bool(eff_fallback), cache_dir)
    with _EF_LOCK:
        if cache_key in _EF_CACHE:
            return _EF_CACHE[cache_key]

    ef: Any = None
    meta: dict[str, Any] = {}

    if os.path.isdir(cache_dir):
        os.environ.setdefault("SENTENCE_TRANSFORMERS_HOME", os.path.abspath(cache_dir))

    try:
        ef = embedding_functions.SentenceTransformerEmbeddingFunction(
            model_name=chosen_model,
            local_files_only=True,
        )
        dim = _probe_embedding_dim(ef)
        source = os.path.abspath(cache_dir) if os.path.isdir(cache_dir) else "local_hf_cache"
        logger.info("Loaded embedding model '%s' (dim=%d) from %s", chosen_model, dim, source)
        meta = {
            "embedding_model": chosen_model,
            "embedding_dim": dim,
            "embedding_schema_version": EMBEDDING_SCHEMA_VERSION,
            "embedding_fallback": False,
            "embedding_source": source,
        }
    except Exception as err:
        if not eff_fallback:
            raise RuntimeError(
                f"Embedding model '{chosen_model}' not available locally and EMBEDDING_ALLOW_FALLBACK=false: {err}"
            ) from err
        logger.warning(
            "Embedding model '%s' unavailable locally (%s); using DefaultEmbeddingFunction because EMBEDDING_ALLOW_FALLBACK=true",
            chosen_model,
            err,
        )
        ef = embedding_functions.DefaultEmbeddingFunction()
        dim = _probe_embedding_dim(ef)
        meta = {
            "embedding_model": "default_embedding_function",
            "embedding_dim": dim,
            "embedding_schema_version": EMBEDDING_SCHEMA_VERSION,
            "embedding_fallback": True,
            "embedding_source": "chromadb_default_ef",
        }

    with _EF_LOCK:
        _EF_CACHE[cache_key] = (ef, meta)
    return ef, meta


def _build_embedding_function(model_name: str | None = None) -> Any:
    ef, _ = build_embedding_function_with_meta(model_name=model_name)
    return ef


def check_collection_embedding_compatibility(
    collection: Any,
    active_meta: Optional[dict[str, Any]] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Compare `collection.metadata` embedding provenance against `active_meta`
    (or the currently configured embedding function).
    Returns `(True, None)` if compatible, else `(False, explicit_reason)`.
    """
    col_meta = getattr(collection, "metadata", None) or {}
    col_model = col_meta.get("embedding_model")
    col_dim = col_meta.get("embedding_dim")

    if not col_model:
        return False, "embedding_metadata_missing: legacy collection requires reindex"

    if active_meta is None:
        try:
            _, active_meta = build_embedding_function_with_meta()
        except Exception as err:
            return False, f"embedding_model_unavailable: {err}"

    active_model = active_meta.get("embedding_model")
    active_dim = active_meta.get("embedding_dim")

    if col_model != active_model:
        return (
            False,
            f"embedding_model_mismatch: indexed={col_model}(dim={col_dim}) active={active_model}(dim={active_dim})",
        )
    if col_dim and active_dim and int(col_dim) != int(active_dim):
        return (
            False,
            f"embedding_model_mismatch: indexed={col_model}(dim={col_dim}) active={active_model}(dim={active_dim})",
        )
    return True, None


def get_collection(
    name: str | None = None,
    persist_path: str | None = None,
    reset: bool = False,
    model_name: str | None = None,
    tenant_id: str = "default",
    repo_id: str | None = None,
    allow_fallback: bool | None = None,
) -> Any:
    """
    Retrieve or create a tenant/repo-scoped ChromaDB collection, stamping
    embedding provenance metadata at creation.
    """
    collection_name = name or make_repo_collection_name(tenant_id, repo_id or "default")
    client = get_chroma_client(persist_path=persist_path)

    if reset:
        try:
            client.delete_collection(collection_name)
        except Exception:
            pass

    ef, ef_meta = build_embedding_function_with_meta(
        model_name=model_name,
        allow_fallback=allow_fallback,
    )
    return client.get_or_create_collection(
        name=collection_name,
        embedding_function=cast(Any, ef),
        metadata=ef_meta,
    )


def get_embedding_health() -> dict[str, Any]:
    settings = get_settings()
    cache_key = (settings.embedding_model, bool(settings.embedding_allow_fallback), settings.model_cache_dir)
    with _EF_LOCK:
        cached = _EF_CACHE.get(cache_key)
    if cached is not None:
        _, meta = cached
        return {"available": True, **meta}
    return {
        "available": True,
        "status": "lazy_unloaded",
        "embedding_model": settings.embedding_model,
        "embedding_allow_fallback": settings.embedding_allow_fallback,
    }


def chroma_health_check() -> dict[str, Any]:
    settings = get_settings()
    try:
        client = get_chroma_client()
        client.heartbeat()
        return {
            "available": True,
            "mode": "http" if settings.chroma_host else "persistent",
            "location": f"{settings.chroma_host}:{settings.chroma_port}" if settings.chroma_host else settings.chroma_persist_path,
            "embedding": get_embedding_health(),
        }
    except Exception as err:
        return {"available": False, "reason": str(err), "embedding": get_embedding_health()}
