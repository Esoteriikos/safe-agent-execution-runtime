"""Undo tests, including property tests over random file and database actions."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from saferun.intercept import FileTools, JournaledConnection, WorkspaceWatcher
from saferun.intercept.network import record_network
from saferun.journal import Journal
from saferun.sandbox import SandboxConfig
from saferun.undo import UndoEngine
from support.local_sandbox import LocalSandbox


class Harness:
    """A local sandbox with a journaled file tool set and one sqlite database."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.journal = Journal(root / "home")
        self.sandbox = LocalSandbox(SandboxConfig(backend="local"), root=root / "sb")
        self.sandbox.start()
        self.db_path = root / "app.sqlite"
        raw = sqlite3.connect(self.db_path)
        raw.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, qty INTEGER)")
        raw.executemany("INSERT INTO items (name, qty) VALUES (?, ?)", [("a", 1), ("b", 2)])
        raw.commit()
        raw.close()
        self.run = self.journal.create_run("process")
        self.watcher = WorkspaceWatcher(self.sandbox, self.journal, self.run)
        self.sandbox.write_file("seed.txt", b"seed")
        self.sandbox.write_file("dir/inner.txt", b"inner")
        self.watcher.sync()
        self.files = FileTools(self.watcher, self.step)
        self.db = JournaledConnection(
            sqlite3.connect(self.db_path), self.journal, self.run, self.step, database="app"
        )

    def step(self, tool: str, summary: str) -> int:
        return self.journal.begin_step(self.run, tool, summary)

    def state(self) -> tuple[dict[str, bytes], set[str], list[tuple]]:
        files = {p: self.sandbox.read_file(p) for p in self.sandbox.list_files()}
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT rowid, * FROM items ORDER BY rowid").fetchall()
        conn.close()
        return files, self.sandbox.list_dirs(), rows

    def engine(self) -> UndoEngine:
        return UndoEngine(
            self.journal, self.sandbox, db_opener=lambda name: sqlite3.connect(self.db_path)
        )

    def close(self) -> None:
        self.db.close()
        self.sandbox.destroy()
        self.journal.close()


NAMES = st.sampled_from(
    ["a.txt", "b.txt", "dir/c.txt", "dir/sub/d.txt", "seed.txt", "dir/inner.txt"]
)
CONTENT = st.binary(min_size=0, max_size=20)

file_ops = st.one_of(
    st.tuples(st.just("write"), NAMES, CONTENT),
    st.tuples(st.just("append"), NAMES, CONTENT),
    st.tuples(st.just("delete"), NAMES),
    st.tuples(st.just("mkdir"), st.sampled_from(["newdir", "dir/sub", "dir/sub/deep"])),
    st.tuples(st.just("move"), NAMES, NAMES),
)
db_ops = st.one_of(
    st.tuples(st.just("db_insert"), st.text(min_size=1, max_size=5), st.integers(0, 99)),
    st.tuples(st.just("db_update"), st.integers(0, 99), st.integers(0, 99)),
    st.tuples(st.just("db_delete"), st.integers(0, 99)),
    st.tuples(st.just("db_update_all"), st.integers(0, 99)),
)


def apply_op(h: Harness, op: tuple) -> None:
    kind = op[0]
    if kind == "write":
        h.files.write_file(op[1], op[2])
    elif kind == "append":
        h.files.append_file(op[1], op[2])
    elif kind == "delete":
        if h.sandbox.exists(op[1]):
            h.files.delete_file(op[1])
    elif kind == "mkdir":
        h.files.make_dir(op[1])
    elif kind == "move":
        if op[1] != op[2] and h.sandbox.exists(op[1]):
            h.files.move_file(op[1], op[2])
    elif kind == "db_insert":
        h.db.execute("INSERT INTO items (name, qty) VALUES (?, ?)", (op[1], op[2]))
    elif kind == "db_update":
        h.db.execute("UPDATE items SET qty = ? WHERE qty < ?", (op[1], op[2]))
    elif kind == "db_delete":
        h.db.execute("DELETE FROM items WHERE qty > ?", (op[1],))
    elif kind == "db_update_all":
        h.db.execute("UPDATE items SET name = name || 'x', qty = qty + ?", (op[1],))
    h.db.commit()


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(ops=st.lists(st.one_of(file_ops, db_ops), min_size=1, max_size=12))
def test_undo_whole_run_restores_start_state(tmp_path_factory, ops):
    h = Harness(tmp_path_factory.mktemp("undo"))
    try:
        start = h.state()
        for op in ops:
            apply_op(h, op)
        report = h.engine().undo(h.run)
        assert report.clean, report.text()
        assert h.state() == start
        # a second undo is a no-op
        again = h.engine().undo(h.run)
        assert all(r.status == "already_undone" for r in again.results)
        assert h.state() == start
    finally:
        h.close()


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    ops=st.lists(st.one_of(file_ops, db_ops), min_size=2, max_size=8),
    data=st.data(),
)
def test_undo_single_steps_in_reverse_restores_start_state(tmp_path_factory, ops, data):
    h = Harness(tmp_path_factory.mktemp("undo"))
    try:
        start = h.state()
        for op in ops:
            apply_op(h, op)
        steps = [s[0] for s in h.journal.steps(h.run)]
        for step in reversed(steps):
            report = h.engine().undo(h.run, step=step)
            assert report.clean, report.text()
        assert h.state() == start
    finally:
        h.close()


