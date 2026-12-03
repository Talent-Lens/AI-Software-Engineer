# CodeGuardian Sandbox Runner (Reference Implementation)

> **WARNING: REFERENCE IMPLEMENTATION — NOT PRODUCTION-HARDENED.**

This service implements the HTTP contract expected by `RemoteBackend` (`GET /health`, `POST /run`).

## What Isolation It Provides
- Bearer token authentication (`SANDBOX_RUNNER_TOKEN`)
- Path traversal validation and payload size/file-count/timeout caps
- Per-request isolated temporary workspace (`TemporaryDirectory`) with automatic cleanup
- Stripped environment variables (`PATH`, `PYTHONPATH` only) when invoking `pytest`

## What Isolation It Does NOT Provide
- **No kernel/VM sandbox boundary**: In standalone mode, tests run in a child Python process inside the runner container.
- **No per-execution cgroups/seccomp/network namespace** unless the runner itself is deployed inside a hardened runtime.

## Hardening for Production Deployment
1. Run this service inside **gVisor (`runsc`)**, **Firecracker microVMs**, or ephemeral **Cloud Run / Fargate** tasks with `--network=none` at the pod/VM level.
2. Terminate TLS (HTTPS) in front of the runner and set `SANDBOX_REMOTE_TOKEN` to a strong secret.
3. Enforce read-only rootfs and `pids_limit` at the container/VM orchestrator layer.
