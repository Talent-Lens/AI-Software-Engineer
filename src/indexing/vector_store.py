"""
VectorStore Abstraction: Hosted Supabase pgvector (Production) & Lazy ChromaDB (Local Dev Only).

ChromaDB is NEVER imported at module level or in production unless explicitly requested
via VECTOR_STORE_BACKEND=chroma, keeping production memory well below Render's 512 MB limit.
"""
from __future__ import annotations

import json
import logging
import math
import os
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Sequence, cast

from sqlalchemy import text

from src.schema import Chunk

logger = logging.getLogger("ai_engineer.indexing.vector_store")

DEFAULT_EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "all-MiniLM-L6-v2")
FALLBACK_EMBEDDING_MODEL = "all-MiniLM-L6-v2"
DEFAULT_PERSIST_PATH = os.getenv("CHROMA_PERSIST_PATH", "./chroma_db")


class GeminiEmbeddingFunction:
    """
    ChromaDB-compatible EmbeddingFunction backed by the Gemini Embedding API.
    Implements name(), get_config(), and build_from_config() required by ChromaDB >= 1.0.
    """

    def __init__(self, model_name: str = "text-embedding-004", api_key: str | None = None) -> None:
        self.model_name = model_name
        self.api_key = api_key

    @staticmethod
    def name() -> str:
        return "gemini_embedding_function"

    def get_config(self) -> Dict[str, Any]:
        return {"model_name": self.model_name}

    @staticmethod
    def build_from_config(config: Dict[str, Any]) -> "GeminiEmbeddingFunction":
        return GeminiEmbeddingFunction(model_name=str(config.get("model_name", "text-embedding-004")))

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


def get_collection(
    name: str = "code_snippets",
    persist_path: str = DEFAULT_PERSIST_PATH,
    reset: bool = False,
    model_name: str | None = None,
) -> Any:
    """
    Legacy local-dev helper returning a ChromaDB collection (lazy-imports chromadb).
    """
    import chromadb
    from chromadb.utils import embedding_functions

    client = chromadb.PersistentClient(path=persist_path)

    if reset:
        try:
            client.delete_collection(name)
        except Exception:
            pass

    chosen_model = model_name or DEFAULT_EMBEDDING_MODEL

    sentence_transformer_ef = None
    try:
        sentence_transformer_ef = embedding_functions.SentenceTransformerEmbeddingFunction(
            model_name=chosen_model
        )
    except Exception:
        try:
            sentence_transformer_ef = embedding_functions.SentenceTransformerEmbeddingFunction(
                model_name=FALLBACK_EMBEDDING_MODEL
            )
        except Exception:
            sentence_transformer_ef = embedding_functions.DefaultEmbeddingFunction()

    return client.get_or_create_collection(
        name=name, embedding_function=cast(Any, sentence_transformer_ef)
    )
