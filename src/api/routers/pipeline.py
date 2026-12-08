"""Pipeline Specification Router — exposes the canonical LangGraph node spec."""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter

from pipeline_spec import get_pipeline_spec

router = APIRouter(tags=["Pipeline"])


@router.get("/pipeline/spec")
async def get_pipeline_spec_endpoint() -> Dict[str, Any]:
    """Return the canonical pipeline node specification."""
    return get_pipeline_spec()
