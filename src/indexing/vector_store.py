"""
Vector Store Module — tenant- and repo-scoped ChromaDB collections with
explicit embedding provenance, mismatch detection, and zero silent fallback.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from typing import Any, List, Optional, Tuple, cast

import requests

try:
    import chromadb
    from chromadb.utils import embedding_functions
except ImportError:  # pragma: no cover - lite cloud deploy without chromadb
    chromadb = None  # type: ignore[assignment]
    embedding_functions = None  # type: ignore[assignment]

from src.config.settings import get_settings

logger = logging.getLogger("ai_engineer.indexing.vector_store")

DEFAULT_PERSIST_PATH = get_settings().chroma_persist_path
DEFAULT_EMBEDDING_MODEL = get_settings().embedding_model
EMBEDDING_SCHEMA_VERSION = "1"

_EF_LOCK = threading.Lock()
_EF_CACHE: dict[tuple[str, bool, str, str], tuple[Any, dict[str, Any]]] = {}


class GeminiEmbeddingFunction:
    """Lightweight API-based embedding function (no local PyTorch/torch required)."""

    def __init__(self, api_key: str, model_name: str = "text-embedding-004") -> None:
        self.api_key = api_key
        self.model_name = model_name

    def __call__(self, input: List[str]) -> List[List[float]]:
        if not input:
            return []
        model_id = self.model_name if self.model_name.startswith("models/") else f"models/{self.model_name}"
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_id}:batchEmbedContents"
        out: List[List[float]] = []
        batch_size = 32
        for i in range(0, len(input), batch_size):
            batch = input[i : i + batch_size]
            reqs = [{"model": model_id, "content": {"parts": [{"text": txt or " "}]}} for txt in batch]
            resp = requests.post(
                url,
                params={"key": self.api_key},
                json={"requests": reqs},
                timeout=20.0,
            )
            resp.raise_for_status()
            data = resp.json()
            for emb in data.get("embeddings") or []:
                out.append([float(v) for v in (emb.get("values") or [])])
        return out


class HttpEmbeddingFunction:
    """Generic HTTP embedding endpoint adapter returning `{"embeddings": [[...]]}`."""

    def __init__(self, endpoint_url: str, model_name: str = "http-embedding") -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.model_name = model_name

    def __call__(self, input: List[str]) -> List[List[float]]:
        if not input:
            return []
        resp = requests.post(
            self.endpoint_url,
            json={"texts": list(input), "model": self.model_name},
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return [[float(v) for v in vec] for vec in (data.get("embeddings") or [])]


def _cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


class PgVectorCollection:
    """
    SQLAlchemy/PostgreSQL-backed vector collection matching ChromaDB's Collection API
    (`metadata`, `count`, `get`, `add`, `delete`, `query`). Eliminates ephemeral disk loss
    and works cleanly on 512MB RAM hosts with Supabase Postgres.
    """

    def __init__(
        self,
        name: str,
        embedding_function: Any,
        metadata: Optional[dict[str, Any]] = None,
        tenant_id: str = "default",
        repo_id: str = "default",
    ) -> None:
        from src.db.models import VectorCollectionMeta
        from src.db.session import SessionLocal, init_db

        self.name = name
        self._ef = embedding_function
        self.tenant_id = tenant_id
        self.repo_id = repo_id
        init_db()
        now = time.time()
        db = SessionLocal()
        try:
            row = db.query(VectorCollectionMeta).filter(VectorCollectionMeta.name == name).first()
            if row is None:
                row = VectorCollectionMeta(
                    name=name,
                    tenant_id=tenant_id,
                    repo_id=repo_id,
                    metadata_json=dict(metadata or {}),
                    created_at=now,
                    updated_at=now,
                )
                db.add(row)
                db.commit()
            elif metadata:
                merged = dict(row.metadata_json or {})
                merged.update(metadata)
                row.metadata_json = merged
                row.updated_at = now
                db.commit()
            self.metadata = dict(row.metadata_json or {})
        finally:
            db.close()

    def count(self) -> int:
        from src.db.models import CodeChunkVector
        from src.db.session import SessionLocal

        db = SessionLocal()
        try:
            return db.query(CodeChunkVector).filter(CodeChunkVector.collection_name == self.name).count()
        finally:
            db.close()

    def get(self, where: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        from src.db.models import CodeChunkVector
        from src.db.session import SessionLocal

        db = SessionLocal()
        try:
            q = db.query(CodeChunkVector).filter(CodeChunkVector.collection_name == self.name)
            if where and "file_path" in where:
                q = q.filter(CodeChunkVector.file_path == str(where["file_path"]))
            rows = q.all()
            return {
                "ids": [r.chunk_id for r in rows],
                "documents": [r.document for r in rows],
                "metadatas": [dict(r.metadata_json or {}) for r in rows],
            }
        finally:
            db.close()

    def add(
        self,
        ids: List[str],
        documents: List[str],
        metadatas: Optional[List[dict[str, Any]]] = None,
        embeddings: Optional[List[List[float]]] = None,
    ) -> None:
        from src.db.models import CodeChunkVector
        from src.db.session import SessionLocal

        if not ids:
            return
        vecs = embeddings if embeddings is not None else self._ef(documents)
        metas = metadatas or [{} for _ in ids]
        now = time.time()
        db = SessionLocal()
        try:
            for cid, doc, meta, vec in zip(ids, documents, metas, vecs):
                fp = str((meta or {}).get("file_path", ""))
                vec_list = [float(v) for v in vec]
                existing = (
                    db.query(CodeChunkVector)
                    .filter(
                        CodeChunkVector.collection_name == self.name,
                        CodeChunkVector.chunk_id == cid,
                    )
                    .first()
                )
                if existing:
                    existing.file_path = fp
                    existing.document = doc
                    existing.metadata_json = dict(meta or {})
                    existing.embedding_json = vec_list
                else:
                    db.add(
                        CodeChunkVector(
                            collection_name=self.name,
                            chunk_id=cid,
                            file_path=fp,
                            document=doc,
                            metadata_json=dict(meta or {}),
                            embedding_json=vec_list,
                            created_at=now,
                        )
                    )
            db.commit()
        finally:
            db.close()

    def delete(self, ids: Optional[List[str]] = None, where: Optional[dict[str, Any]] = None) -> None:
        from src.db.models import CodeChunkVector
        from src.db.session import SessionLocal

        db = SessionLocal()
        try:
            q = db.query(CodeChunkVector).filter(CodeChunkVector.collection_name == self.name)
            if ids:
                q = q.filter(CodeChunkVector.chunk_id.in_(ids))
            if where and "file_path" in where:
                q = q.filter(CodeChunkVector.file_path == str(where["file_path"]))
            q.delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

    def query(self, query_texts: List[str], n_results: int = 5) -> dict[str, Any]:
        from src.db.models import CodeChunkVector
        from src.db.session import SessionLocal

        if not query_texts:
            return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}
        q_vecs = self._ef(query_texts)
        q_vec = [float(v) for v in (q_vecs[0] if len(q_vecs) > 0 else [])]
        db = SessionLocal()
        try:
            rows = db.query(CodeChunkVector).filter(CodeChunkVector.collection_name == self.name).all()
        finally:
            db.close()

        scored: List[tuple[float, CodeChunkVector]] = []
        for r in rows:
            sim = _cosine_similarity(q_vec, [float(v) for v in (r.embedding_json or [])])
            dist = max(0.0, 1.0 - sim)
            scored.append((dist, r))
        scored.sort(key=lambda item: item[0])
        top = scored[:n_results]
        return {
            "ids": [[r.chunk_id for _, r in top]],
            "documents": [[r.document for _, r in top]],
            "metadatas": [[dict(r.metadata_json or {}) for _, r in top]],
            "distances": [[d for d, _ in top]],
        }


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


def _should_use_pgvector() -> bool:
    settings = get_settings()
    backend = (settings.vector_store_backend or "auto").strip().lower()
    if backend == "pgvector":
        return True
    if backend == "chroma":
        return False
    # Auto: use pgvector if chromadb isn't installed or in production without CHROMA_HOST
    if chromadb is None:
        return True
    if settings.is_production and not settings.chroma_host:
        return True
    return False


def get_chroma_client(persist_path: str | None = None) -> Any:
    """Return ChromaDB HttpClient if CHROMA_HOST is configured, else PersistentClient."""
    if chromadb is None:
        raise RuntimeError("chromadb is not installed (use VECTOR_STORE_BACKEND=pgvector)")
    settings = get_settings()
    if settings.chroma_host:
        return chromadb.HttpClient(host=settings.chroma_host, port=settings.chroma_port)
    path = persist_path or settings.chroma_persist_path
    return chromadb.PersistentClient(path=path)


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
    Retrieve or create a tenant/repo-scoped vector collection (`pgvector` or `ChromaDB`),
    stamping embedding provenance metadata at creation.
    """
    collection_name = name or make_repo_collection_name(tenant_id, repo_id or "default")
    ef, ef_meta = build_embedding_function_with_meta(
        model_name=model_name,
        allow_fallback=allow_fallback,
    )

    if _should_use_pgvector() and persist_path is None:
        col = PgVectorCollection(
            name=collection_name,
            embedding_function=ef,
            metadata=ef_meta,
            tenant_id=tenant_id,
            repo_id=repo_id or "default",
        )
        if reset:
            col.delete()
        return col

    client = get_chroma_client(persist_path=persist_path)

    if reset:
        try:
            client.delete_collection(collection_name)
        except Exception:
            pass

    return client.get_or_create_collection(
        name=collection_name,
        embedding_function=cast(Any, ef),
        metadata=ef_meta,
    )


