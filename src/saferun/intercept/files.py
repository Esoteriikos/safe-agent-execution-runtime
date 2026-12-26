"""File interception: a watcher that diffs the workspace, and tools built on it."""

from __future__ import annotations

import fnmatch
from collections.abc import Callable

from saferun.journal import FileAction, Journal
from saferun.sandbox import Sandbox, normalize_path

# Sidecar files of SQLite databases change on their own; the db wrapper records
# those changes as statements instead.
DEFAULT_IGNORE = ("*.sqlite-journal", "*.sqlite-wal", "*.sqlite-shm", "*-journal", "*-wal", "*-shm")


class WorkspaceWatcher:
    """Knows the last seen state of the workspace and records what changed.

    Every file's content is put in the content store when first seen, so the
    "before" content of any later change is always available for undo.
    """

    def __init__(
        self,
        sandbox: Sandbox,
        journal: Journal,
        run_id: str,
        ignore: tuple[str, ...] = DEFAULT_IGNORE,
    ) -> None:
        self.sandbox = sandbox
        self.journal = journal
        self.run_id = run_id
        self.ignore = tuple(ignore)
        self.files: dict[str, str] = {}
        self.dirs: set[str] = set()

    def ignored(self, path: str) -> bool:
        return any(
            fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(path + "/", pat) for pat in self.ignore
        )

    def add_ignore(self, *patterns: str) -> None:
        self.ignore = self.ignore + tuple(normalize_path(p) for p in patterns)

    def _scan(self) -> tuple[dict[str, str], set[str]]:
        files = {p: h for p, h in self.sandbox.list_files().items() if not self.ignored(p)}
        dirs = {d for d in self.sandbox.list_dirs() if not self.ignored(d)}
        return files, dirs

    def _store(self, files: dict[str, str]) -> None:
        for path, digest in files.items():
            if not self.journal.store.has(digest):
                data = self.sandbox.read_file(path)
                self.journal.store.put(data)

    def sync(self) -> None:
        """Take the current workspace as the known state without recording."""
        self.files, self.dirs = self._scan()
        self._store(self.files)

    def record_changes(self, step: int) -> list[FileAction]:
        """Diff the workspace against the known state and journal every change."""
        files, dirs = self._scan()
        actions: list[FileAction] = []
        for d in sorted(dirs - self.dirs, key=lambda p: (p.count("/"), p)):
            actions.append(FileAction(path=d, op="mkdir"))
        for path in sorted(set(files) & set(self.files)):
            if files[path] != self.files[path]:
                actions.append(
                    FileAction(
                        path=path,
                        op="modify",
                        before_hash=self.files[path],
                        after_hash=files[path],
                    )
                )
        for path in sorted(set(files) - set(self.files)):
            actions.append(FileAction(path=path, op="create", after_hash=files[path]))
        for path in sorted(set(self.files) - set(files)):
            actions.append(FileAction(path=path, op="delete", before_hash=self.files[path]))
        for d in sorted(self.dirs - dirs, key=lambda p: (-p.count("/"), p)):
            actions.append(FileAction(path=d, op="rmdir"))
        self._store(files)
        for action in actions:
            self.journal.record(self.run_id, step, action, reversible=True)
        self.files, self.dirs = files, dirs
        return actions


class FileTools:
    """File operations an agent can call. Each one is journaled through the watcher."""

    def __init__(self, watcher: WorkspaceWatcher, step: Callable[[str, str], int]) -> None:
        self.watcher = watcher
        self.sandbox = watcher.sandbox
        self._step = step

    def write_file(self, path: str, content: str | bytes) -> str:
        data = content.encode() if isinstance(content, str) else content
        step = self._step("write_file", path)
        self.sandbox.write_file(path, data)
        self.watcher.record_changes(step)
        return f"wrote {len(data)} bytes to {normalize_path(path)}"

    def append_file(self, path: str, content: str | bytes) -> str:
        data = content.encode() if isinstance(content, str) else content
        step = self._step("append_file", path)
        existing = self.sandbox.read_file(path) if self.sandbox.exists(path) else b""
        self.sandbox.write_file(path, existing + data)
        self.watcher.record_changes(step)
        return f"appended {len(data)} bytes to {normalize_path(path)}"

    def delete_file(self, path: str) -> str:
        step = self._step("delete_file", path)
        self.sandbox.remove(path)
        self.watcher.record_changes(step)
        return f"deleted {normalize_path(path)}"

    def make_dir(self, path: str) -> str:
        step = self._step("make_dir", path)
        self.sandbox.mkdir(path)
        self.watcher.record_changes(step)
        return f"created directory {normalize_path(path)}"

    def move_file(self, src: str, dst: str) -> str:
        step = self._step("move_file", f"{src} -> {dst}")
        data = self.sandbox.read_file(src)
        self.sandbox.write_file(dst, data)
        self.sandbox.remove(src)
        self.watcher.record_changes(step)
        return f"moved {normalize_path(src)} to {normalize_path(dst)}"

    def read_file(self, path: str) -> str:
        return self.sandbox.read_file(path).decode("utf-8", "replace")

    def list_files(self) -> list[str]:
        return sorted(self.sandbox.list_files())
