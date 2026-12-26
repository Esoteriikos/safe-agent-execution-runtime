"""Docker backend: one container per sandbox.

Snapshot is `docker commit`; fork starts a second container from the
committed image. The workspace lives inside the container at /workspace so
snapshots carry it. File access goes through `docker exec`, so the rest of
the runtime does not need a bind mount.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import time
from typing import Any

from .base import (
    ExecResult,
    Identity,
    Sandbox,
    SandboxConfig,
    SandboxError,
    SnapshotRef,
    new_id,
    normalize_path,
)

WORKSPACE = "/workspace"


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{json .ServerVersion}}"],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() not in (b"", b'""', b"null")


def _docker(*args: str, input_bytes: bytes | None = None, timeout: float = 120) -> bytes:
    proc = subprocess.run(
        ["docker", *args], input=input_bytes, capture_output=True, timeout=timeout, check=False
    )
    if proc.returncode != 0:
        raise SandboxError(f"docker {args[0]} failed: {proc.stderr.decode('utf-8', 'replace')}")
    return proc.stdout


class DockerSandbox(Sandbox):
    name = "docker"

    def __init__(
        self,
        config: SandboxConfig | None = None,
        sandbox_id: str | None = None,
        image: str | None = None,
    ) -> None:
        super().__init__(config, sandbox_id)
        self.image = image or self.config.image
        self.container = f"saferun-{self.id}"
        self._snapshots: list[str] = []
        # The hostname and environment are fixed when the container starts,
        # so every container gets its identity up front.
        self.identity = Identity.fresh(self.id)

    # ----- lifecycle ---------------------------------------------------
    def start(self) -> None:
        if self.started:
            return
        args = [
            "run",
            "-d",
            "--name",
            self.container,
            "--network",
            self.config.network,
            "-w",
            WORKSPACE,
            "--label",
            "saferun=1",
            "--hostname",
            self.identity.hostname if self.identity else self.id,
        ]
        for key, value in self.exec_env().items():
            args += ["-e", f"{key}={value}"]
        args += [self.image, "sh", "-c", f"mkdir -p {WORKSPACE} && exec sleep infinity"]
        _docker(*args, timeout=300)
        self.started = True
        if self.config.fresh_identity and self.image == self.config.image:
            # A base container gets its machine id written; forks get theirs in from_snapshot.
            self.refresh_identity(self.identity)

    def exec(self, cmd: str | list[str], timeout_s: float | None = None) -> ExecResult:
        self._check_running()
        argv = ["sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                ["docker", "exec", "-w", WORKSPACE, self.container, *argv],
                capture_output=True,
                timeout=timeout_s or self.config.timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecResult(
                124,
                (exc.stdout or b"").decode("utf-8", "replace"),
                "timed out",
                time.perf_counter() - started,
            )
        return ExecResult(
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
            time.perf_counter() - started,
        )

    def pause(self) -> None:
        if self.started and not self.paused:
            _docker("pause", self.container)
        self.paused = True

    def resume(self) -> None:
        if self.started and self.paused:
            _docker("unpause", self.container)
        self.paused = False

    def snapshot(self) -> SnapshotRef:
        if not self.started:
            raise SandboxError("cannot snapshot a sandbox that is not started")
        tag = f"saferun-snap:{self.id}-{len(self._snapshots)}-{new_id('s')[2:]}"
        _docker("commit", "--pause=true", self.container, tag, timeout=300)
        self._snapshots.append(tag)
        return SnapshotRef(backend=self.name, ref=tag, sandbox_id=self.id)

    def fork(self, snapshot: SnapshotRef | None = None) -> DockerSandbox:
        if snapshot is None:
            snapshot = self.snapshot()
        return DockerSandbox.from_snapshot(snapshot, config=self.config)

    @classmethod
    def from_snapshot(
        cls, snapshot: SnapshotRef, config: SandboxConfig | None = None
    ) -> DockerSandbox:
        if snapshot.backend != cls.name:
            raise SandboxError(f"snapshot is for backend {snapshot.backend}, not {cls.name}")
        child = cls(config=config, sandbox_id=new_id(), image=snapshot.ref)
        child.start()
        if child.config.fresh_identity:
            child.refresh_identity(child.identity)
        return child

    def refresh_identity(self, identity: Identity | None = None) -> dict[str, Any]:
        """A container's hostname and kernel entropy are already its own; the
        machine id, which `docker commit` carries into every fork, is rewritten."""
        self._check_running()
        applied: list[str] = []
        skipped: dict[str, str] = {}
        if identity is not None and identity is not self.identity:
            self.identity = identity
            skipped["sethostname"] = "fixed when the container started"
            skipped["env"] = "fixed when the container started"
        assert self.identity is not None
        res = self.exec(f"echo {self.identity.machine_id} > /etc/machine-id")
        if res.ok:
            applied.append("/etc/machine-id")
        else:
            skipped["/etc/machine-id"] = res.stderr.strip() or f"exit code {res.exit_code}"
        return {"applied": applied, "skipped": skipped}

    def probe(self) -> dict[str, Any]:
        self._check_running()
        script = (
            "hostname; cat /etc/machine-id 2>/dev/null | head -c 32; echo; "
            "cat /proc/sys/kernel/random/boot_id; "
            "head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \\n'; echo; "
            "cat /proc/sys/kernel/random/uuid; date +%s"
        )
        res = self.exec(script)
        if not res.ok:
            raise SandboxError(f"probe failed: {res.stderr}")
        hostname, machine_id, boot_id, kernel_random, uuid, when = (
            res.stdout.splitlines() + [""] * 6
        )[:6]
        return {
            "hostname": hostname.strip(),
            "machine_id": machine_id.strip() or None,
            "boot_id": boot_id.strip(),
            "kernel_random": kernel_random.strip(),
            "uuid": uuid.strip(),
            "time": float(when.strip() or 0),
        }

    def destroy(self) -> None:
        if self.started:
            subprocess.run(["docker", "rm", "-f", self.container], capture_output=True, check=False)
        self.started = False

    def remove_snapshots(self) -> None:
        for tag in self._snapshots:
            subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, check=False)
        self._snapshots.clear()

    def snapshot_size_bytes(self, snapshot: SnapshotRef) -> int:
        """Size of the layer a snapshot added on top of its parent image."""
        out = _docker("image", "inspect", snapshot.ref, "--format", "{{json .}}")
        info = json.loads(out)
        parent = info.get("Parent") or ""
        size = int(info.get("Size", 0))
        if parent:
            try:
                parent_size = int(_docker("image", "inspect", parent, "--format", "{{.Size}}"))
                return size - parent_size
            except SandboxError:
                pass
        return size

    # ----- workspace files -------------------------------------------
    def _path(self, path: str) -> str:
        rel = normalize_path(path)
        return f"{WORKSPACE}/{rel}" if rel else WORKSPACE

    def read_file(self, path: str) -> bytes:
        self._check_running()
        return _docker("exec", self.container, "cat", self._path(path))

    def write_file(self, path: str, data: bytes) -> None:
        self._check_running()
        target = self._path(path)
        parent = target.rsplit("/", 1)[0]
        script = f"mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(target)}"
        _docker("exec", "-i", self.container, "sh", "-c", script, input_bytes=data)

    def remove(self, path: str) -> None:
        self._check_running()
        target = shlex.quote(self._path(path))
        _docker(
            "exec",
            self.container,
            "sh",
            "-c",
            f"if [ -d {target} ]; then rmdir {target}; "
            f"elif [ -e {target} ]; then rm -f {target}; fi",
        )

    def mkdir(self, path: str) -> None:
        self._check_running()
        _docker("exec", self.container, "mkdir", "-p", self._path(path))

    def exists(self, path: str) -> bool:
        self._check_running()
        res = self.exec(["test", "-e", self._path(path)])
        return res.exit_code == 0

    def list_files(self) -> dict[str, str]:
        self._check_running()
        res = self.exec(f"cd {WORKSPACE} && find . -type f -print0 | xargs -0 -r sha256sum")
        out: dict[str, str] = {}
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            digest, _, name = line.partition("  ")
            name = name.strip()
            if name.startswith("./"):
                name = name[2:]
            out[name] = digest.strip()
        return out

    def list_dirs(self) -> set[str]:
        self._check_running()
        res = self.exec(f"cd {WORKSPACE} && find . -mindepth 1 -type d")
        return {line[2:] if line.startswith("./") else line for line in res.stdout.split() if line}
