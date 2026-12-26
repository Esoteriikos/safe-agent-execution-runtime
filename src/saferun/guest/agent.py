"""The guest agent: runs as PID 1 inside the microVM and serves the sandbox API.

Transport is vsock in production and TCP in tests. One request per
connection, framed as a 4-byte big-endian length followed by JSON. The agent
runs commands in the workspace and serves file reads, writes and listings.

This file must stay standard-library only: the rootfs build copies it alone.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

AGENT_PORT = 52
MAX_FRAME = 256 * 1024 * 1024


def send_frame(sock: socket.socket, obj: dict[str, Any]) -> None:
    data = json.dumps(obj).encode()
    sock.sendall(struct.pack(">I", len(data)) + data)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(65536, n - len(buf)))
        if not chunk:
            raise ConnectionError("peer closed the connection")
        buf += chunk
    return bytes(buf)


def recv_frame(sock: socket.socket) -> dict[str, Any]:
    (length,) = struct.unpack(">I", recv_exact(sock, 4))
    if length > MAX_FRAME:
        raise ValueError(f"frame too large: {length}")
    return json.loads(recv_exact(sock, length))


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, rel: str) -> Path:
        parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError(f"path escapes the workspace: {rel!r}")
        target = self.root.joinpath(*parts) if parts else self.root
        # A symlink inside the workspace must not lead outside it either.
        real = target.resolve()
        if real != self.root and self.root not in real.parents:
            raise ValueError(f"path escapes the workspace through a link: {rel!r}")
        return target

    def rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    # ----- operations -----
    def op_ping(self, req: dict[str, Any]) -> dict[str, Any]:
        return {"pid": os.getpid(), "time": time.time()}

    def op_exec(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = req["cmd"]
        argv = ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        if isinstance(cmd, str) and sys.platform == "win32":
            argv = ["cmd", "/c", cmd]
        env = dict(os.environ)
        env.update(req.get("env") or {})
        env.setdefault("HOME", str(self.root))
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                argv,
                cwd=self.root,
                env=env,
                capture_output=True,
                timeout=req.get("timeout"),
                check=False,
            )
            code, out, err = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            code, out, err = 124, exc.stdout or b"", b"timed out"
        except FileNotFoundError as exc:
            code, out, err = 127, b"", str(exc).encode()
        return {
            "exit_code": code,
            "stdout": base64.b64encode(out).decode(),
            "stderr": base64.b64encode(err).decode(),
            "duration_s": time.perf_counter() - started,
        }

    def op_read(self, req: dict[str, Any]) -> dict[str, Any]:
        return {"data": base64.b64encode(self.path(req["path"]).read_bytes()).decode()}

    def op_write(self, req: dict[str, Any]) -> dict[str, Any]:
        target = self.path(req["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(req["data"]))
        return {}

    def op_remove(self, req: dict[str, Any]) -> dict[str, Any]:
        target = self.path(req["path"])
        if target.is_dir():
            target.rmdir()
        elif target.exists():
            target.unlink()
        return {}

    def op_mkdir(self, req: dict[str, Any]) -> dict[str, Any]:
        self.path(req["path"]).mkdir(parents=True, exist_ok=True)
        return {}

    def op_exists(self, req: dict[str, Any]) -> dict[str, Any]:
        return {"exists": self.path(req["path"]).exists()}

    def op_list(self, req: dict[str, Any]) -> dict[str, Any]:
        files: dict[str, str] = {}
        for p in sorted(self.root.rglob("*")):
            if p.is_file():
                files[self.rel(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
        return {"files": files}

    def op_dirs(self, req: dict[str, Any]) -> dict[str, Any]:
        return {"dirs": sorted(self.rel(p) for p in self.root.rglob("*") if p.is_dir())}

    def op_sync(self, req: dict[str, Any]) -> dict[str, Any]:
        if hasattr(os, "sync"):
            os.sync()
        return {}

    # ----- identity -----
    def op_probe(self, req: dict[str, Any]) -> dict[str, Any]:
        """Values that tell one machine from another. Compared across forks."""
        return {
            "hostname": socket.gethostname(),
            "machine_id": _read_text("/etc/machine-id"),
            "boot_id": _read_text("/proc/sys/kernel/random/boot_id"),
            "process_random": random.random(),
            "kernel_random": os.urandom(16).hex(),
            "uuid": _read_text("/proc/sys/kernel/random/uuid"),
            "time": time.time(),
            "pid": os.getpid(),
        }

    def op_identity(self, req: dict[str, Any]) -> dict[str, Any]:
        """Make this machine a new one: hostname, machine id, entropy, clock,
        the agent's own random state and the environment of later commands.
        Every part that this platform or these privileges do not allow is
        reported under `skipped` instead of failing the whole op."""
        applied: list[str] = []
        skipped: dict[str, str] = {}

        def attempt(name: str, fn: Any) -> None:
            try:
                fn()
                applied.append(name)
            except (OSError, AttributeError, ValueError, ImportError) as exc:
                skipped[name] = f"{type(exc).__name__}: {exc}"

        hostname = str(req.get("hostname", ""))
        if hostname:
            attempt("sethostname", lambda: socket.sethostname(hostname))  # type: ignore[attr-defined]
            attempt("/etc/hostname", lambda: _write_text("/etc/hostname", hostname + "\n"))
        machine_id = str(req.get("machine_id", ""))
        if machine_id:
            attempt("/etc/machine-id", lambda: _write_text("/etc/machine-id", machine_id + "\n"))
        seed = bytes.fromhex(str(req.get("seed", ""))) if req.get("seed") else b""
        if seed:
            attempt("kernel_entropy", lambda: _add_kernel_entropy(seed))
            random.seed(seed)
            applied.append("process_random")
        if req.get("time") is not None:
            attempt("clock", lambda: _set_clock(float(req["time"])))
        for key, value in (req.get("env") or {}).items():
            os.environ[str(key)] = str(value)
        if req.get("env"):
            applied.append("env")
        return {"applied": applied, "skipped": skipped}

    def handle(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op", "")
        fn = getattr(self, f"op_{op}", None)
        if fn is None:
            return {"ok": False, "error": f"unknown op {op!r}"}
        try:
            result = fn(req)
        except Exception as exc:  # noqa: BLE001 - every error goes back to the host
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        result["ok"] = True
        return result


def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _write_text(path: str, text: str) -> None:
    Path(path).write_text(text)


def _add_kernel_entropy(seed: bytes) -> None:
    """Credit `seed` to the kernel pool and force the CRNG to reseed, so
    /dev/urandom in this fork no longer continues the snapshot's sequence.
    RNDADDENTROPY and RNDRESEEDCRNG are root-only Linux ioctls."""
    import fcntl  # Linux only; the OSError/ImportError path reports it as skipped
    import struct

    rnd_add_entropy = 0x40085203
    rnd_reseed_crng = 0x5207
    payload = struct.pack("ii", len(seed) * 8, len(seed)) + seed
    fd = os.open("/dev/urandom", os.O_RDWR)
    try:
        fcntl.ioctl(fd, rnd_add_entropy, payload)
        fcntl.ioctl(fd, rnd_reseed_crng)
    finally:
        os.close(fd)


def _set_clock(when: float) -> None:
    os.clock_settime(time.CLOCK_REALTIME, when)  # type: ignore[attr-defined]


def serve(listener: socket.socket, workspace: Workspace, once: bool = False) -> None:
    listener.listen(16)
    while True:
        try:
            conn, _ = listener.accept()
        except OSError:
            return  # the listener was closed
        with conn:
            try:
                req = recv_frame(conn)
                send_frame(conn, workspace.handle(req))
            except (ConnectionError, ValueError, json.JSONDecodeError):
                continue
        if once:
            return


def vsock_listener(port: int) -> socket.socket:
    family = getattr(socket, "AF_VSOCK", None)
    if family is None:
        raise SystemExit("this platform has no AF_VSOCK")
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.bind((socket.VMADDR_CID_ANY, port))  # type: ignore[attr-defined]
    return sock


def tcp_listener(spec: str) -> socket.socket:
    host, _, port = spec.rpartition(":")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host or "127.0.0.1", int(port)))
    return sock


def mount_guest_filesystems() -> None:
    """When running as PID 1, mount what a Linux userland expects."""
    for fstype, target in (("proc", "/proc"), ("sysfs", "/sys"), ("devtmpfs", "/dev")):
        if os.path.ismount(target):
            continue
        os.makedirs(target, exist_ok=True)
        subprocess.run(["mount", "-t", fstype, fstype, target], check=False)
    os.makedirs("/tmp", exist_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="saferun guest agent")
    parser.add_argument("--vsock", type=int, help="listen on this vsock port")
    parser.add_argument("--tcp", help="listen on HOST:PORT (tests only)")
    parser.add_argument("--workspace", default="/workspace")
    parser.add_argument("--init", action="store_true", help="running as PID 1: mount /proc etc.")
    args = parser.parse_args(argv)
    if args.init:
        mount_guest_filesystems()
    if args.vsock is not None:
        listener = vsock_listener(args.vsock)
    elif args.tcp:
        listener = tcp_listener(args.tcp)
    else:
        parser.error("one of --vsock or --tcp is required")
    serve(listener, Workspace(Path(args.workspace)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
