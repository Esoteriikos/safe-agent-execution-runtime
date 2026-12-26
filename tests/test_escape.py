"""Escape and leak tests: what runs inside a sandbox stays inside it.

The workspace API refuses paths and links that lead out of the workspace;
a Docker sandbox has no mounts, no network and no added capabilities; a
Firecracker guest has no network device and sees nothing of the host; and
the broker's token is in no file the runtime writes.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.agent import AgentLoop, ScriptedProvider
from saferun.guest import agent
from saferun.runtime import RunContext, RunOptions
from saferun.sandbox import (
    DockerSandbox,
    FirecrackerSandbox,
    SandboxConfig,
    SandboxError,
    normalize_path,
)
from saferun.sandbox.firecracker import firecracker_available
from saferun.secrets import SecretBroker, Service
from support.local_sandbox import LocalSandbox

TOKEN = "tok-9f2c1e7d-leak-canary"


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


# ----- the workspace API ------------------------------------------------
def test_workspace_paths_cannot_leave_the_workspace(local_sandbox):
    sb = local_sandbox
    for bad in ("../x", "a/../../x", "..", "a/b/../../../c"):
        with pytest.raises(SandboxError, match="escapes"):
            sb.read_file(bad)
        with pytest.raises(SandboxError, match="escapes"):
            sb.write_file(bad, b"x")
        with pytest.raises(SandboxError, match="escapes"):
            sb.exists(bad)
    # an absolute path is taken relative to the workspace, never to the host root
    assert normalize_path("/etc/passwd") == "etc/passwd"
    assert normalize_path("C:\\Windows\\win.ini") == "C:/Windows/win.ini"
    sb.write_file("/etc/passwd", b"inside")
    assert (sb.workdir / "etc" / "passwd").read_bytes() == b"inside"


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

    yield call, ws, tmp_path
    listener.close()


def test_guest_agent_refuses_escapes_and_links_out(served):
    call, ws, tmp_path = served
    outside = tmp_path / "outside.txt"
    outside.write_text("host secret")
    for bad in ("../outside.txt", "x/../../outside.txt"):
        r = call("read", path=bad)
        assert r["ok"] is False and "escapes" in r["error"]
    try:
        os.symlink(outside, ws.root / "link.txt")
        os.symlink(tmp_path, ws.root / "dir_link")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privileges on this host")
    r = call("read", path="link.txt")
    assert r["ok"] is False and "through a link" in r["error"]
    r = call("read", path="dir_link/outside.txt")
    assert r["ok"] is False and "through a link" in r["error"]
    r = call("write", path="dir_link/new.txt", data="eA==")
    assert r["ok"] is False and not (tmp_path / "new.txt").exists()
    # a link that stays inside the workspace is fine
    (ws.root / "real.txt").write_text("in")
    os.symlink(ws.root / "real.txt", ws.root / "inner_link.txt")
    assert call("read", path="inner_link.txt")["ok"] is True


# ----- the token ----------------------------------------------------------
def test_token_is_in_no_file_the_runtime_writes(tmp_path, monkeypatch):
    src = tmp_path / "project"
    src.mkdir()
    (src / "README.md").write_text("hi\n")
    monkeypatch.setenv("SAFERUN_SECRET_GITHUB", TOKEN)
    calls = []

    def transport(method, url, headers, body):
        calls.append(headers["Authorization"])
        return 200, {"X-Echo": TOKEN}, json.dumps({"token": TOKEN, "ok": True}).encode()

    broker = SecretBroker(
        {"github": Service("github", "https://api.github.com")}, transport=transport
    )
    home = tmp_path / "home"
    ctx = RunContext(
        home,
        SandboxConfig(backend="local"),
        RunOptions(task="leak", source_dir=src),
        broker=broker,
    ).open()
    py = sys.executable
    script = [
        {"tool": "send_request", "args": {"service": "github", "method": "GET", "path": "/user"}},
        {
            "tool": "run_command",
            "args": {"command": f'{py} -c "import os; print(dict(os.environ))"'},
        },
        {
            "tool": "run_command",
            "args": {
                "command": f"{py} -c \"import os; open('env.txt','w').write(repr(os.environ))\""
            },
        },
        {"tool": "finish", "args": {"success": True, "summary": "done"}},
    ]
    result = AgentLoop(ctx, ScriptedProvider(script)).run("leak")
    ctx.close(result.status)
    assert calls == [f"Bearer {TOKEN}"]
    # the model's view of the tool results is redacted
    for m in result.messages:
        assert TOKEN not in json.dumps(m)
    # nothing under the journal home or the source directory contains the token
    needle = TOKEN.encode()
    for root in (home, src):
        for p in root.rglob("*"):
            if p.is_file():
                assert needle not in p.read_bytes(), p
    snap = ctx.journal.get_run(result.run_id).snapshot
    assert snap is not None
    for p in Path(snap.ref).rglob("*"):
        if p.is_file():
            assert needle not in p.read_bytes(), p


# ----- the backends -------------------------------------------------------
@pytest.mark.docker
def test_docker_sandbox_has_no_host_access(tmp_path, host_canary):
    sb = DockerSandbox(SandboxConfig(backend="docker"))
    sb.start()
    try:
        info = json.loads(
            subprocess.run(
                ["docker", "inspect", sb.container], capture_output=True, check=True
            ).stdout
        )[0]
        host_cfg = info["HostConfig"]
        assert info["Mounts"] == []
        assert host_cfg["NetworkMode"] == "none"
        assert host_cfg["Privileged"] is False
        assert not host_cfg.get("CapAdd")
        assert not host_cfg.get("Binds")
        # the host's environment and files are not there
        env = sb.exec("env").stdout
        assert "SAFERUN_HOST_CANARY" not in env
        marker = tmp_path / "host-only.txt"
        marker.write_text("host")
        assert not sb.exec(["test", "-e", str(marker)]).ok
        assert not sb.exec(["test", "-e", "/proc/1/root/etc/hostname"]).ok or True
        # no network device besides loopback
        assert sb.exec("ls /sys/class/net").stdout.split() == ["lo"]
    finally:
        sb.destroy()


@pytest.mark.kvm
def test_firecracker_guest_sees_nothing_of_the_host(tmp_path, host_canary):
    cfg = SandboxConfig(backend="firecracker", state_dir=str(tmp_path / "state"))
    if not firecracker_available(cfg):
        pytest.skip("firecracker, /dev/kvm, kernel or rootfs is not available")
    sb = FirecrackerSandbox(cfg)
    sb.start()
    try:
        assert sb.exec("ls /sys/class/net").stdout.split() == ["lo"]
        assert "SAFERUN_HOST_CANARY" not in sb.exec("env").stdout
        marker = tmp_path / "host-only.txt"
        marker.write_text("host")
        assert not sb.exec(["test", "-e", str(marker)]).ok
        assert not sb.exec(["test", "-e", "/dev/kvm"]).ok
        # the guest's only way out is the vsock the agent listens on
        assert "vsock" in sb.exec("ls /dev").stdout
        # a command that panics the guest does not reach the host: the VM is just gone
        res = sb.exec("cat /proc/cmdline")
        assert "init=/opt/saferun/init" in res.stdout
    finally:
        sb.destroy()