def get_embedding_health() -> dict[str, Any]:
    settings = get_settings()
    provider = (settings.embedding_provider or "auto").strip().lower()
    cache_key = (settings.embedding_model, bool(settings.embedding_allow_fallback), settings.model_cache_dir, provider)
    with _EF_LOCK:
        cached = _EF_CACHE.get(cache_key)
    if cached is not None:
        _, meta = cached
        return {"available": True, **meta}
    return {
        "available": True,
        "status": "lazy_unloaded",
        "embedding_provider": provider,
        "embedding_model": settings.gemini_embedding_model if provider == "gemini" else settings.embedding_model,
        "embedding_allow_fallback": settings.embedding_allow_fallback,
    }


def chroma_health_check() -> dict[str, Any]:
    settings = get_settings()
    if _should_use_pgvector():
        try:
            from sqlalchemy import text
            from src.db.session import engine

            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return {
                "available": True,
                "mode": "pgvector_db",
                "location": "primary_database",
                "embedding": get_embedding_health(),
            }
        except Exception as err:
            return {"available": False, "mode": "pgvector_db", "reason": str(err), "embedding": get_embedding_health()}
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
    Supports local SentenceTransformers, Gemini API embeddings (`EMBEDDING_PROVIDER=gemini`),
    HTTP embeddings (`EMBEDDING_PROVIDER=http`), and graceful fallback only when allowed.
    """
    settings = get_settings()
    provider = (settings.embedding_provider or "auto").strip().lower()
    chosen_model = model_name or settings.embedding_model
    eff_fallback = settings.embedding_allow_fallback if allow_fallback is None else allow_fallback
    cache_dir = settings.model_cache_dir

    cache_key = (chosen_model, bool(eff_fallback), cache_dir, provider)
    with _EF_LOCK:
        if cache_key in _EF_CACHE:
            return _EF_CACHE[cache_key]

    ef: Any = None
    meta: dict[str, Any] = {}

    if provider == "gemini":
        g_key = (os.getenv("GEMINI_API_KEY") or settings.gemini_api_key or "").strip()
        if not g_key:
            raise RuntimeError("EMBEDDING_PROVIDER=gemini requires GEMINI_API_KEY")
        g_model = settings.gemini_embedding_model
        ef = GeminiEmbeddingFunction(api_key=g_key, model_name=g_model)
        dim = _probe_embedding_dim(ef) or 768
        meta = {
            "embedding_model": f"gemini:{g_model}",
            "embedding_dim": dim,
            "embedding_schema_version": EMBEDDING_SCHEMA_VERSION,
            "embedding_fallback": False,
            "embedding_source": "gemini_api",
        }
        with _EF_LOCK:
            _EF_CACHE[cache_key] = (ef, meta)
        return ef, meta

    if provider == "http":
        if not settings.embedding_http_url:
            raise RuntimeError("EMBEDDING_PROVIDER=http requires EMBEDDING_HTTP_URL")
        ef = HttpEmbeddingFunction(endpoint_url=settings.embedding_http_url, model_name=chosen_model)
        dim = _probe_embedding_dim(ef)
        meta = {
            "embedding_model": chosen_model,
            "embedding_dim": dim,
            "embedding_schema_version": EMBEDDING_SCHEMA_VERSION,
            "embedding_fallback": False,
            "embedding_source": "http_api",
        }
        with _EF_LOCK:
            _EF_CACHE[cache_key] = (ef, meta)
        return ef, meta

    if os.path.isdir(cache_dir):
        os.environ.setdefault("SENTENCE_TRANSFORMERS_HOME", os.path.abspath(cache_dir))

    try:
        if embedding_functions is None:
            raise ImportError("chromadb embedding_functions not installed")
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
    except ImportError as imp_err:
        g_key = (os.getenv("GEMINI_API_KEY") or settings.gemini_api_key or "").strip()
        if provider == "auto" and g_key:
            g_model = settings.gemini_embedding_model
            ef = GeminiEmbeddingFunction(api_key=g_key, model_name=g_model)
            dim = _probe_embedding_dim(ef) or 768
            meta = {
                "embedding_model": f"gemini:{g_model}",
                "embedding_dim": dim,
                "embedding_schema_version": EMBEDDING_SCHEMA_VERSION,
                "embedding_fallback": False,
                "embedding_source": "gemini_api",
            }
        elif eff_fallback and embedding_functions is not None:
            ef = embedding_functions.DefaultEmbeddingFunction()
            dim = _probe_embedding_dim(ef)
            meta = {
                "embedding_model": "default_embedding_function",
                "embedding_dim": dim,
                "embedding_schema_version": EMBEDDING_SCHEMA_VERSION,
                "embedding_fallback": True,
                "embedding_source": "chromadb_default_ef",
            }
        else:
            raise RuntimeError(
                f"Local embedding dependencies unavailable and EMBEDDING_ALLOW_FALLBACK=false: {imp_err}"
            ) from imp_err
    except Exception as err:
        if not eff_fallback:
            raise RuntimeError(
                f"Embedding model '{chosen_model}' not available locally and EMBEDDING_ALLOW_FALLBACK=false: {err}"
            ) from err
        if embedding_functions is None:
            raise RuntimeError(f"Chroma DefaultEmbeddingFunction unavailable: {err}") from err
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
