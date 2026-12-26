"""Firecracker backend: one microVM per sandbox.

Each VM runs in its own directory with a private copy of the rootfs disk,
referenced by a path relative to that directory. Snapshots are Firecracker
full snapshots (vm.state + memory file) plus a copy of the disk. A fork is a
new Firecracker process in a new directory that loads the snapshot; the
memory file is mapped privately so forks can share it.

The host talks to the Firecracker API over its Unix socket and to the guest
agent over vsock (CONNECT handshake on the vsock Unix socket).
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from saferun.guest.agent import AGENT_PORT, recv_frame, send_frame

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

DEFAULT_BOOT_ARGS = "console=ttyS0 reboot=k panic=1 pci=off init=/opt/saferun/init"


def kvm_available() -> bool:
    return Path("/dev/kvm").exists() and os.access("/dev/kvm", os.R_OK | os.W_OK)


def firecracker_available(config: SandboxConfig | None = None) -> bool:
    config = config or SandboxConfig(backend="firecracker")
    return (
        kvm_available()
        and shutil.which(config.firecracker_bin) is not None
        and Path(config.kernel).is_file()
        and Path(config.rootfs).is_file()
    )


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 30) -> None:
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
        sock.settimeout(self.timeout)
        sock.connect(self.unix_path)
        self.sock = sock


class FirecrackerApi:
    """Minimal client for the Firecracker REST API on a Unix socket."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = str(socket_path)

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        conn = _UnixHTTPConnection(self.socket_path)
        try:
            payload = json.dumps(body).encode() if body is not None else None
            conn.request(
                method,
                path,
                body=payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            resp = conn.getresponse()
            data = resp.read()
        finally:
            conn.close()
        if resp.status >= 400:
            raise SandboxError(f"firecracker {method} {path} -> {resp.status}: {data.decode()}")
        return json.loads(data) if data else None

    def put(self, path: str, body: dict[str, Any]) -> Any:
        return self.request("PUT", path, body)

    def patch(self, path: str, body: dict[str, Any]) -> Any:
        return self.request("PATCH", path, body)

    def get(self, path: str) -> Any:
        return self.request("GET", path)


def boot_payloads(config: SandboxConfig) -> list[tuple[str, dict[str, Any]]]:
    """The PUT requests that configure a fresh VM, in order. Pure, for tests."""
    return [
        ("/machine-config", {"vcpu_count": config.vcpus, "mem_size_mib": config.mem_mib}),
        (
            "/boot-source",
            {
                "kernel_image_path": str(Path(config.kernel).resolve()),
                "boot_args": config.boot_args,
            },
        ),
        (
            "/drives/rootfs",
            {
                "drive_id": "rootfs",
                "path_on_host": "rootfs.ext4",
                "is_root_device": True,
                "is_read_only": False,
            },
        ),
        ("/vsock", {"guest_cid": 3, "uds_path": "v.sock"}),
    ]


def load_payload(snapshot_dir: Path) -> dict[str, Any]:
    return {
        "snapshot_path": str(snapshot_dir / "vm.state"),
        "mem_backend": {"backend_type": "File", "backend_path": str(snapshot_dir / "mem.file")},
        "resume_vm": True,
    }


class AgentClient:
    """Talks to the guest agent through the vsock Unix socket Firecracker exposes."""

    def __init__(self, uds_path: Path, port: int = AGENT_PORT, timeout: float = 120) -> None:
        self.uds_path = str(uds_path)
        self.port = port
        self.timeout = timeout

    def _connect(self) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
        sock.settimeout(self.timeout)
        sock.connect(self.uds_path)
        sock.sendall(f"CONNECT {self.port}\n".encode())
        reply = b""
        while not reply.endswith(b"\n"):
            chunk = sock.recv(64)
            if not chunk:
                raise ConnectionError("vsock handshake closed")
            reply += chunk
        if not reply.startswith(b"OK"):
            raise ConnectionError(f"vsock handshake failed: {reply!r}")
        return sock

    def call(self, op: str, **fields: Any) -> dict[str, Any]:
        sock = self._connect()
        try:
            send_frame(sock, {"op": op, **fields})
            reply = recv_frame(sock)
        finally:
            sock.close()
        if not reply.get("ok"):
            raise SandboxError(f"guest agent {op} failed: {reply.get('error')}")
        return reply

    def wait_ready(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        while time.monotonic() < deadline:
            try:
                self.call("ping")
                return
            except (OSError, ConnectionError, SandboxError) as exc:
                last = exc
                time.sleep(0.1)
        raise SandboxError(f"guest agent did not answer within {timeout}s: {last}")


class FirecrackerSandbox(Sandbox):
    name = "firecracker"

    def __init__(self, config: SandboxConfig | None = None, sandbox_id: str | None = None) -> None:
        super().__init__(config, sandbox_id)
        self.state_dir = Path(self.config.state_dir).expanduser()
        self.vm_dir = self.state_dir / "vms" / self.id
        self.api = FirecrackerApi(self.vm_dir / "fc.sock")
        self.agent = AgentClient(self.vm_dir / "v.sock")
        self._proc: subprocess.Popen[bytes] | None = None
        self._log: Any = None
        self._snapshots: list[Path] = []
        self._snapshot_source: Path | None = None

    # ----- process management -----------------------------------------
    def _spawn(self) -> None:
        if not kvm_available():
            raise SandboxError("firecracker needs /dev/kvm; run on a Linux host with KVM")
        if shutil.which(self.config.firecracker_bin) is None:
            raise SandboxError(f"firecracker binary not found: {self.config.firecracker_bin}")
        self.vm_dir.mkdir(parents=True, exist_ok=True)
        for stale in ("fc.sock", "v.sock"):
            (self.vm_dir / stale).unlink(missing_ok=True)
        self._log = open(self.vm_dir / "firecracker.log", "ab")  # noqa: SIM115
        self._proc = subprocess.Popen(
            [self.config.firecracker_bin, "--api-sock", "fc.sock"],
            cwd=self.vm_dir,
            stdin=subprocess.DEVNULL,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 10
        while not (self.vm_dir / "fc.sock").exists():
            if self._proc.poll() is not None or time.monotonic() > deadline:
                raise SandboxError(f"firecracker did not open its API socket: {self._log_tail()}")
            time.sleep(0.02)

    def _log_tail(self) -> str:
        try:
            return (self.vm_dir / "firecracker.log").read_text(errors="replace")[-2000:]
        except OSError:
            return ""

    def _copy_disk(self, source: Path) -> None:
        target = self.vm_dir / "rootfs.ext4"
        if shutil.which("cp"):
            res = subprocess.run(
                ["cp", "--reflink=auto", str(source), str(target)], capture_output=True, check=False
            )
            if res.returncode == 0:
                return
        shutil.copyfile(source, target)

    # ----- lifecycle ---------------------------------------------------
    def start(self) -> None:
        if self.started:
            return
        if self._snapshot_source is not None:
            self._start_from_snapshot(self._snapshot_source)
            return
        rootfs = Path(self.config.rootfs)
        if not rootfs.is_file():
            raise SandboxError(f"rootfs image not found: {rootfs}")
        if not Path(self.config.kernel).is_file():
            raise SandboxError(f"kernel image not found: {self.config.kernel}")
        self._spawn()
        self._copy_disk(rootfs)
        try:
            for path, body in boot_payloads(self.config):
                self.api.put(path, body)
            self.api.put("/actions", {"action_type": "InstanceStart"})
            self.agent.wait_ready(self.config.boot_timeout_s)
        except SandboxError as exc:
            self._kill()
            raise SandboxError(f"{exc}\n{self._log_tail()}") from exc
        self.started = True
        if self.config.fresh_identity:
            # The base VM gets a machine id and hostname of its own; a fork
            # restored from its snapshot inherits them until it is refreshed.
            self.refresh_identity()

    def _start_from_snapshot(self, snapshot_dir: Path) -> None:
        self._spawn()
        self._copy_disk(snapshot_dir / "rootfs.ext4")
        try:
            self.api.put("/snapshot/load", load_payload(snapshot_dir))
            self.agent.wait_ready(self.config.boot_timeout_s)
        except SandboxError as exc:
            self._kill()
            raise SandboxError(f"{exc}\n{self._log_tail()}") from exc
        self.started = True

    def exec(self, cmd: str | list[str], timeout_s: float | None = None) -> ExecResult:
        self._check_running()
        reply = self.agent.call(
            "exec", cmd=cmd, timeout=timeout_s or self.config.timeout_s, env=self.exec_env()
        )
        return ExecResult(
            exit_code=int(reply["exit_code"]),
            stdout=base64.b64decode(reply["stdout"]).decode("utf-8", "replace"),
            stderr=base64.b64decode(reply["stderr"]).decode("utf-8", "replace"),
            duration_s=float(reply["duration_s"]),
        )

    def pause(self) -> None:
        if self.started and not self.paused:
            self.api.patch("/vm", {"state": "Paused"})
        self.paused = True

    def resume(self) -> None:
        if self.started and self.paused:
            self.api.patch("/vm", {"state": "Resumed"})
        self.paused = False

    def snapshot(self) -> SnapshotRef:
        if not self.started:
            raise SandboxError("cannot snapshot a sandbox that is not started")
        was_paused = self.paused
        if not was_paused:
            self.agent.call("sync")
            self.pause()
        snap_dir = self.state_dir / "snapshots" / f"{self.id}-{len(self._snapshots)}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.api.put(
                "/snapshot/create",
                {
                    "snapshot_type": "Full",
                    "snapshot_path": str(snap_dir / "vm.state"),
                    "mem_file_path": str(snap_dir / "mem.file"),
                },
            )
            disk = self.vm_dir / "rootfs.ext4"
            res = subprocess.run(
                ["cp", "--reflink=auto", str(disk), str(snap_dir / "rootfs.ext4")],
                capture_output=True,
                check=False,
            )
            if res.returncode != 0:
                shutil.copyfile(disk, snap_dir / "rootfs.ext4")
        finally:
            if not was_paused:
                self.resume()
        self._snapshots.append(snap_dir)
        return SnapshotRef(backend=self.name, ref=str(snap_dir), sandbox_id=self.id)

    def fork(self, snapshot: SnapshotRef | None = None) -> FirecrackerSandbox:
        if snapshot is None:
            snapshot = self.snapshot()
        return FirecrackerSandbox.from_snapshot(snapshot, config=self.config)

    @classmethod
    def from_snapshot(
        cls, snapshot: SnapshotRef, config: SandboxConfig | None = None
    ) -> FirecrackerSandbox:
        if snapshot.backend != cls.name:
            raise SandboxError(f"snapshot is for backend {snapshot.backend}, not {cls.name}")
        snap_dir = Path(snapshot.ref)
        for name in ("vm.state", "mem.file", "rootfs.ext4"):
            if not (snap_dir / name).is_file():
                raise SandboxError(f"snapshot is missing {name}: {snap_dir}")
        child = cls(config=config, sandbox_id=new_id())
        child._snapshot_source = snap_dir
        child.start()
        if child.config.fresh_identity:
            child.refresh_identity()
        return child

    def refresh_identity(self, identity: Identity | None = None) -> dict[str, Any]:
        self._check_running()
        self.identity = identity or Identity.fresh(self.id)
        reply = self.agent.call("identity", **self.identity.as_request())
        return {"applied": reply.get("applied", []), "skipped": reply.get("skipped", {})}

    def probe(self) -> dict[str, Any]:
        self._check_running()
        reply = self.agent.call("probe")
        return {k: v for k, v in reply.items() if k != "ok"}

    def _kill(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._proc.wait(timeout=10)
        self._proc = None
        if self._log is not None:
            self._log.close()
            self._log = None

    def destroy(self) -> None:
        self._kill()
        self.started = False
        shutil.rmtree(self.vm_dir, ignore_errors=True)

    def remove_snapshots(self) -> None:
        for snap in self._snapshots:
            shutil.rmtree(snap, ignore_errors=True)
        self._snapshots.clear()

    def snapshot_size_bytes(self, snapshot: SnapshotRef) -> int:
        return sum(p.stat().st_size for p in Path(snapshot.ref).iterdir() if p.is_file())

    # ----- workspace files -------------------------------------------
    def read_file(self, path: str) -> bytes:
        self._check_running()
        return base64.b64decode(self.agent.call("read", path=normalize_path(path))["data"])

    def write_file(self, path: str, data: bytes) -> None:
        self._check_running()
        self.agent.call("write", path=normalize_path(path), data=base64.b64encode(data).decode())

    def remove(self, path: str) -> None:
        self._check_running()
        self.agent.call("remove", path=normalize_path(path))

    def mkdir(self, path: str) -> None:
        self._check_running()
        self.agent.call("mkdir", path=normalize_path(path))

    def exists(self, path: str) -> bool:
        self._check_running()
        return bool(self.agent.call("exists", path=normalize_path(path))["exists"])

    def list_files(self) -> dict[str, str]:
        self._check_running()
        return dict(self.agent.call("list")["files"])

    def list_dirs(self) -> set[str]:
        self._check_running()
        return set(self.agent.call("dirs")["dirs"])
