"""The guest agent is exercised over TCP; in the VM the same code listens on vsock."""

from __future__ import annotations

import base64
import socket
import sys
import threading

import pytest

from saferun.guest import agent


@pytest.fixture
def served(tmp_path):
    listener = agent.tcp_listener("127.0.0.1:0")
    port = listener.getsockname()[1]
    ws = agent.Workspace(tmp_path / "ws")
    t = threading.Thread(target=agent.serve, args=(listener, ws), daemon=True)
    t.start()

    def call(op: str, **fields):
        with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
            agent.send_frame(s, {"op": op, **fields})
            return agent.recv_frame(s)

    yield call, ws
    listener.close()


def test_file_operations(served):
    call, ws = served
    assert call("ping")["ok"]
    assert call("write", path="d/x.txt", data=base64.b64encode(b"hi").decode())["ok"]
    assert base64.b64decode(call("read", path="d/x.txt")["data"]) == b"hi"
    assert call("exists", path="d/x.txt")["exists"] is True
    assert call("exists", path="zz")["exists"] is False
    assert call("mkdir", path="e/f")["ok"]
    assert set(call("list")["files"]) == {"d/x.txt"}
    assert set(call("dirs")["dirs"]) == {"d", "e", "e/f"}
    assert call("remove", path="d/x.txt")["ok"]
    assert call("remove", path="e/f")["ok"]
    assert call("list")["files"] == {} and set(call("dirs")["dirs"]) == {"d", "e"}
    assert call("sync")["ok"]


def test_exec_runs_in_workspace(served):
    call, ws = served
    r = call(
        "exec",
        cmd=[sys.executable, "-c", "import os,sys; print(os.getcwd()); sys.exit(7)"],
        timeout=60,
    )
    assert r["ok"] and r["exit_code"] == 7
    assert base64.b64decode(r["stdout"]).decode().strip() == str(ws.root)
    r = call("exec", cmd=[sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.5)
    assert r["exit_code"] == 124
    r = call("exec", cmd=["definitely-not-a-program-xyz"], timeout=5)
    assert r["exit_code"] == 127


def test_errors_are_reported_not_raised(served):
    call, ws = served
    r = call("read", path="missing.txt")
    assert r["ok"] is False and "FileNotFoundError" in r["error"]
    r = call("read", path="../escape")
    assert r["ok"] is False and "escapes" in r["error"]
    r = call("nope")
    assert r["ok"] is False and "unknown op" in r["error"]


def test_framing_roundtrip():
    a, b = socket.socketpair()
    try:
        agent.send_frame(a, {"x": [1, 2, 3], "s": "é"})
        assert agent.recv_frame(b) == {"x": [1, 2, 3], "s": "é"}
    finally:
        a.close()
        b.close()
