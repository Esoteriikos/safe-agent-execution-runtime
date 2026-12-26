"""Firecracker backend: not implemented.

TODO: implement when a Linux host with /dev/kvm is available. The plan is:

- start: launch `firecracker` with a rootfs ext4 image and a vsock device,
  boot a tiny init that exposes exec/read/write over vsock.
- exec: send the command over vsock, stream stdout and stderr back.
- pause/resume: Firecracker's PATCH /vm {"state": "Paused"|"Resumed"}.
- snapshot: PUT /snapshot/create (full memory + state file).
- fork: PUT /snapshot/load into a new process with a copy-on-write memory
  backend, then regenerate the guest's identity (hostname, machine-id,
  random seed, network MAC) so two forks never share state. That is the
  level 3 "safe forking" problem in PLAN.md.
- destroy: kill the firecracker process and delete the per-VM directory.

The development machine for this project is Windows 11 without KVM, so this
backend cannot be run or tested here. Everything above this layer is tested
through the process and docker backends instead.
"""

from __future__ import annotations

from .base import ExecResult, Sandbox, SandboxConfig, SandboxError, SnapshotRef

_MSG = "firecracker backend is not implemented: needs a Linux host with /dev/kvm"


class FirecrackerSandbox(Sandbox):
    name = "firecracker"

    def start(self) -> None:
        raise SandboxError(_MSG)

    def exec(self, cmd: str | list[str], timeout_s: float | None = None) -> ExecResult:
        raise SandboxError(_MSG)

    def pause(self) -> None:
        raise SandboxError(_MSG)

    def resume(self) -> None:
        raise SandboxError(_MSG)

    def snapshot(self) -> SnapshotRef:
        raise SandboxError(_MSG)

    def fork(self, snapshot: SnapshotRef | None = None) -> Sandbox:
        raise SandboxError(_MSG)

    def destroy(self) -> None:
        return None

    @classmethod
    def from_snapshot(
        cls, snapshot: SnapshotRef, config: SandboxConfig | None = None
    ) -> FirecrackerSandbox:
        raise SandboxError(_MSG)

    def read_file(self, path: str) -> bytes:
        raise SandboxError(_MSG)

    def write_file(self, path: str, data: bytes) -> None:
        raise SandboxError(_MSG)

    def remove(self, path: str) -> None:
        raise SandboxError(_MSG)

    def mkdir(self, path: str) -> None:
        raise SandboxError(_MSG)

    def exists(self, path: str) -> bool:
        raise SandboxError(_MSG)

    def list_files(self) -> dict[str, str]:
        raise SandboxError(_MSG)

    def list_dirs(self) -> set[str]:
        raise SandboxError(_MSG)
