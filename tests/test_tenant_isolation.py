"""Phase 4 tests: Tenant/repo isolation, collection naming, incremental indexing, and migration idempotency."""
from __future__ import annotations

from pathlib import Path

import git

from scripts.migrate_repo_index import migrate_legacy_collection
from src.indexing.indexer import index_repository
from src.indexing.repo_manager import RepositoryManager
from src.indexing.vector_store import get_collection, make_repo_collection_name
from src.retrieval.retriever import HybridRetriever


def test_collection_name_sanitization_and_length_limit():
    n1 = make_repo_collection_name("tenant/A@org.com", "owner/very-long-repository-name-that-exceeds-sixty-three-characters-easily")
    n2 = make_repo_collection_name("tenant/A@org.com", "owner/very-long-repository-name-that-exceeds-sixty-three-characters-easily")
    assert n1 == n2
    assert 3 <= len(n1) <= 63
    assert n1.startswith("repo_")


def test_tenant_isolation_identical_filenames_and_symbols(tmp_path: Path):
    persist = str(tmp_path / "chroma")
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    # Identical filename and identical function name, different secret/logic
    (repo_a / "app.py").write_text("def process_payment():\n    return 'TENANT_A_SECRET_LOGIC'\n", encoding="utf-8")
    (repo_b / "app.py").write_text("def process_payment():\n    return 'TENANT_B_SECRET_LOGIC'\n", encoding="utf-8")

    col_a = get_collection(
        name=make_repo_collection_name("tenant_a", "shared_name"),
        persist_path=persist,
        reset=True,
    )
    col_b = get_collection(
        name=make_repo_collection_name("tenant_b", "shared_name"),
        persist_path=persist,
        reset=True,
    )

    index_repository(str(repo_a), reset=True, collection=col_a, tenant_id="tenant_a", repo_id="shared_name")
    index_repository(str(repo_b), reset=True, collection=col_b, tenant_id="tenant_b", repo_id="shared_name")

    ret_a = HybridRetriever(collection=col_a)
    ret_b = HybridRetriever(collection=col_b)

    res_a = ret_a.retrieve("process_payment", top_k=5)
    res_b = ret_b.retrieve("process_payment", top_k=5)

    assert len(res_a) >= 1
    assert len(res_b) >= 1
    assert all("TENANT_A_SECRET_LOGIC" in r.chunk.code for r in res_a)
    assert all("TENANT_B_SECRET_LOGIC" not in r.chunk.code for r in res_a)
    assert all("TENANT_B_SECRET_LOGIC" in r.chunk.code for r in res_b)
    assert all("TENANT_A_SECRET_LOGIC" not in r.chunk.code for r in res_b)


def test_incremental_indexing_on_head_change(tmp_path: Path):
    repo_dir = tmp_path / "git_repo"
    repo_dir.mkdir()
    r = git.Repo.init(repo_dir)
    r.config_writer().set_value("user", "name", "Test").release()
    r.config_writer().set_value("user", "email", "test@example.com").release()

    (repo_dir / "mod.py").write_text("def v1():\n    return 1\n", encoding="utf-8")
    r.index.add(["mod.py"])
    c1 = r.index.commit("initial")

    mgr = RepositoryManager(
        db_path=str(tmp_path / "jobs.db"),
        persist_path=str(tmp_path / "chroma"),
    )
    rec1 = mgr.ensure_indexed("t1", "myrepo", local_path=str(repo_dir), background=False)
    assert rec1["index_status"] == "ready"
    assert rec1["last_indexed_commit"] == c1.hexsha

    # Commit a change -> HEAD differs from last_indexed_commit
    (repo_dir / "mod.py").write_text("def v2():\n    return 2\n", encoding="utf-8")
    r.index.add(["mod.py"])
    c2 = r.index.commit("second")

    rec2 = mgr.ensure_indexed("t1", "myrepo", local_path=str(repo_dir), background=False)
    assert rec2["index_status"] == "ready"
    assert rec2["last_indexed_commit"] == c2.hexsha


def test_migration_idempotency(tmp_path: Path):
    persist = str(tmp_path / "chroma_mig")
    legacy = get_collection(name="repo_index", persist_path=persist, reset=True)
    legacy.add(
        ids=["id1", "id2"],
        documents=["def f1(): pass", "def f2(): pass"],
        metadatas=[{"file_path": "a.py"}, {"file_path": "b.py"}],
    )

    r1 = migrate_legacy_collection(tenant_id="t_mig", repo_id="r_mig", persist_path=persist)
    r2 = migrate_legacy_collection(tenant_id="t_mig", repo_id="r_mig", persist_path=persist)

    assert r1["status"] == "completed"
    assert r1["migrated"] == 2
    assert r2["migrated"] == 2
    target = get_collection(name=make_repo_collection_name("t_mig", "r_mig"), persist_path=persist)
    assert target.count() == 2
