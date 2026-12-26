"""Sandbox backends: process (fast, no isolation), docker, firecracker (stub)."""

from __future__ import annotations

from pathlib import Path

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
from .process import ProcessSandbox

BACKENDS: dict[str, type[Sandbox]] = {
    "process": ProcessSandbox,
    "docker": DockerSandbox,
    "firecracker": FirecrackerSandbox,
}


def create_sandbox(config: SandboxConfig, root: Path | None = None) -> Sandbox:
    cls = BACKENDS.get(config.backend)
    if cls is None:
        raise SandboxError(f"unknown backend {config.backend!r}; known: {sorted(BACKENDS)}")
    if cls is ProcessSandbox:
        return ProcessSandbox(config, root=root)
    return cls(config)


def sandbox_from_snapshot(
    snapshot: SnapshotRef, config: SandboxConfig | None = None, root: Path | None = None
) -> Sandbox:
    if snapshot.backend == "process":
        return ProcessSandbox.from_snapshot(snapshot, config=config, root=root)
    if snapshot.backend == "docker":
        return DockerSandbox.from_snapshot(snapshot, config=config)
    raise SandboxError(f"cannot restore snapshot for backend {snapshot.backend!r}")


__all__ = [
    "BACKENDS",
    "DockerSandbox",
    "ExecResult",
    "FirecrackerSandbox",
    "ProcessSandbox",
    "Sandbox",
    "SandboxConfig",
    "SandboxError",
    "SnapshotRef",
    "create_sandbox",
    "docker_available",
    "normalize_path",
    "sandbox_from_snapshot",
    "sha256_bytes",
]
