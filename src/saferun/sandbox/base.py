"""The sandbox interface every backend implements.

A sandbox owns one workspace directory. The journal, undo engine, secret
broker and agent loop only ever talk to this interface, so they work the
same on every backend.
"""

from __future__ import annotations

import hashlib
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import PurePosixPath


class SandboxError(RuntimeError):
    """Raised when a backend cannot perform an operation."""


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


@dataclass(frozen=True)
class SnapshotRef:
    """Where a snapshot lives. Interpreted by the backend that made it."""

    backend: str
    ref: str
    sandbox_id: str


@dataclass
class SandboxConfig:
    backend: str = "firecracker"
    image: str = "alpine:3.20"
    network: str = "none"
    timeout_s: float = 120.0
    env: dict[str, str] = field(default_factory=dict)


def new_id(prefix: str = "sb") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_path(path: str) -> str:
    """Workspace-relative POSIX path with no leading slash and no escapes."""
    p = PurePosixPath(path.replace("\\", "/"))
    parts = [part for part in p.parts if part not in ("", "/", ".")]
    if any(part == ".." for part in parts):
        raise SandboxError(f"path escapes the workspace: {path!r}")
    return "/".join(parts)


class Sandbox(ABC):
    """One isolated workspace plus a way to run commands in it."""

    name = "abstract"

    def __init__(self, config: SandboxConfig | None = None, sandbox_id: str | None = None) -> None:
        self.config = config or SandboxConfig()
        self.id = sandbox_id or new_id()
        self.paused = False
        self.started = False

    # ----- lifecycle ---------------------------------------------------
    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def exec(self, cmd: str | list[str], timeout_s: float | None = None) -> ExecResult: ...

    @abstractmethod
    def pause(self) -> None: ...

    @abstractmethod
    def resume(self) -> None: ...

    @abstractmethod
    def snapshot(self) -> SnapshotRef: ...

    @abstractmethod
    def fork(self, snapshot: SnapshotRef | None = None) -> Sandbox: ...

    @abstractmethod
    def destroy(self) -> None: ...

    @classmethod
    @abstractmethod
    def from_snapshot(cls, snapshot: SnapshotRef, config: SandboxConfig | None = None) -> Sandbox:
        """Start a new sandbox whose workspace is the snapshot's content."""

    # ----- workspace files -------------------------------------------
    @abstractmethod
    def read_file(self, path: str) -> bytes: ...

    @abstractmethod
    def write_file(self, path: str, data: bytes) -> None: ...

    @abstractmethod
    def remove(self, path: str) -> None:
        """Remove a file or an empty directory."""

    @abstractmethod
    def mkdir(self, path: str) -> None: ...

    @abstractmethod
    def exists(self, path: str) -> bool: ...

    @abstractmethod
    def list_files(self) -> dict[str, str]:
        """Every file in the workspace as {relative posix path: sha256}."""

    @abstractmethod
    def list_dirs(self) -> set[str]:
        """Every directory in the workspace, relative posix paths."""

    # ----- helpers ---------------------------------------------------
    def _check_running(self) -> None:
        if not self.started:
            raise SandboxError(f"sandbox {self.id} is not started")
        if self.paused:
            raise SandboxError(f"sandbox {self.id} is paused")

    def __enter__(self) -> Sandbox:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.destroy()
