"""The behaviour every sandbox backend must show. Called by per-backend tests."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from saferun.sandbox import Sandbox, SandboxError, SnapshotRef


def run_contract(sb: Sandbox, py_cmd: Callable[[str], list[str]]) -> SnapshotRef:
    sb.write_file("a.txt", b"hello")
    sb.mkdir("sub/dir")
    sb.write_file("sub/dir/b.bin", bytes(range(256)))
    assert sb.read_file("a.txt") == b"hello"
    assert sb.read_file("sub/dir/b.bin") == bytes(range(256))
    assert sb.exists("a.txt") and not sb.exists("nope.txt")
    files = sb.list_files()
    assert set(files) == {"a.txt", "sub/dir/b.bin"}
    assert len(files["a.txt"]) == 64
    assert {"sub", "sub/dir"} <= sb.list_dirs()

    res = sb.exec(py_cmd("print('out'); import sys; sys.stderr.write('err'); sys.exit(3)"))
    assert res.exit_code == 3 and res.stdout.strip() == "out" and "err" in res.stderr

    # commands run in the workspace and their writes are visible through the API
    sb.exec(py_cmd("open('from_cmd.txt','w').write('x')"))
    assert sb.read_file("from_cmd.txt") == b"x"

    snap = sb.snapshot()
    sb.write_file("a.txt", b"changed after snapshot")
    child = sb.fork(snap)
    try:
        assert child.id != sb.id
        assert child.read_file("a.txt") == b"hello"
        assert child.read_file("from_cmd.txt") == b"x"
        child.write_file("only_in_child.txt", b"c")
        assert not sb.exists("only_in_child.txt")
        assert sb.read_file("a.txt") == b"changed after snapshot"
    finally:
        child.destroy()

    sb.pause()
    with pytest.raises(SandboxError):
        sb.exec(py_cmd("print(1)"))
    sb.resume()
    assert sb.exec(py_cmd("print(1)")).ok

    sb.remove("a.txt")
    assert not sb.exists("a.txt")
    sb.remove("sub/dir/b.bin")
    sb.remove("sub/dir")
    assert "sub/dir" not in sb.list_dirs()
    return snap
