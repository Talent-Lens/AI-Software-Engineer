"""
VectorStore Abstraction: Hosted Supabase pgvector (Production) & Lazy ChromaDB (Local Dev Only).

ChromaDB is NEVER imported at module level or in production unless explicitly requested
via VECTOR_STORE_BACKEND=chroma, keeping production memory well below Render's 512 MB limit.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import math
import os
import re
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

import requests
from sqlalchemy import text

from src.config.settings import get_settings
from src.schema import Chunk

logger = logging.getLogger("ai_engineer.indexing.vector_store")

DEFAULT_PERSIST_PATH = get_settings().chroma_persist_path
DEFAULT_EMBEDDING_MODEL = get_settings().embedding_model
FALLBACK_EMBEDDING_MODEL = "all-MiniLM-L6-v2"
EMBEDDING_SCHEMA_VERSION = "1"

_EF_LOCK = threading.Lock()
_EF_CACHE: dict[tuple[str, bool, str, str], tuple[Any, dict[str, Any]]] = {}


def _load_chroma_modules() -> tuple[Any, Any]:
    """Lazy-load chromadb modules only when local ChromaDB is explicitly used."""
    g = globals()
    chroma_mod = g.get("chromadb")
    ef_mod = g.get("embedding_functions")
    if chroma_mod is None or ef_mod is None:
        try:
            import chromadb as _chromadb
            from chromadb.utils import embedding_functions as _ef

            if g.get("chromadb") is None:
                g["chromadb"] = _chromadb
                chroma_mod = _chromadb
            if g.get("embedding_functions") is None:
                g["embedding_functions"] = _ef
                ef_mod = _ef
        except ImportError:
            pass
    return chroma_mod, ef_mod


def __getattr__(name: str) -> Any:
    if name in ("chromadb", "embedding_functions"):
        chroma_mod, ef_mod = _load_chroma_modules()
        return chroma_mod if name == "chromadb" else ef_mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class GeminiEmbeddingFunction:
    """
    ChromaDB-compatible EmbeddingFunction backed by the Gemini Embedding API.
    Implements name(), get_config(), and build_from_config() required by ChromaDB >= 1.0.
    """

    def __init__(self, api_key: str | None = None, model_name: str = "gemini-embedding-001") -> None:
        self.api_key = api_key
        self.model_name = model_name

    @staticmethod
    def name() -> str:
        return "gemini_embedding_function"

    def get_config(self) -> Dict[str, Any]:
        return {"model_name": self.model_name}

    @staticmethod
    def build_from_config(config: Dict[str, Any]) -> "GeminiEmbeddingFunction":
        return GeminiEmbeddingFunction(model_name=str(config.get("model_name", "gemini-embedding-001")))

    def __call__(self, input: Sequence[str]) -> List[List[float]]:
        from src.llm.embeddings import embed_texts_gemini

        if self.api_key and not os.getenv("GEMINI_API_KEY"):
            os.environ["GEMINI_API_KEY"] = self.api_key
        return embed_texts_gemini(list(input), model=self.model_name)


class VectorStore(ABC):
    """Unified vector storage contract for PgVectorStore (prod) and ChromaVectorStore (local dev)."""

    @abstractmethod
    def upsert_chunks(
        self,
        chunks: Sequence[Chunk],
        embeddings: Sequence[list[float]] | None = None,
        repo_name: str | None = None,
    ) -> int:
        ...

    @abstractmethod
    def similarity_search(
        self,
        query: str,
        top_k: int = 20,
        query_embedding: list[float] | None = None,
        repo_name: str | None = None,
    ) -> list[tuple[Chunk, float, int]]:
        ...

    @abstractmethod
    def get_chunks(self, limit: int = 500, repo_name: str | None = None) -> list[Chunk]:
        ...

    @abstractmethod
    def delete_by_file_paths(self, file_paths: Sequence[str], repo_name: str | None = None) -> int:
        ...

    @abstractmethod
    def count(self, repo_name: str | None = None) -> int:
        ...


def _cosine_distance(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 1.0
    return 1.0 - (dot / (na * nb))


class PgVectorStore(VectorStore):
    """
    Hosted Supabase pgvector-backed VectorStore (with SQLite/JSON fallback for local tests).
    """

    def __init__(self, repo_name: str = "repo_index", db_engine: Any = None) -> None:
        from src.db.session import engine as default_engine

        self.repo_name = repo_name
        self.engine = db_engine or default_engine
        self._has_pgvector_col: bool | None = None

    def _check_pgvector_column(self) -> bool:
        if self._has_pgvector_col is not None:
            return self._has_pgvector_col
        if self.engine.dialect.name != "postgresql":
            self._has_pgvector_col = False
            return False
        try:
            with self.engine.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'code_chunks' AND column_name = 'embedding'"
                    )
                ).first()
                self._has_pgvector_col = row is not None
        except Exception:
            self._has_pgvector_col = False
        return self._has_pgvector_col

    def upsert_chunks(
        self,
        chunks: Sequence[Chunk],
        embeddings: Sequence[list[float]] | None = None,
        repo_name: str | None = None,
    ) -> int:
        if not chunks:
            return 0
        from src.db.models import CodeChunk
        from sqlalchemy.orm import sessionmaker

        target_repo = repo_name or self.repo_name
        SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        has_pgv = self._check_pgvector_column()
        db = SessionCls()
        try:
            for idx, c in enumerate(chunks):
                emb = list(embeddings[idx]) if embeddings is not None and idx < len(embeddings) else None
                row = db.query(CodeChunk).filter(CodeChunk.id == c.id).first()
                if row is None:
                    row = CodeChunk(
                        id=c.id,
                        repo_name=target_repo,
                        file_path=c.file_path,
                        start_line=c.start_line,
                        end_line=c.end_line,
                        chunk_type=c.type,
                        name=c.name,
                        parent_name=c.parent_name,
                        imports=c.imports or [],
                        code=c.code,
                        embedding_json=emb,
                    )
                    db.add(row)
                else:
                    row.repo_name = target_repo
                    row.file_path = c.file_path
                    row.start_line = c.start_line
                    row.end_line = c.end_line
                    row.chunk_type = c.type
                    row.name = c.name
                    row.parent_name = c.parent_name
                    row.imports = c.imports or []
                    row.code = c.code
                    if emb is not None:
                        row.embedding_json = emb
            db.commit()

            if has_pgv and embeddings is not None:
                with self.engine.begin() as conn:
                    for idx, c in enumerate(chunks):
                        if idx < len(embeddings) and embeddings[idx]:
                            vec_literal = "[" + ",".join(f"{v:.6f}" for v in embeddings[idx]) + "]"
                            conn.execute(
                                text("UPDATE code_chunks SET embedding = CAST(:vec AS vector) WHERE id = :cid"),
                                {"vec": vec_literal, "cid": c.id},
                            )
            return len(chunks)
        finally:
            db.close()

    def similarity_search(
        self,
        query: str,
        top_k: int = 20,
        query_embedding: list[float] | None = None,
        repo_name: str | None = None,
    ) -> list[tuple[Chunk, float, int]]:
        target_repo = repo_name or self.repo_name
        qvec = query_embedding
        if qvec is None:
            try:
                from src.llm.embeddings import embed_texts_gemini

                vecs = embed_texts_gemini([query], batch_size=1)
                qvec = vecs[0] if vecs else None
            except Exception as exc:
                logger.info("Gemini query embedding unavailable (%s); skipping dense search.", exc)
                return []

        if not qvec:
            return []

        if self._check_pgvector_column():
            vec_literal = "[" + ",".join(f"{v:.6f}" for v in qvec) + "]"
            sql = text(
                "SELECT id, file_path, start_line, end_line, chunk_type, name, parent_name, imports, code, "
                "(embedding <=> CAST(:qvec AS vector)) AS dist "
                "FROM code_chunks WHERE repo_name = :repo AND embedding IS NOT NULL "
                "ORDER BY embedding <=> CAST(:qvec AS vector) LIMIT :k"
            )
            with self.engine.connect() as conn:
                rows = conn.execute(sql, {"qvec": vec_literal, "repo": target_repo, "k": top_k}).fetchall()
            out: list[tuple[Chunk, float, int]] = []
            for rank, r in enumerate(rows, start=1):
                imps = r[7] if isinstance(r[7], list) else (json.loads(r[7]) if r[7] else [])
                chunk = Chunk(
                    id=r[0],
                    file_path=r[1],
                    start_line=int(r[2] or 0),
                    end_line=int(r[3] or 0),
                    type=r[4] or "code_block",
                    name=r[5] or "",
                    parent_name=r[6] or None,
                    imports=imps,
                    code=r[8] or "",
                )
                out.append((chunk, float(r[9] or 0.0), rank))
            return out

        # Non-pgvector DB fallback (e.g. SQLite tests): compute cosine over bounded rows
        from src.db.models import CodeChunk
        from sqlalchemy.orm import sessionmaker

        SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        db = SessionCls()
        try:
            rows = (
                db.query(CodeChunk)
                .filter(CodeChunk.repo_name == target_repo, CodeChunk.embedding_json.isnot(None))
                .limit(500)
                .all()
            )
            scored: list[tuple[Chunk, float]] = []
            for row in rows:
                emb = row.embedding_json
                if isinstance(emb, list) and emb:
                    dist = _cosine_distance(qvec, emb)
                    scored.append((self._row_to_chunk(row), dist))
            scored.sort(key=lambda x: x[1])
            return [(c, d, i) for i, (c, d) in enumerate(scored[:top_k], start=1)]
        finally:
            db.close()

    @staticmethod
    def _row_to_chunk(row: Any) -> Chunk:
        return Chunk(
            id=row.id,
            file_path=row.file_path,
            start_line=int(row.start_line or 0),
            end_line=int(row.end_line or 0),
            type=row.chunk_type or "code_block",
            name=row.name or "",
            parent_name=row.parent_name or None,
            imports=row.imports if isinstance(row.imports, list) else [],
            code=row.code or "",
        )

    def get_chunks(self, limit: int = 500, repo_name: str | None = None) -> list[Chunk]:
        from src.db.models import CodeChunk
        from sqlalchemy.orm import sessionmaker

        target_repo = repo_name or self.repo_name
        SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        db = SessionCls()
        try:
            rows = (
                db.query(CodeChunk)
                .filter(CodeChunk.repo_name == target_repo)
                .limit(limit)
                .all()
            )
            return [self._row_to_chunk(r) for r in rows]
        finally:
            db.close()

    def delete_by_file_paths(self, file_paths: Sequence[str], repo_name: str | None = None) -> int:
        if not file_paths:
            return 0
        from src.db.models import CodeChunk
        from sqlalchemy.orm import sessionmaker

        target_repo = repo_name or self.repo_name
        SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        db = SessionCls()
        try:
            deleted = (
                db.query(CodeChunk)
                .filter(CodeChunk.repo_name == target_repo, CodeChunk.file_path.in_(list(file_paths)))
                .delete(synchronize_session=False)
            )
            db.commit()
            return int(deleted or 0)
        finally:
            db.close()

    def count(self, repo_name: str | None = None) -> int:
        from src.db.models import CodeChunk
        from sqlalchemy.orm import sessionmaker

        target_repo = repo_name or self.repo_name
        SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        db = SessionCls()
        try:
            return int(db.query(CodeChunk).filter(CodeChunk.repo_name == target_repo).count())
        finally:
            db.close()


class ChromaVectorStore(VectorStore):
    """Local-dev-only ChromaDB implementation behind the VectorStore interface."""

    def __init__(self, name: str = "repo_index", persist_path: str = DEFAULT_PERSIST_PATH) -> None:
        self.collection = get_collection(name=name, persist_path=persist_path)

    def upsert_chunks(
        self,
        chunks: Sequence[Chunk],
        embeddings: Sequence[list[float]] | None = None,
        repo_name: str | None = None,
    ) -> int:
        if not chunks:
            return 0
        kwargs: dict[str, Any] = {
            "documents": [c.code for c in chunks],
            "ids": [c.id for c in chunks],
            "metadatas": [
                {
                    "file_path": c.file_path,
                    "start_line": c.start_line,
                    "end_line": c.end_line,
                    "type": c.type,
                    "name": c.name,
                    "parent_name": c.parent_name or "",
                    "imports": json.dumps(c.imports or []),
                }
                for c in chunks
            ],
        }
        if embeddings is not None:
            kwargs["embeddings"] = [list(e) for e in embeddings]
        self.collection.upsert(**kwargs)
        return len(chunks)

    def similarity_search(
        self,
        query: str,
        top_k: int = 20,
        query_embedding: list[float] | None = None,
        repo_name: str | None = None,
    ) -> list[tuple[Chunk, float, int]]:
        results = self.collection.query(query_texts=[query], n_results=top_k)
        if not results or not results.get("documents") or not results["documents"][0]:
            return []
        out: list[tuple[Chunk, float, int]] = []
        docs = results["documents"][0]
        metas = results["metadatas"][0]
        ids = results["ids"][0]
        dists = results["distances"][0]
        for rank, (doc, meta, doc_id, dist) in enumerate(zip(docs, metas, ids, dists), start=1):
            raw_imports = meta.get("imports", "[]") if meta else "[]"
            try:
                parsed_imports = json.loads(raw_imports) if raw_imports else []
            except Exception:
                parsed_imports = []
            chunk = Chunk(
                id=doc_id,
                file_path=meta.get("file_path", ""),
                start_line=meta.get("start_line", 0),
                end_line=meta.get("end_line", 0),
                type=meta.get("type", "code_block"),
                name=meta.get("name", ""),
                code=doc,
                parent_name=meta.get("parent_name") or None,
                imports=parsed_imports,
            )
            out.append((chunk, float(dist), rank))
        return out

    def get_chunks(self, limit: int = 500, repo_name: str | None = None) -> list[Chunk]:
        from src.retrieval.retriever import collection_to_chunks

        return collection_to_chunks(self.collection)[:limit]

    def delete_by_file_paths(self, file_paths: Sequence[str], repo_name: str | None = None) -> int:
        deleted = 0
        for path in file_paths:
            existing = self.collection.get(where={"file_path": path})
            ids_to_del = existing.get("ids") or []
            if ids_to_del:
                self.collection.delete(ids=ids_to_del)
                deleted += len(ids_to_del)
        return deleted

    def count(self, repo_name: str | None = None) -> int:
        return int(self.collection.count())


def get_vector_store(repo_name: str = "repo_index") -> VectorStore:
    """
    Factory returning PgVectorStore (production default) or ChromaVectorStore (local dev only).
    """
    backend = os.getenv("VECTOR_STORE_BACKEND", "").strip().lower()
    if backend == "chroma":
        return ChromaVectorStore(name=repo_name)
    return PgVectorStore(repo_name=repo_name)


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
            if where:
                extra_filters = {k: v for k, v in where.items() if k != "file_path"}
                if extra_filters:
                    rows = [
                        r
                        for r in rows
                        if all((r.metadata_json or {}).get(k) == v for k, v in extra_filters.items())
                    ]
            return {
                "ids": [r.chunk_id for r in rows],
                "documents": [r.document for r in rows],
                "metadatas": [dict(r.metadata_json or {}) for r in rows],
            }
        finally:
            db.close()

    def upsert(
        self,
        ids: List[str],
        documents: List[str],
        metadatas: Optional[List[dict[str, Any]]] = None,
        embeddings: Optional[List[List[float]]] = None,
    ) -> None:
        self.add(ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings)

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
            existing_map: dict[str, CodeChunkVector] = {}
            chunk_ids = list(dict.fromkeys(ids))
            for start in range(0, len(chunk_ids), 200):
                batch_ids = chunk_ids[start : start + 200]
                for row in (
                    db.query(CodeChunkVector)
                    .filter(
                        CodeChunkVector.collection_name == self.name,
                        CodeChunkVector.chunk_id.in_(batch_ids),
                    )
                    .all()
                ):
                    existing_map[row.chunk_id] = row

            for cid, doc, meta, vec in zip(ids, documents, metas, vecs):
                fp = str((meta or {}).get("file_path", ""))
                vec_list = [float(v) for v in vec]
                existing = existing_map.get(cid)
                if existing:
                    existing.file_path = fp
                    existing.document = doc
                    existing.metadata_json = dict(meta or {})
                    existing.embedding_json = vec_list
                else:
                    row = CodeChunkVector(
                        collection_name=self.name,
                        chunk_id=cid,
                        file_path=fp,
                        document=doc,
                        metadata_json=dict(meta or {}),
                        embedding_json=vec_list,
                        created_at=now,
                    )
                    db.add(row)
                    existing_map[cid] = row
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
    if importlib.util.find_spec("chromadb") is None:
        return True
    if settings.is_production and not settings.chroma_host:
        return True
    return False


def get_chroma_client(persist_path: str | None = None) -> Any:
    """Return ChromaDB HttpClient if CHROMA_HOST is configured, else PersistentClient."""
    chroma_mod, _ = _load_chroma_modules()
    if chroma_mod is None:
        raise RuntimeError("chromadb is not installed (use VECTOR_STORE_BACKEND=pgvector)")
    settings = get_settings()
    if settings.chroma_host:
        return chroma_mod.HttpClient(host=settings.chroma_host, port=settings.chroma_port)
    path = persist_path or settings.chroma_persist_path
    return chroma_mod.PersistentClient(path=path)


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

    settings = get_settings()
    backend = (settings.vector_store_backend or "auto").strip().lower()
    chroma_available = importlib.util.find_spec("chromadb") is not None
    use_pgvector = (
        backend == "pgvector"
        or (
            backend != "chroma"
            and (
                not chroma_available
                or (
                    _should_use_pgvector()
                    and (persist_path is None or persist_path == settings.chroma_persist_path)
                )
            )
        )
    )
    if use_pgvector:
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

    _, ef_mod = _load_chroma_modules()
    try:
        if ef_mod is None:
            raise ImportError("chromadb embedding_functions not installed")
        ef = ef_mod.SentenceTransformerEmbeddingFunction(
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
        elif eff_fallback and ef_mod is not None:
            ef = ef_mod.DefaultEmbeddingFunction()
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
        if ef_mod is None:
            raise RuntimeError(f"Chroma DefaultEmbeddingFunction unavailable: {err}") from err
        logger.warning(
            "Embedding model '%s' unavailable locally (%s); using DefaultEmbeddingFunction because EMBEDDING_ALLOW_FALLBACK=true",
            chosen_model,
            err,
        )
        ef = ef_mod.DefaultEmbeddingFunction()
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
