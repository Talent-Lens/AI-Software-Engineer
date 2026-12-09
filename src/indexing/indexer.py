"""
Repository Indexer Module — Full & Incremental Indexing Interfaces.
Tasks: TASK-R1, TASK-R3, TASK-R5
"""
from __future__ import annotations

import json
import os
from typing import Any
from src.indexing.chunker import chunk_file
from src.indexing.git_indexer import GitIncrementalIndexer, SUPPORTED_EXTENSIONS
from src.indexing.vector_store import get_collection, make_repo_collection_name


_SKIP_DIRS = {
    "venv",
    ".venv",
    "env",
    "node_modules",
    ".git",
    "__pycache__",
    "chroma_db",
    "dist",
    "build",
    "benchmarks_research",
}


def get_repository_files(folder_path: str) -> list[str]:
    """Finds all supported source code files in a folder path."""
    repo_files = []
    for root, dirs, files in os.walk(folder_path):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in SUPPORTED_EXTENSIONS:
                repo_files.append(os.path.join(root, f))
    return repo_files


def index_repository(
    folder_path: str,
    reset: bool = True,
    collection_name: str | None = None,
    tenant_id: str = "default",
    repo_id: str | None = None,
    collection: Any | None = None,
) -> Any:
    """
    Performs full repository indexing from scratch into a tenant/repo-scoped collection.
    """
    eff_repo_id = repo_id or os.path.basename(os.path.abspath(folder_path)) or "default"
    eff_col_name = collection_name or make_repo_collection_name(tenant_id, eff_repo_id)
    collection = collection or get_collection(name=eff_col_name, reset=reset)
    repo_files = get_repository_files(folder_path)

    all_chunks = []
    for path in repo_files:
        try:
            chunks = chunk_file(path)
            # Store relative file path in metadata
            rel_path = os.path.relpath(path, folder_path).replace("\\", "/")
            for c in chunks:
                c.file_path = rel_path
            all_chunks.extend(chunks)
        except Exception as e:
            print(f"Skipped {path}: {e}")

    if not all_chunks:
        print("No chunks found.")
        return collection

    collection.add(
        documents=[c.code for c in all_chunks],
        ids=[c.id for c in all_chunks],
        metadatas=[
            {
                "file_path": c.file_path,
                "start_line": c.start_line,
                "end_line": c.end_line,
                "type": c.type,
                "name": c.name,
                "parent_name": c.parent_name or "",
                "imports": json.dumps(c.imports),
            }
            for c in all_chunks
        ],
    )
    print(f"Indexed {len(all_chunks)} chunks from {len(repo_files)} files.")
    return collection


def index_repository_incremental(
    folder_path: str,
    since_commit: str | None = None,
    collection_name: str | None = None,
    collection: Any | None = None,
    retriever: Any | None = None,
    tenant_id: str = "default",
    repo_id: str | None = None,
) -> dict[str, Any]:
    """
    Performs incremental repository re-indexing using Git diffs.
    Only updates modified, added, deleted, or renamed files.
    """
    eff_repo_id = repo_id or os.path.basename(os.path.abspath(folder_path)) or "default"
    eff_col_name = collection_name or make_repo_collection_name(tenant_id, eff_repo_id)
    indexer = GitIncrementalIndexer(
        repo_path=folder_path,
        collection=collection,
        collection_name=eff_col_name,
    )
    return indexer.index_incremental(since_commit=since_commit, retriever=retriever)


def search(collection: Any, query: str, n_results: int = 5) -> None:
    """Helper CLI search function for testing collection results."""
    results = collection.query(query_texts=[query], n_results=n_results)
    if not results or not results.get("documents") or not results["documents"][0]:
        print("No results found.")
        return

    for doc, meta, dist in zip(
        results["documents"][0], results["metadatas"][0], results["distances"][0]
    ):
        parent_info = f" (in {meta['parent_name']})" if meta.get("parent_name") else ""
        print(
            f"\n[{meta['type']}] {meta['name']}{parent_info} — {meta['file_path']} "
            f"(lines {meta['start_line']}-{meta['end_line']}, distance={dist:.3f})"
        )
        print(doc[:200], "...")


__all__ = [
    "get_repository_files",
    "index_repository",
    "index_repository_incremental",
    "search",
    "SUPPORTED_EXTENSIONS",
]