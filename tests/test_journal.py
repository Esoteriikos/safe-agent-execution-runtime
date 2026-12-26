from __future__ import annotations

from saferun.journal import DbAction, FileAction, Journal, NetworkAction
from saferun.sandbox import SnapshotRef


def test_store_roundtrip(tmp_path):
    j = Journal(tmp_path / "home")
    digest = j.store.put(b"hello")
    assert j.store.has(digest) and j.store.get(digest) == b"hello"
    assert j.store.put(b"hello") == digest
    assert j.store.size_bytes() == 5


def test_runs_steps_and_entries(tmp_path):
    j = Journal(tmp_path / "home")
    run = j.create_run("process", task="demo", source_dir="/tmp/x", meta={"a": 1})
    rec = j.get_run(run)
    assert rec.backend == "process" and rec.task == "demo" and rec.status == "running"
    assert rec.meta == {"a": 1} and not rec.staged

    s1 = j.begin_step(run, "write_file", "a.txt")
    s2 = j.begin_step(run, "db_execute", "INSERT")
    assert (s1, s2) == (1, 2)
    j.record(run, s1, FileAction("a.txt", "create", after_hash="x"), reversible=True)
    j.record(
        run,
        s2,
        DbAction("db", "INSERT INTO t VALUES (1)", [], "insert", "t", 1, []),
        reversible=True,
    )
    j.record(
        run,
        s2,
        NetworkAction("POST", "api.example.com", "/x", "h", 201),
        reversible=False,
        reason="remote side effect",
    )
    entries = j.entries(run)
    assert [e.seq for e in entries] == [1, 2, 3]
    assert [e.kind for e in entries] == ["file", "db", "network"]
    assert entries[2].reason == "remote side effect" and not entries[2].reversible
    assert len(j.entries(run, step=2)) == 2
    assert entries[0].action.summary() == "create a.txt"

    j.mark_undone([entries[0].id])
    assert j.entries(run)[0].undone_at is not None
    j.set_status(run, "failed")
    j.set_snapshot(run, SnapshotRef("process", "/snap", "sb-1"))
    j.update_meta(run, b=2)
    rec = j.get_run(run)
    assert rec.status == "failed" and rec.snapshot.ref == "/snap" and rec.meta == {"a": 1, "b": 2}
    assert [r.id for r in j.list_runs()] == [run]
    assert len(j.steps(run)) == 2
