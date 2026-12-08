"""Repository Management Router — tenant-scoped registration and automatic indexing."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.api.services.auth_service import get_tenant_id
from src.api.services.path_guard import resolve_safe_workspace_path
from src.indexing.repo_manager import RepositoryManager

router = APIRouter(tags=["Repositories"])


class RegisterRepoRequest(BaseModel):
    repo_id: str
    source_url: str = ""
    default_branch: str = "main"
    local_path: Optional[str] = None
    auto_index: bool = True


@router.post("/repos/register")
def register_repo(
    request: RegisterRepoRequest,
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    local_path = (
        str(resolve_safe_workspace_path(request.local_path)) if request.local_path else None
    )
    mgr = RepositoryManager()
    rec = mgr.register_repo(
        tenant_id=tenant_id,
        repo_id=request.repo_id,
        source_url=request.source_url,
        default_branch=request.default_branch,
        local_path=local_path,
    )
    if request.auto_index and local_path:
        rec = mgr.ensure_indexed(
            tenant_id=tenant_id,
            repo_id=request.repo_id,
            local_path=local_path,
            background=True,
        )
    return rec


@router.get("/repos")
def list_repos(tenant_id: str = Depends(get_tenant_id)) -> Dict[str, Any]:
    mgr = RepositoryManager()
    return {"tenant_id": tenant_id, "repos": mgr.list_repos(tenant_id)}


@router.post("/repos/{repo_id}/index")
def index_repo(
    repo_id: str,
    force_full: bool = False,
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    mgr = RepositoryManager()
    rec = mgr.get_repo(tenant_id, repo_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Repository '{repo_id}' not found for tenant.")
    if rec.get("local_path"):
        resolve_safe_workspace_path(rec["local_path"])
    return mgr.ensure_indexed(
        tenant_id=tenant_id,
        repo_id=repo_id,
        background=True,
        force_full=force_full,
    )
