"""Content-addressed store for file contents, keyed by sha256."""

from __future__ import annotations

import uuid
from pathlib import Path

from saferun.sandbox.base import sha256_bytes


class ContentStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, digest: str) -> Path:
        return self.root / digest[:2] / digest

    def has(self, digest: str) -> bool:
        return self._path(digest).exists()

    def put(self, data: bytes) -> str:
        digest = sha256_bytes(data)
        target = self._path(digest)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            # A private temp name: two runs may store the same content at once.
            tmp = target.with_name(f"{digest}.{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(data)
            try:
                tmp.replace(target)
            except OSError:
                # another writer won the rename with identical bytes
                tmp.unlink(missing_ok=True)
                if not target.exists():
                    raise
        return digest

    def get(self, digest: str) -> bytes:
        target = self._path(digest)
        if not target.exists():
            raise KeyError(f"content {digest} is not in the store")
        return target.read_bytes()

    def size_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())
