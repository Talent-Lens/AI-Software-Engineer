"""SandboxBackend interface and typed SandboxSpec / SandboxResult models."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class SandboxSpec(BaseModel):
    """Specification for executing a test suite against a target file + dependencies."""

    source_filepath: str
    test_code: str
    sandbox_filename: Optional[str] = None
    repo_root: Optional[str] = None
    target_relpath: Optional[str] = None
    dependency_files: List[str] = Field(default_factory=list)
    timeout_seconds: int = 30
    # Optional override map of relpath -> file contents (used for patched file or in-memory deps)
    file_overrides: Dict[str, str] = Field(default_factory=dict)


class SandboxResult(BaseModel):
    """Normalized sandbox execution result."""

    status: str  # "PASSED" | "FAILED" | "ERROR" | "TIMEOUT" | "SKIPPED"
    exit_code: int = -1
    passed_count: int = 0
    failed_count: int = 0
    duration: float = 0.0
    stdout: str = ""
    stderr: str = ""
    error_traceback: Optional[str] = None
    executed_in_container: bool = False
    cleanup_verified: bool = True
    is_infra_error: bool = False
    backend: str = "docker"
    security_profile: Dict[str, Any] = Field(default_factory=dict)

    def to_legacy_dict(self) -> Dict[str, Any]:
        return self.model_dump()


class SandboxBackend(ABC):
    """Abstract base class for isolated test execution backends."""

    name: str = "base"

    @abstractmethod
    def health_check(self) -> Dict[str, Any]:
        """Return {'available': bool, 'backend': str, 'reason': str}."""

    @abstractmethod
    def run(self, spec: SandboxSpec) -> SandboxResult:
        """Execute `spec` in an isolated environment and return SandboxResult."""