def test_undo_one_step_refuses_paths_changed_later(tmp_path):
    h = Harness(tmp_path)
    try:
        h.files.write_file("a.txt", "one")
        h.files.write_file("a.txt", "two")
        h.files.write_file("b.txt", "other")
        report = h.engine().undo(h.run, step=1)
        assert [r.status for r in report.results] == ["skipped"]
        assert "later step" in report.results[0].detail
        assert h.sandbox.read_file("a.txt") == b"two"
        report = h.engine().undo(h.run, step=2)
        assert report.clean and h.sandbox.read_file("a.txt") == b"one"
        report = h.engine().undo(h.run, step=1)
        assert report.clean and not h.sandbox.exists("a.txt")
        assert h.sandbox.read_file("b.txt") == b"other"
    finally:
        h.close()


def test_undo_lists_network_and_irreversible_db_actions(tmp_path):
    h = Harness(tmp_path)
    try:
        h.files.write_file("a.txt", "x")
        step = h.step("send_request", "POST github")
        record_network(
            h.journal, h.run, step, "POST", "api.github.com", "/repos", b"{}", 201, "github"
        )
        step = h.step("send_request", "GET github")
        record_network(h.journal, h.run, step, "GET", "api.github.com", "/user", b"", 200, "github")
        h.db.execute("ALTER TABLE items ADD COLUMN note TEXT")
        h.db.commit()
        report = h.engine().undo(h.run)
        assert not report.clean
        by_kind = {(r.entry.kind, r.entry.action.summary()[:4]): r.status for r in report.results}
        assert by_kind[("file", "crea")] == "reverted"
        assert by_kind[("network", "POST")] == "not_reversible"
        assert by_kind[("network", "GET ")] == "reverted"
        assert by_kind[("db", "app:")] == "not_reversible"
        assert len(report.exceptions) == 2
        assert all("no compensating" in r.detail or "ALTER" in r.detail for r in report.exceptions)
        text = report.text()
        assert "reverted 2, exceptions 2" in text
    finally:
        h.close()


def test_undo_reports_failures_without_aborting(tmp_path):
    h = Harness(tmp_path)
    try:
        h.files.write_file("a.txt", "x")
        h.db.execute("INSERT INTO items (name, qty) VALUES ('z', 1)")
        h.db.commit()
        # break the database so the compensation fails
        raw = sqlite3.connect(h.db_path)
        raw.execute("DROP TABLE items")
        raw.commit()
        raw.close()
        report = h.engine().undo(h.run)
        statuses = [r.status for r in report.results]
        assert statuses == ["failed", "reverted"]
        assert "no such table" in report.results[0].detail
    finally:
        h.close()


@pytest.mark.parametrize("op", ["mkdir", "rmdir"])
def test_undo_directories(tmp_path, op):
    h = Harness(tmp_path)
    try:
        if op == "mkdir":
            h.files.make_dir("fresh/one/two")
            assert "fresh/one/two" in h.sandbox.list_dirs()
            assert h.engine().undo(h.run).clean
            assert "fresh" not in h.sandbox.list_dirs()
        else:
            h.files.delete_file("dir/inner.txt")
            h.files.delete_file("dir")
            assert "dir" not in h.sandbox.list_dirs()
            assert h.engine().undo(h.run).clean
            assert h.sandbox.read_file("dir/inner.txt") == b"inner"
    finally:
        h.close()
