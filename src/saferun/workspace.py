"""The file side of a workspace, as the undo engine and exporter see it.

A Sandbox satisfies this protocol; so does HostDir, which is a directory on
the host where a run's changes are applied or undone after the sandbox is gone.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from saferun.sandbox.base import normalize_path, sha256_bytes

SKIP_DIRS = {".git", ".saferun", "__pycache__", ".venv", "node_modules"}


@runtime_checkable
class Workspace(Protocol):
    def read_file(self, path: str) -> bytes: ...
    def write_file(self, path: str, data: bytes) -> None: ...
    def remove(self, path: str) -> None: ...
    def mkdir(self, path: str) -> None: ...
    def exists(self, path: str) -> bool: ...
    def list_files(self) -> dict[str, str]: ...
    def list_dirs(self) -> set[str]: ...


class HostDir:
    """A directory on the host, with the same file API as a sandbox."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _p(self, path: str) -> Path:
        rel = normalize_path(path)
        return self.root / rel if rel else self.root

    def _skip(self, p: Path) -> bool:
        return any(part in SKIP_DIRS for part in p.relative_to(self.root).parts)

    def read_file(self, path: str) -> bytes:
        return self._p(path).read_bytes()

    def write_file(self, path: str, data: bytes) -> None:
        target = self._p(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def remove(self, path: str) -> None:
        target = self._p(path)
        if target.is_dir():
            target.rmdir()
        elif target.exists():
            target.unlink()

    def mkdir(self, path: str) -> None:
        self._p(path).mkdir(parents=True, exist_ok=True)

    def exists(self, path: str) -> bool:
        return self._p(path).exists()

    def list_files(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and not self._skip(p):
                out[p.relative_to(self.root).as_posix()] = sha256_bytes(p.read_bytes())
        return out

    def list_dirs(self) -> set[str]:
        return {
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_dir() and not self._skip(p)
        }


def copy_tree(src: Workspace, dst: Workspace) -> int:
    """Copy every file (and empty directory) from one workspace to another."""
    for d in sorted(src.list_dirs(), key=lambda p: p.count("/")):
        dst.mkdir(d)
    files = src.list_files()
    for path in files:
        dst.write_file(path, src.read_file(path))
    return len(files)
