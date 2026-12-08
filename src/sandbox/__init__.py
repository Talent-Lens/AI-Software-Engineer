"""
Sandbox Execution Module — isolated Docker container execution environment for unit tests.
"""

from src.sandbox.runner import (
    SANDBOX_IMAGE,
    SANDBOX_SECURITY_PROFILE,
    check_docker_available,
    ensure_sandbox_image,
    execute_tests_in_sandbox,
)

__all__ = [
    "execute_tests_in_sandbox",
    "check_docker_available",
    "ensure_sandbox_image",
    "SANDBOX_IMAGE",
    "SANDBOX_SECURITY_PROFILE",
]
