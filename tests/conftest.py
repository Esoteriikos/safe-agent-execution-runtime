from __future__ import annotations

import os

import pytest

from saferun.sandbox import SandboxConfig, docker_available
from saferun.sandbox.firecracker import kvm_available
from support.local_sandbox import LocalSandbox

DOCKER_UP = docker_available()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if "docker" in item.keywords and not DOCKER_UP:
            item.add_marker(pytest.mark.skip(reason="Docker daemon is not running"))
        if "kvm" in item.keywords and not kvm_available():
            item.add_marker(pytest.mark.skip(reason="/dev/kvm is not available"))


@pytest.fixture
def local_sandbox(tmp_path):
    sb = LocalSandbox(SandboxConfig(backend="local"), root=tmp_path / "sandboxes")
    sb.start()
    yield sb
    sb.destroy()
    sb.remove_snapshots()


@pytest.fixture
def host_canary(monkeypatch):
    monkeypatch.setenv("SAFERUN_HOST_CANARY", "canary-value-should-not-leak")
    return os.environ["SAFERUN_HOST_CANARY"]
