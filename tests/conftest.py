from __future__ import annotations

import os

import pytest

from saferun.sandbox import ProcessSandbox, SandboxConfig, docker_available

DOCKER_UP = docker_available()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if DOCKER_UP:
        return
    skip = pytest.mark.skip(reason="Docker daemon is not running")
    for item in items:
        if "docker" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def process_sandbox(tmp_path):
    sb = ProcessSandbox(SandboxConfig(backend="process"), root=tmp_path / "sandboxes")
    sb.start()
    yield sb
    sb.destroy()
    sb.remove_snapshots()


@pytest.fixture
def host_canary(monkeypatch):
    monkeypatch.setenv("SAFERUN_HOST_CANARY", "canary-value-should-not-leak")
    return os.environ["SAFERUN_HOST_CANARY"]
