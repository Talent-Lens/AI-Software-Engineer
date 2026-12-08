"""
Single source of truth for the CodeGuardian 8-node LangGraph pipeline specification.
"""
from __future__ import annotations

from typing import Any, Dict, List

PIPELINE_SPEC_VERSION = "1.0"

MAX_REVIEW_ATTEMPTS = 3
MAX_TEST_ATTEMPTS = 2
MAX_REPAIR_ATTEMPTS = 2

PIPELINE_NODES: List[Dict[str, Any]] = [
    {
        "id": "context",
        "label": "Context",
        "description": "Resolve imports + retrieve repo context",
        "order": 1,
        "conditional": False,
    },
    {
        "id": "detect",
        "label": "Detect",
        "description": "Find bugs, cite exact lines",
        "order": 2,
        "conditional": False,
        "max_attempts": MAX_REVIEW_ATTEMPTS,
    },
    {
        "id": "review",
        "label": "Review",
        "description": "Validate citations and patch; approved / rejected / unreviewed",
        "order": 3,
        "conditional": False,
    },
    {
        "id": "security",
        "label": "Security",
        "description": "SAST + patched-file scan",
        "order": 4,
        "conditional": False,
    },
    {
        "id": "generate_tests",
        "label": "Generate Tests",
        "description": "Generate targeted pytest suite for original code",
        "order": 5,
        "conditional": False,
        "max_attempts": MAX_TEST_ATTEMPTS,
    },
    {
        "id": "sandbox",
        "label": "Sandbox",
        "description": "Original vs patched in isolated container",
        "order": 6,
        "conditional": False,
    },
    {
        "id": "analyze_results",
        "label": "Analyze Results",
        "description": "Classify outcome",
        "order": 7,
        "conditional": False,
    },
    {
        "id": "prepare_repair",
        "label": "Prepare Repair",
        "description": "Conditional loop back to Detect, max 2",
        "order": 8,
        "conditional": True,
        "max_attempts": MAX_REPAIR_ATTEMPTS,
    },
]


def get_pipeline_spec() -> Dict[str, Any]:
    """Return the canonical pipeline specification consumed by the UI and tests."""
    return {
        "version": PIPELINE_SPEC_VERSION,
        "node_count": len(PIPELINE_NODES),
        "max_review_attempts": MAX_REVIEW_ATTEMPTS,
        "max_test_attempts": MAX_TEST_ATTEMPTS,
        "max_repair_attempts": MAX_REPAIR_ATTEMPTS,
        "nodes": [dict(node) for node in PIPELINE_NODES],
    }
