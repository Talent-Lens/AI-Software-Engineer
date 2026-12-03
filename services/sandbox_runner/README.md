# CodeGuardian Sandbox Runner (Reference Implementation)

> **WARNING: REFERENCE IMPLEMENTATION — NOT PRODUCTION-HARDENED.**

This service implements the HTTP contract expected by `RemoteBackend` (`GET /health`, `POST /run`).

## Isolation Matrix

| Capability | Provided by Reference Runner? | Notes |
|---|---|---|
| Bearer token auth (`SANDBOX_RUNNER_TOKEN`) | **Yes** | Constant-time `hmac.compare_digest` check |
| Request size, file count, path traversal, timeout caps | **Yes** | `MAX_FILES=30`, `MAX_TOTAL_BYTES=512KB`, `MAX_TIMEOUT=30s` |
| Per-request isolated temp workspace & cleanup | **Yes** | `TemporaryDirectory(prefix="cg_remote_ws_")` |
| Stripped subprocess environment | **Yes** | Only `PATH`, `PYTHONPATH` (+ Windows system vars if needed) |
| Kernel / VM isolation (gVisor / Firecracker) | **No** | Runs `pytest` as a child process inside the runner container |
| Per-request network namespace (`--network=none`) | **No** | Must be enforced at the container/pod/VM runtime layer |
| Per-request cgroups / seccomp / PID limits | **No** | Must be enforced by the orchestrator / container runtime |

## Production Hardening Checklist
- [ ] Deploy inside **gVisor (`runsc`)**, **Firecracker microVMs**, or ephemeral Cloud Run / Fargate tasks with `--network=none` at the runtime boundary.
- [ ] Run as **non-root user** (`USER 1000:1000` in Dockerfile) with a **read-only root filesystem** (`--read-only`) and in-memory `/tmp`.
- [ ] Apply a strict **seccomp profile** and `pids_limit` / memory / CPU cgroup caps.
- [ ] Use **per-request ephemeral containers** or microVMs rather than long-lived shared worker processes.
- [ ] Enforce **API gateway rate limiting** and TLS termination (`https://`) in front of the runner.
- [ ] Manage `SANDBOX_RUNNER_TOKEN` / `SANDBOX_REMOTE_TOKEN` via a secrets manager (never in source or logs).
