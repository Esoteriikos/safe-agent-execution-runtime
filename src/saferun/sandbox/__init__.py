"""Sandbox backends: firecracker (microVM, primary) and docker (container)."""

from __future__ import annotations

from .base import (
    ExecResult,
    Sandbox,
    SandboxConfig,
    SandboxError,
    SnapshotRef,
    normalize_path,
    sha256_bytes,
)
from .docker import DockerSandbox, docker_available
from .firecracker import FirecrackerSandbox
from .identity import PROBE_FIELDS, Identity, compare_forks, shared_fields

BACKENDS: dict[str, type[Sandbox]] = {
    "firecracker": FirecrackerSandbox,
    "docker": DockerSandbox,
}


def create_sandbox(config: SandboxConfig) -> Sandbox:
    cls = BACKENDS.get(config.backend)
    if cls is None:
        raise SandboxError(f"unknown backend {config.backend!r}; known: {sorted(BACKENDS)}")
    return cls(config)


def sandbox_from_snapshot(snapshot: SnapshotRef, config: SandboxConfig | None = None) -> Sandbox:
    cls = BACKENDS.get(snapshot.backend)
    if cls is None:
        raise SandboxError(f"cannot restore snapshot for backend {snapshot.backend!r}")
    return cls.from_snapshot(snapshot, config=config)


__all__ = [
    "BACKENDS",
    "DockerSandbox",
    "ExecResult",
    "FirecrackerSandbox",
    "Identity",
    "PROBE_FIELDS",
    "Sandbox",
    "SandboxConfig",
    "SandboxError",
    "SnapshotRef",
    "compare_forks",
    "create_sandbox",
    "docker_available",
    "normalize_path",
    "sandbox_from_snapshot",
    "sha256_bytes",
    "shared_fields",
]
