"""The same contract is run against every backend that is available."""

from __future__ import annotations

import sys

import pytest

from saferun.sandbox import (
    DockerSandbox,
    SandboxConfig,
    SandboxError,
    normalize_path,
    sandbox_from_snapshot,
)
from support.contract import run_contract
from support.local_sandbox import LocalSandbox, restricted_env

PY = [sys.executable, "-c"]


def test_local_double_contract(tmp_path, host_canary):
    sb = LocalSandbox(SandboxConfig(backend="local"), root=tmp_path)
    sb.start()
    try:
        snap = run_contract(sb, lambda code: [*PY, code])
        # the restricted environment drops host variables
        res = sb.exec([*PY, "import os; print(os.environ.get('SAFERUN_HOST_CANARY','absent'))"])
        assert res.stdout.strip() == "absent"
        # the snapshot can be restored even after the original is gone
        sb.destroy()
        assert not sb.workdir.exists()
        restored = LocalSandbox.from_snapshot(snap, root=tmp_path)
        try:
            assert restored.read_file("from_cmd.txt") == b"x"
        finally:
            restored.destroy()
    finally:
        sb.destroy()
        sb.remove_snapshots()


def test_local_string_command_and_timeout(local_sandbox):
    res = local_sandbox.exec("echo hi")
    assert res.ok and res.stdout.strip() == "hi"
    res = local_sandbox.exec([*PY, "import time; time.sleep(5)"], timeout_s=0.5)
    assert res.exit_code == 124


def test_restricted_env_has_no_host_secrets(tmp_path, host_canary, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "nope")
    env = restricted_env(tmp_path, {"EXTRA": "1"})
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "SAFERUN_HOST_CANARY" not in env
    assert env["HOME"] == str(tmp_path) and env["EXTRA"] == "1"


def test_normalize_path_blocks_escapes():
    assert normalize_path("./a//b\\c") == "a/b/c"
    assert normalize_path("/abs/path") == "abs/path"
    with pytest.raises(SandboxError):
        normalize_path("../etc/passwd")


@pytest.mark.docker
def test_docker_backend_contract():
    sb = DockerSandbox(SandboxConfig(backend="docker", image="python:3.12-alpine"))
    sb.start()
    try:
        snap = run_contract(sb, lambda code: ["python3", "-c", code])
        assert sb.exec("ls /workspace").ok
        # a snapshot image survives the container and can be started again
        sb.destroy()
        restored = sandbox_from_snapshot(snap, config=sb.config)
        try:
            assert restored.read_file("from_cmd.txt") == b"x"
        finally:
            restored.destroy()
    finally:
        sb.destroy()
        sb.remove_snapshots()


@pytest.mark.docker
def test_docker_network_none_blocks_egress():
    sb = DockerSandbox(SandboxConfig(backend="docker", image="alpine:3.20", network="none"))
    sb.start()
    try:
        res = sb.exec("wget -q -T 3 -O - http://example.com", timeout_s=20)
        assert not res.ok
    finally:
        sb.destroy()
