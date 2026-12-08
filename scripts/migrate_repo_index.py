"""
Idempotent migration script: copies chunks from the legacy shared `"repo_index"`
ChromaDB collection into a tenant- and repo-scoped collection `repo_{tenant_id}_{repo_id}`.

Usage:
    python scripts/migrate_repo_index.py --tenant-id default --repo-id my_repo
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.indexing.vector_store import get_chroma_client, get_collection, make_repo_collection_name


def migrate_legacy_collection(
    tenant_id: str = "default",
    repo_id: str = "default",
    source_collection: str = "repo_index",
    persist_path: str | None = None,
) -> dict[str, int | str]:
    """Idempotently copy all documents/metadatas/ids from `source_collection` to scoped target."""
    client = get_chroma_client(persist_path=persist_path)
    target_name = make_repo_collection_name(tenant_id, repo_id)

    try:
        src = client.get_collection(name=source_collection)
    except Exception:
        return {"status": "skipped", "reason": f"Source collection '{source_collection}' not found.", "migrated": 0, "target_collection": target_name}

    data = src.get()
    ids = data.get("ids") or []
    docs = data.get("documents") or []
    metas = data.get("metadatas") or []
    if not ids:
        return {"status": "skipped", "reason": "Source collection is empty.", "migrated": 0, "target_collection": target_name}

    src_meta = getattr(src, "metadata", None) or {}
    target = get_collection(name=target_name, persist_path=persist_path)
    target.upsert(ids=ids, documents=docs, metadatas=metas)
    needs_reindex = not bool(src_meta.get("embedding_model"))
    return {
        "status": "needs_reindex" if needs_reindex else "completed",
        "migrated": len(ids),
        "target_collection": target_name,
        "needs_reindex": needs_reindex,
        "reason": "Legacy source collection lacked embedding_model metadata; reindex recommended." if needs_reindex else "Embedding provenance verified.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate legacy repo_index to tenant/repo scoped collection.")
    parser.add_argument("--tenant-id", default="default")
    parser.add_argument("--repo-id", default="default")
    parser.add_argument("--source", default="repo_index")
    parser.add_argument("--persist-path", default=None)
    args = parser.parse_args()
    res = migrate_legacy_collection(
        tenant_id=args.tenant_id,
        repo_id=args.repo_id,
        source_collection=args.source,
        persist_path=args.persist_path,
    )
    print(res)
