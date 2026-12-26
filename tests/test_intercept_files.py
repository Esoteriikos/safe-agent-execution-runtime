from __future__ import annotations

import sys

import pytest

from saferun.intercept import FileTools, WorkspaceWatcher
from saferun.journal import Journal


@pytest.fixture
def ctx(tmp_path, process_sandbox):
    j = Journal(tmp_path / "home")
    run = j.create_run("process")
    watcher = WorkspaceWatcher(process_sandbox, j, run)
    process_sandbox.write_file("keep.txt", b"original")
    watcher.sync()
    tools = FileTools(watcher, lambda tool, summary: j.begin_step(run, tool, summary))
    return j, run, watcher, tools, process_sandbox


def test_tools_record_each_change(ctx):
    j, run, watcher, tools, sb = ctx
    tools.write_file("new.txt", "hello")
    tools.write_file("keep.txt", "changed")
    tools.make_dir("d/e")
    tools.append_file("new.txt", " world")
    tools.move_file("new.txt", "d/moved.txt")
    tools.delete_file("keep.txt")
    ops = [(e.action.op, e.action.path) for e in j.entries(run)]
    assert ops == [
        ("create", "new.txt"),
        ("modify", "keep.txt"),
        ("mkdir", "d"),
        ("mkdir", "d/e"),
        ("modify", "new.txt"),
        ("create", "d/moved.txt"),
        ("delete", "new.txt"),
        ("delete", "keep.txt"),
    ]
    entries = j.entries(run)
    assert j.store.get(entries[1].action.before_hash) == b"original"
    assert j.store.get(entries[1].action.after_hash) == b"changed"
    assert j.store.get(entries[-1].action.before_hash) == b"changed"
    assert all(e.reversible for e in entries)
    assert {s[2] for s in j.steps(run)} >= {"write_file", "move_file", "delete_file"}


def test_watcher_sees_changes_made_by_commands(ctx):
    j, run, watcher, tools, sb = ctx
    step = j.begin_step(run, "run_command", "python")
    sb.exec(
        [
            sys.executable,
            "-c",
            "import os; os.makedirs('out'); open('out/x.txt','w').write('x');"
            " open('keep.txt','a').write('!'); ",
        ]
    )
    actions = watcher.record_changes(step)
    assert [(a.op, a.path) for a in actions] == [
        ("mkdir", "out"),
        ("modify", "keep.txt"),
        ("create", "out/x.txt"),
    ]
    assert watcher.record_changes(step) == []
    sb.remove("out/x.txt")
    sb.remove("out")
    actions = watcher.record_changes(step)
    assert [(a.op, a.path) for a in actions] == [("delete", "out/x.txt"), ("rmdir", "out")]


def test_ignore_patterns(ctx):
    j, run, watcher, tools, sb = ctx
    watcher.add_ignore("app.sqlite", "cache/*")
    sb.write_file("app.sqlite", b"db")
    sb.write_file("app.sqlite-journal", b"j")
    sb.write_file("cache/c.txt", b"c")
    sb.write_file("real.txt", b"r")
    step = j.begin_step(run, "x", "")
    actions = watcher.record_changes(step)
    assert [a.path for a in actions] == ["real.txt"]
