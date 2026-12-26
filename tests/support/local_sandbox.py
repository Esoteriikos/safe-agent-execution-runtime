"""Test double for the Sandbox interface: a subprocess in a temporary directory.

It isolates nothing but the working directory and the environment. It exists
so the journal, undo engine, broker and agent loop can be tested on any
machine without a VM or a container. It lives under tests/ on purpose and is
not part of the product.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from saferun.sandbox.base import (
    ExecResult,
    Identity,
    Sandbox,
    SandboxConfig,
    SandboxError,
    SnapshotRef,
    new_id,
    normalize_path,
    sha256_bytes,
)

# Variables the subprocess is allowed to inherit from the host. Everything
# else is dropped so host secrets never reach commands in the sandbox.
_INHERIT = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    # Windows needs these to locate system DLLs and expand registry paths.
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
)


def restricted_env(
    workdir: Path, extra: dict[str, str] | None = None, home: Path | None = None
) -> dict[str, str]:
    """An allowlisted environment. HOME and temp dirs point at a scratch dir
    outside the workspace so interpreters do not litter it with caches."""
    scratch = str(home or workdir)
    env: dict[str, str] = {}
    for key in _INHERIT:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["HOME"] = env["USERPROFILE"] = scratch
    env["APPDATA"] = env["LOCALAPPDATA"] = scratch
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = scratch
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["SAFERUN_SANDBOX"] = "local"
    if extra:
        env.update(extra)
    return env


class LocalSandbox(Sandbox):
    name = "local"

    def __init__(
        self,
        config: SandboxConfig | None = None,
        sandbox_id: str | None = None,
        root: Path | None = None,
        workdir: Path | None = None,
    ) -> None:
        super().__init__(config, sandbox_id)
        self._root = root
        self._workdir = workdir
        self._owned_tmp: str | None = None
        self._home: Path | None = None
        self._snapshots: list[Path] = []

    @property
    def workdir(self) -> Path:
        if self._workdir is None:
            raise SandboxError("sandbox has no workdir yet; call start()")
        return self._workdir

    # ----- lifecycle ---------------------------------------------------
    def start(self) -> None:
        if self.started:
            return
        base = str(self._root) if self._root else None
        if base:
            Path(base).mkdir(parents=True, exist_ok=True)
        self._owned_tmp = tempfile.mkdtemp(prefix=f"saferun-{self.id}-", dir=base)
        self._home = Path(self._owned_tmp) / "home"
        self._home.mkdir()
        if self._workdir is None:
            self._workdir = Path(self._owned_tmp) / "work"
        self._workdir.mkdir(parents=True, exist_ok=True)
        self.started = True

    def exec(self, cmd: str | list[str], timeout_s: float | None = None) -> ExecResult:
        self._check_running()
        if isinstance(cmd, str):
            argv = ["cmd", "/c", cmd] if sys.platform == "win32" else ["/bin/sh", "-c", cmd]
        else:
            argv = list(cmd)
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                argv,
                cwd=self.workdir,
                env=restricted_env(self.workdir, self.exec_env(), self._home),
                capture_output=True,
                timeout=timeout_s or self.config.timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecResult(
                exit_code=124,
                stdout=(exc.stdout or b"").decode("utf-8", "replace"),
                stderr=f"timed out after {timeout_s or self.config.timeout_s}s",
                duration_s=time.perf_counter() - started,
            )
        except FileNotFoundError as exc:
            return ExecResult(127, "", str(exc), time.perf_counter() - started)
        return ExecResult(
            exit_code=proc.returncode,
            stdout=proc.stdout.decode("utf-8", "replace"),
            stderr=proc.stderr.decode("utf-8", "replace"),
            duration_s=time.perf_counter() - started,
        )

    def pause(self) -> None:
        # No long-lived process exists to suspend; pausing only refuses new work.
        self.paused = True

    def resume(self) -> None:
        self.paused = False

    def snapshot(self) -> SnapshotRef:
        if not self.started:
            raise SandboxError("cannot snapshot a sandbox that is not started")
        base = str(self._root) if self._root else None
        target = Path(tempfile.mkdtemp(prefix=f"saferun-snap-{self.id}-", dir=base))
        shutil.rmtree(target)
        shutil.copytree(self.workdir, target, symlinks=True)
        self._snapshots.append(target)
        return SnapshotRef(backend=self.name, ref=str(target), sandbox_id=self.id)

    def fork(self, snapshot: SnapshotRef | None = None) -> LocalSandbox:
        if snapshot is None:
            snapshot = self.snapshot()
        return LocalSandbox.from_snapshot(snapshot, config=self.config, root=self._root)

    @classmethod
    def from_snapshot(
        cls,
        snapshot: SnapshotRef,
        config: SandboxConfig | None = None,
        root: Path | None = None,
    ) -> LocalSandbox:
        if snapshot.backend != cls.name:
            raise SandboxError(f"snapshot is for backend {snapshot.backend}, not {cls.name}")
        source = Path(snapshot.ref)
        if not source.is_dir():
            raise SandboxError(f"snapshot directory missing: {source}")
        child = cls(config=config, sandbox_id=new_id(), root=root)
        child.start()
        shutil.rmtree(child.workdir)
        shutil.copytree(source, child.workdir, symlinks=True)
        if child.config.fresh_identity:
            child.refresh_identity()
        return child

    def refresh_identity(self, identity: Identity | None = None) -> dict[str, Any]:
        """A subprocess double has no machine of its own: the identity reaches
        commands through the environment only."""
        self.identity = identity or Identity.fresh(self.id)
        return {"applied": ["env"], "skipped": {"sethostname": "no machine to rename"}}

    def probe(self) -> dict[str, Any]:
        self._check_running()
        ident = self.identity
        return {
            "hostname": ident.hostname if ident else self.id,
            "machine_id": ident.machine_id if ident else None,
            "time": time.time(),
        }

    def destroy(self) -> None:
        self.started = False
        if self._owned_tmp and Path(self._owned_tmp).exists():
            shutil.rmtree(self._owned_tmp, ignore_errors=True)
        self._owned_tmp = None

    def remove_snapshots(self) -> None:
        for snap in self._snapshots:
            shutil.rmtree(snap, ignore_errors=True)
        self._snapshots.clear()

    # ----- workspace files -------------------------------------------
    def _host(self, path: str) -> Path:
        rel = normalize_path(path)
        return self.workdir / rel if rel else self.workdir

    def read_file(self, path: str) -> bytes:
        self._check_running()
        return self._host(path).read_bytes()

    def write_file(self, path: str, data: bytes) -> None:
        self._check_running()
        target = self._host(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def remove(self, path: str) -> None:
        self._check_running()
        target = self._host(path)
        if target.is_dir():
            target.rmdir()
        elif target.exists():
            target.unlink()

    def mkdir(self, path: str) -> None:
        self._check_running()
        self._host(path).mkdir(parents=True, exist_ok=True)

    def exists(self, path: str) -> bool:
        self._check_running()
        return self._host(path).exists()

    def list_files(self) -> dict[str, str]:
        self._check_running()
        out: dict[str, str] = {}
        for p in sorted(self.workdir.rglob("*")):
            if p.is_file():
                out[p.relative_to(self.workdir).as_posix()] = sha256_bytes(p.read_bytes())
        return out

    def list_dirs(self) -> set[str]:
        self._check_running()
        return {
            p.relative_to(self.workdir).as_posix() for p in self.workdir.rglob("*") if p.is_dir()
        }
