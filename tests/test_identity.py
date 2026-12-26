"""Forks of one snapshot must be different machines."""

from __future__ import annotations

import socket
import sys
import threading
import time

import pytest

from saferun.guest import agent
from saferun.sandbox import (
    PROBE_FIELDS,
    DockerSandbox,
    FirecrackerSandbox,
    Identity,
    SandboxConfig,
    compare_forks,
    shared_fields,
)
from saferun.sandbox.firecracker import firecracker_available
from support.local_sandbox import LocalSandbox

PY = [sys.executable, "-c"]


def test_fresh_identities_differ():
    a, b = Identity.fresh("sb-aaaaaaaaaa"), Identity.fresh("sb-bbbbbbbbbb")
    assert a.hostname != b.hostname and a.machine_id != b.machine_id and a.seed != b.seed
    assert len(a.machine_id) == 32 and len(bytes.fromhex(a.seed)) == 64
    assert a.env()["SAFERUN_SANDBOX_ID"] == "sb-aaaaaaaaaa"
    assert set(a.as_request()) == {"hostname", "machine_id", "seed", "time", "env"}


def test_shared_fields_compares_probes():
    now = time.time()
    same = {name: "v" for name in PROBE_FIELDS} | {"time": now}
    assert shared_fields([same, dict(same)]) == list(PROBE_FIELDS)
    other = {name: "w" for name in PROBE_FIELDS} | {"time": now + 30}
    assert shared_fields([same, other]) == []
    # a missing value is never "shared"; clocks within a second are
    partial = dict(same) | {"machine_id": None, "time": now + 0.4}
    assert "machine_id" not in shared_fields([same, partial])
    assert "time" in shared_fields([same, partial])
    report = compare_forks([same, other], host_time=now)
    assert report["forks"] == 2 and report["clock_drift_s"] == [0.0, pytest.approx(30.0)]


@pytest.fixture
def served(tmp_path):
    listener = agent.tcp_listener("127.0.0.1:0")
    port = listener.getsockname()[1]
    ws = agent.Workspace(tmp_path / "ws")
    threading.Thread(target=agent.serve, args=(listener, ws), daemon=True).start()

    def call(op: str, **fields):
        with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
            agent.send_frame(s, {"op": op, **fields})
            return agent.recv_frame(s)

    yield call
    listener.close()


def test_guest_agent_probe_and_identity(served):
    probe = served("probe")
    assert probe["ok"] and set(PROBE_FIELDS) <= set(probe)
    ident = Identity.fresh("sb-0123456789")
    reply = served("identity", **ident.as_request())
    assert reply["ok"]
    # the agent's own random state is reseeded deterministically from the seed
    assert "process_random" in reply["applied"] and "env" in reply["applied"]
    first = served("probe")["process_random"]
    served("identity", **ident.as_request())
    assert served("probe")["process_random"] == first
    served("identity", **Identity.fresh("sb-9876543210").as_request())
    assert served("probe")["process_random"] != first
    # what the platform or the privileges refuse is reported, not raised
    for name, reason in reply["skipped"].items():
        assert name in {
            "sethostname",
            "/etc/hostname",
            "/etc/machine-id",
            "kernel_entropy",
            "clock",
        }
        assert reason


def test_local_forks_get_their_own_identity(tmp_path):
    cfg = SandboxConfig(backend="local")
    base = LocalSandbox(cfg, root=tmp_path)
    base.start()
    try:
        base.write_file("a.txt", b"a")
        snap = base.snapshot()
        forks = [base.fork(snap) for _ in range(3)]
        try:
            ids = {f.identity.sandbox_id for f in forks}
            hosts = {f.identity.hostname for f in forks}
            assert len(ids) == 3 and len(hosts) == 3
            seen = {
                f.exec([*PY, "import os; print(os.environ['SAFERUN_SANDBOX_ID'])"]).stdout.strip()
                for f in forks
            }
            assert seen == ids
            assert shared_fields([f.probe() for f in forks]) in ([], ["time"])
        finally:
            for f in forks:
                f.destroy()
        plain = LocalSandbox.from_snapshot(
            snap, config=SandboxConfig(backend="local", fresh_identity=False), root=tmp_path
        )
        try:
            assert plain.identity is None
            res = plain.exec([*PY, "import os; print(os.environ.get('SAFERUN_SANDBOX_ID', '-'))"])
            assert res.stdout.strip() == "-"
        finally:
            plain.destroy()
    finally:
        base.destroy()
        base.remove_snapshots()


@pytest.mark.docker
def test_docker_forks_differ(tmp_path):
    cfg = SandboxConfig(backend="docker")
    base = DockerSandbox(cfg)
    base.start()
    try:
        snap = base.snapshot()
        copies = [
            DockerSandbox.from_snapshot(
                snap, config=SandboxConfig(backend="docker", fresh_identity=False)
            )
            for _ in range(2)
        ]
        try:
            # docker commit carries /etc/machine-id into every fork
            assert "machine_id" in shared_fields([c.probe() for c in copies])
        finally:
            for c in copies:
                c.destroy()
        forks = [base.fork(snap) for _ in range(2)]
        try:
            probes = [f.probe() for f in forks]
            shared = shared_fields(probes)
            assert "hostname" not in shared and "machine_id" not in shared
            assert probes[0]["hostname"] == forks[0].identity.hostname
        finally:
            for f in forks:
                f.destroy()
    finally:
        base.destroy()
        base.remove_snapshots()


@pytest.mark.kvm
def test_firecracker_forks_differ(tmp_path):
    cfg = SandboxConfig(backend="firecracker", state_dir=str(tmp_path / "state"))
    if not firecracker_available(cfg):
        pytest.skip("firecracker, /dev/kvm, kernel or rootfs is not available")
    base = FirecrackerSandbox(cfg)
    base.start()
    try:
        snap = base.snapshot()
        plain_cfg = SandboxConfig(
            backend="firecracker", state_dir=cfg.state_dir, fresh_identity=False
        )
        copies = [FirecrackerSandbox.from_snapshot(snap, config=plain_cfg) for _ in range(3)]
        try:
            shared = shared_fields([c.probe() for c in copies])
            # restored memory: same name, same machine id, same random state in the agent
            assert {"hostname", "machine_id", "process_random"} <= set(shared)
        finally:
            for c in copies:
                c.destroy()
        forks = [base.fork(snap) for _ in range(3)]
        try:
            report = compare_forks([f.probe() for f in forks], host_time=time.time())
            # boot_id is fixed at boot; the clocks agree because each fork was set
            # to the host's time, which the drift check confirms
            assert set(report["shared"]) <= {"boot_id", "time"}
            assert all(drift < 5 for drift in report["clock_drift_s"])
        finally:
            for f in forks:
                f.destroy()
    finally:
        base.destroy()
        base.remove_snapshots()
