"""Failure tests: the journal is enough to undo a run that did not end well.

A host process that dies mid-run, a sandbox that disappears between two
tool calls, an undo that is run twice: in every case the files and the
database go back to the starting state and the report says what happened.
"""

from __future__ import annotations

import sqlite3

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.agent import AgentLoop, ScriptedProvider
from saferun.agent.tools import dispatch
from saferun.journal import Journal
from saferun.runtime import RunContext, RunOptions, undo_run
from saferun.sandbox import SandboxConfig
from support.local_sandbox import LocalSandbox


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


def make_project(root):
    src = root / "project"
    (src / "src").mkdir(parents=True)
    (src / "README.md").write_text("hello\n")
    (src / "src" / "app.py").write_text("print('v1')\n")
    db = root / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO users (name) VALUES ('alice')")
    conn.commit()
    conn.close()
    return src, db


def state(src, db):
    files = {p.relative_to(src).as_posix(): p.read_bytes() for p in src.rglob("*") if p.is_file()}
    rows = sqlite3.connect(db).execute("SELECT * FROM users ORDER BY id").fetchall()
    return files, rows


def test_undo_after_the_host_process_died_mid_run(tmp_path):
    """Steps were journaled, then the process that ran the agent is gone before close()."""
    src, db = make_project(tmp_path)
    start = state(src, db)
    home = tmp_path / "home"
    ctx = RunContext(
        home, SandboxConfig(backend="local"), RunOptions(task="t", source_dir=src, db_path=db)
    ).open()
    dispatch(ctx, "write_file", {"path": "src/app.py", "content": "print('v2')\n"})
    dispatch(ctx, "db_execute", {"sql": "INSERT INTO users (name) VALUES ('bob')"})
    dispatch(ctx, "delete_file", {"path": "README.md"})
    ctx.db.commit()
    # the run is unstaged, so the file changes are applied at close(); a crash
    # before that leaves the source directory untouched and the database changed
    assert (src / "README.md").exists()
    assert len(sqlite3.connect(db).execute("SELECT * FROM users").fetchall()) == 2
    ctx.sandbox.destroy()  # the sandbox is gone too
    del ctx
    journal = Journal(home)
    run = journal.list_runs()[-1]
    assert run.status == "running"
    report = undo_run(journal, run.id)
    assert report.clean and len(report.reverted) == 3
    assert state(src, db) == start
    assert all(e.undone_at for e in journal.entries(run.id))


def test_sandbox_vanishes_between_two_tool_calls(tmp_path):
    src, db = make_project(tmp_path)
    start = state(src, db)
    home = tmp_path / "home"
    ctx = RunContext(
        home, SandboxConfig(backend="local"), RunOptions(task="t", source_dir=src, db_path=db)
    ).open()
    sandbox = ctx.sandbox

    class Dying(ScriptedProvider):
        def complete(self, messages, tools):
            reply = super().complete(messages, tools)
            if self.cursor == 3:  # after the second tool call is issued, the sandbox dies
                sandbox.destroy()
            return reply

    script = [
        {"tool": "write_file", "args": {"path": "src/app.py", "content": "print('v2')\n"}},
        {"tool": "db_execute", "args": {"sql": "UPDATE users SET name = 'bob'"}},
        {"tool": "run_command", "args": {"command": "echo hi"}},
        {"tool": "write_file", "args": {"path": "late.txt", "content": "x"}},
        {"tool": "finish", "args": {"success": True, "summary": "done?"}},
    ]
    result = AgentLoop(ctx, Dying(script)).run("t")
    ctx.close(result.status)
    tool_results = [m["content"] for m in result.messages if m.get("role") == "tool"]
    assert tool_results[2].startswith("error:") and "not started" in tool_results[2]
    assert tool_results[3].startswith("error:")
    journal = Journal(home)
    entries = journal.entries(result.run_id)
    assert [e.action.summary() for e in entries] == [
        "modify src/app.py",
        "app.sqlite: UPDATE users SET name = 'bob'",
    ]
    # close() lands what the journal holds, nothing more: the recorded file change
    # reaches the source directory, the dead sandbox adds no phantom deletions
    assert (src / "src" / "app.py").read_text() == "print('v2')\n"
    assert (src / "README.md").exists() and not (src / "late.txt").exists()
    report = undo_run(journal, result.run_id)
    assert report.clean and state(src, db) == start


def test_undo_twice_changes_nothing_more(tmp_path):
    src, db = make_project(tmp_path)
    start = state(src, db)
    home = tmp_path / "home"
    ctx = RunContext(
        home, SandboxConfig(backend="local"), RunOptions(task="t", source_dir=src, db_path=db)
    ).open()
    script = [
        {"tool": "write_file", "args": {"path": "new.txt", "content": "n"}},
        {"tool": "db_execute", "args": {"sql": "DELETE FROM users"}},
        {"tool": "finish", "args": {"success": False, "summary": "no"}},
    ]
    result = AgentLoop(ctx, ScriptedProvider(script)).run("t")
    ctx.close(result.status)
    assert state(src, db) != start
    first = undo_run(ctx.journal, result.run_id)
    assert first.clean and state(src, db) == start
    (src / "later.txt").write_text("made after the undo")
    second = undo_run(ctx.journal, result.run_id)
    assert not second.reverted
    assert {r.status for r in second.results} == {"already_undone"}
    assert (src / "later.txt").exists() and state(src, db)[1] == start[1]
