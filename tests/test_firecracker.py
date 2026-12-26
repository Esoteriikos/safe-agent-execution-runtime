from __future__ import annotations

import pytest

from saferun.sandbox import FirecrackerSandbox, SandboxConfig, SandboxError
from saferun.sandbox.firecracker import boot_payloads, firecracker_available, load_payload
from support.contract import run_contract


def test_boot_payloads_follow_the_api(tmp_path):
    cfg = SandboxConfig(
        backend="firecracker", kernel=str(tmp_path / "vmlinux"), vcpus=2, mem_mib=256
    )
    payloads = dict(boot_payloads(cfg))
    assert payloads["/machine-config"] == {"vcpu_count": 2, "mem_size_mib": 256}
    assert payloads["/boot-source"]["kernel_image_path"].endswith("vmlinux")
    assert "init=/opt/saferun/init" in payloads["/boot-source"]["boot_args"]
    drive = payloads["/drives/rootfs"]
    assert drive["is_root_device"] and not drive["is_read_only"]
    assert drive["path_on_host"] == "rootfs.ext4"  # relative: resolved in the VM's own directory
    assert payloads["/vsock"] == {"guest_cid": 3, "uds_path": "v.sock"}
    load = load_payload(tmp_path / "snap")
    assert load["mem_backend"]["backend_type"] == "File" and load["resume_vm"] is True


def test_config_reads_environment(monkeypatch):
    monkeypatch.setenv("SAFERUN_FC_KERNEL", "/images/vmlinux")
    monkeypatch.setenv("SAFERUN_FC_ROOTFS", "/images/rootfs.ext4")
    cfg = SandboxConfig(backend="firecracker")
    assert cfg.kernel == "/images/vmlinux" and cfg.rootfs == "/images/rootfs.ext4"


def test_start_fails_cleanly_without_images(tmp_path):
    cfg = SandboxConfig(
        backend="firecracker",
        kernel=str(tmp_path / "missing-vmlinux"),
        rootfs=str(tmp_path / "missing.ext4"),
        state_dir=str(tmp_path / "state"),
    )
    sb = FirecrackerSandbox(cfg)
    with pytest.raises(SandboxError, match="not found"):
        sb.start()
    sb.destroy()


@pytest.mark.kvm
def test_firecracker_backend_contract(tmp_path):
    cfg = SandboxConfig(backend="firecracker", state_dir=str(tmp_path / "state"))
    if not firecracker_available(cfg):
        pytest.skip("firecracker, /dev/kvm, kernel or rootfs is not available")
    sb = FirecrackerSandbox(cfg)
    sb.start()
    try:
        snap = run_contract(sb, lambda code: ["python3", "-c", code])
        sb.destroy()
        restored = FirecrackerSandbox.from_snapshot(snap, config=cfg)
        try:
            assert restored.read_file("from_cmd.txt") == b"x"
        finally:
            restored.destroy()
    finally:
        sb.destroy()
        sb.remove_snapshots()
