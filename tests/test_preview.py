"""A staged run is a preview: applying it gives exactly what running live would have."""

from __future__ import annotations

import sqlite3

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.agent import AgentLoop, ScriptedProvider
from saferun.journal import Journal
from saferun.report import format_diff
from saferun.runtime import RunContext, RunOptions, apply_run
from saferun.sandbox import SandboxConfig
from support.local_sandbox import LocalSandbox

SCRIPT = [
    {"tool": "write_file", "args": {"path": "src/app.py", "content": "print('v2')\n"}},
    {"tool": "append_file", "args": {"path": "README.md", "content": "more\n"}},
    {"tool": "make_dir", "args": {"path": "docs/new"}},
    {"tool": "delete_file", "args": {"path": "LICENSE"}},
    {"tool": "db_execute", "args": {"sql": "UPDATE users SET name = 'bob' WHERE id = 1"}},
    {"tool": "db_execute", "args": {"sql": "INSERT INTO users (name) VALUES ('carol')"}},
    {"tool": "db_execute", "args": {"sql": "ALTER TABLE users ADD COLUMN notes TEXT"}},
    {"tool": "finish", "args": {"success": True, "summary": "done"}},
]


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


def make_project(root):
    src = root / "project"
    (src / "src").mkdir(parents=True)
    (src / "README.md").write_text("hello\n")
    (src / "LICENSE").write_text("mit\n")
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
    dirs = {p.relative_to(src).as_posix() for p in src.rglob("*") if p.is_dir()}
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
    schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='users'").fetchone()[0]
    conn.close()
    return files, dirs, rows, schema


def run(home, src, db, staged):
    ctx = RunContext(
        home,
        SandboxConfig(backend="local"),
        RunOptions(task="t", source_dir=src, db_path=db, staged=staged),
    ).open()
    res = AgentLoop(ctx, ScriptedProvider(list(SCRIPT))).run("t")
    ctx.close(res.status)
    return res.run_id


def test_staged_then_apply_equals_live_run(tmp_path):
    live_src, live_db = make_project(tmp_path / "live")
    staged_src, staged_db = make_project(tmp_path / "staged")
    start = state(staged_src, staged_db)
    run(tmp_path / "home-live", live_src, live_db, staged=False)
    run_id = run(tmp_path / "home-staged", staged_src, staged_db, staged=True)
    # the preview changed nothing on the host
    assert state(staged_src, staged_db) == start
    journal = Journal(tmp_path / "home-staged")
    preview = format_diff(journal, run_id)
    for expected in (
        "--- src/app.py (modified)",
        "-print('v1')",
        "+print('v2')",
        "--- README.md (modified)",
        "--- LICENSE (deleted)",
        "--- docs/new/ (directory created)",
        "UPDATE users SET name = 'bob'",
        "[irreversible: ALTER TABLE has no recorded compensation]",
    ):
        assert expected in preview, preview
    files, statements = apply_run(journal, run_id)
    assert files == 5 and statements == 3  # 3 files, LICENSE removed, docs and docs/new
    assert state(staged_src, staged_db) == state(live_src, live_db)
    assert journal.get_run(run_id).meta["applied"] is True
