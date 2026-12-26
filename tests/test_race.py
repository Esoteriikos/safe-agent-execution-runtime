"""Several candidates from one start; the best is kept staged, the rest leave nothing."""

from __future__ import annotations

import json
import sqlite3
import sys

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.agent import AgentLoop, ScriptedProvider
from saferun.cli import main
from saferun.journal import Journal
from saferun.race import Candidate, race
from saferun.runtime import RunContext, RunOptions, apply_run
from saferun.sandbox import SandboxConfig
from support.local_sandbox import LocalSandbox

PY = sys.executable
CHECK = [PY, "-c", "import sys; sys.exit(0 if open('answer.txt').read().strip() == '42' else 1)"]


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


@pytest.fixture
def project(tmp_path):
    src = tmp_path / "project"
    src.mkdir()
    (src / "answer.txt").write_text("0\n")
    (src / "README.md").write_text("keep me\n")
    db = tmp_path / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, who TEXT)")
    conn.commit()
    conn.close()
    return src, db


def steps(answer: str, extra: list[dict] | None = None, success: bool = True) -> list[dict]:
    out = [
        {"tool": "write_file", "args": {"path": "answer.txt", "content": f"{answer}\n"}},
        {"tool": "db_execute", "args": {"sql": f"INSERT INTO attempts (who) VALUES ('{answer}')"}},
    ]
    out += extra or []
    out.append({"tool": "finish", "args": {"success": success, "summary": f"wrote {answer}"}})
    return out


def scripted(name: str, script: list[dict]) -> Candidate:
    return Candidate(name, lambda: ScriptedProvider(list(script)))


@pytest.mark.parametrize("parallel", [True, False])
def test_best_candidate_is_kept_and_losers_leave_nothing(tmp_path, project, parallel):
    src, db = project
    home = tmp_path / "home"
    candidates = [
        scripted("wrong", steps("41")),
        scripted(
            "right-but-messy", steps("42", [{"tool": "delete_file", "args": {"path": "README.md"}}])
        ),
        scripted("right", steps("42")),
        scripted("gives-up", steps("7", success=False)),
    ]
    result = race(
        home,
        SandboxConfig(backend="local"),
        candidates,
        "make answer.txt say 42",
        source_dir=src,
        db_path=db,
        check=CHECK,
        parallel=parallel,
    )
    assert result.winner is not None and result.winner.name == "right"
    passed = {o.name for o in result.outcomes if o.passed}
    assert passed == {"right", "right-but-messy"}  # fewer actions wins among passing ones
    # nothing reached the source directory or the database: every candidate ran staged
    assert (src / "answer.txt").read_text() == "0\n" and (src / "README.md").exists()
    rows = sqlite3.connect(db).execute("SELECT who FROM attempts").fetchall()
    assert rows == []
    journal = Journal(home)
    statuses = {journal.get_run(o.run_id).status for o in result.outcomes if o is not result.winner}
    assert statuses == {"discarded"}
    assert journal.get_run(result.winner.run_id).meta["race_winner"] is True
    assert journal.get_run(result.winner.run_id).status == "succeeded"
    # losers' staged copies are gone, the winner's stays until it is applied
    assert not (home / "stage" / result.outcomes[0].run_id).exists()
    files, statements = apply_run(journal, result.winner.run_id)
    assert (files, statements) == (1, 1)
    assert (src / "answer.txt").read_text() == "42\n"
    assert sqlite3.connect(db).execute("SELECT who FROM attempts").fetchall() == [("42",)]
    assert "kept" in result.text() and "discarded" in result.text()


def test_a_fork_that_writes_what_the_snapshot_holds_records_nothing(tmp_path, project):
    """The journal records content changes, not write calls: a candidate that writes
    the very bytes the parent left behind has no action to show, and that is right."""
    src, db = project
    home = tmp_path / "home"
    parent = RunContext(
        home,
        SandboxConfig(backend="local"),
        RunOptions(task="parent", source_dir=src, db_path=db, staged=True),
    ).open()
    r = AgentLoop(parent, ScriptedProvider(steps("42"))).run("parent")
    parent.close(r.status)
    snap = Journal(home).get_run(r.run_id).snapshot
    result = race(
        home,
        SandboxConfig(backend="local"),
        [scripted("same", steps("42")), scripted("other", steps("43"))],
        "task",
        snapshot=snap,
        source_dir=src,
        db_path=db,
        parent_run=r.run_id,
        parallel=False,
    )
    journal = Journal(home)
    by_name = {o.name: o for o in result.outcomes}
    same = [e.action.kind for e in journal.entries(by_name["same"].run_id)]
    other = [e.action.kind for e in journal.entries(by_name["other"].run_id)]
    assert same == ["db"]  # the insert is new; the identical file write is not a change
    assert other == ["file", "db"]
    assert by_name["same"].actions == 1 and by_name["other"].actions == 2


def test_no_winner_when_nothing_passes(tmp_path, project):
    src, db = project
    result = race(
        tmp_path / "home",
        SandboxConfig(backend="local"),
        [scripted("a", steps("1")), scripted("b", steps("2"))],
        "task",
        source_dir=src,
        db_path=db,
        check=CHECK,
    )
    assert result.winner is None
    assert all(o.check_ok is False for o in result.outcomes)
    assert "nothing kept" in result.text()
    assert (src / "answer.txt").read_text() == "0\n"
    journal = Journal(tmp_path / "home")
    assert {journal.get_run(o.run_id).status for o in result.outcomes} == {"discarded"}


def test_without_check_the_agents_own_verdict_decides(tmp_path, project):
    src, db = project
    result = race(
        tmp_path / "home",
        SandboxConfig(backend="local"),
        [scripted("fails", steps("1", success=False)), scripted("ok", steps("2"))],
        "task",
        source_dir=src,
        db_path=db,
    )
    assert result.winner is not None and result.winner.name == "ok"
    assert result.winner.check_ok is None


def test_candidates_fork_from_a_snapshot(tmp_path, project):
    """Candidates started from a finished run's snapshot see that run's files."""
    from saferun.agent import AgentLoop
    from saferun.runtime import RunContext, RunOptions

    src, db = project
    home = tmp_path / "home"
    ctx = RunContext(
        home,
        SandboxConfig(backend="local"),
        RunOptions(task="prepare", source_dir=src, db_path=db, staged=True),
    ).open()
    prep = [
        {"tool": "write_file", "args": {"path": "hint.txt", "content": "42\n"}},
        {"tool": "finish", "args": {"success": True, "summary": "hint written"}},
    ]
    res = AgentLoop(ctx, ScriptedProvider(prep)).run("prepare")
    ctx.close(res.status)
    parent = Journal(home).get_run(res.run_id)
    copy = "copy hint.txt answer.txt" if sys.platform == "win32" else "cp hint.txt answer.txt"
    copy_hint = [
        {"tool": "run_command", "args": {"command": copy}},
        {"tool": "finish", "args": {"success": True, "summary": "copied"}},
    ]
    result = race(
        home,
        SandboxConfig(backend="local"),
        [scripted("from-hint", copy_hint)],
        "use the hint",
        snapshot=parent.snapshot,
        source_dir=src,
        db_path=db,
        check=CHECK,
        parent_run=parent.id,
    )
    assert result.winner is not None
    assert Journal(home).get_run(result.winner.run_id).parent_run == parent.id


def test_cli_race(tmp_path, project, capsys):
    src, db = project
    home = str(tmp_path / "home")
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps({"task": "answer", "steps": steps("41")}))
    b.write_text(json.dumps({"task": "answer", "steps": steps("42")}))
    (src / "check.py").write_text(
        "import sys; sys.exit(open('answer.txt').read().strip() != '42')\n"
    )
    check = f"{PY} check.py"
    rc = main(
        [
            "--home",
            home,
            "race",
            "--backend",
            "local",
            "--script",
            str(a),
            "--script",
            str(b),
            "--workdir",
            str(src),
            "--db",
            str(db),
            "--check",
            check,
            "--apply",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "b " in out and "[kept]" in out and "[discarded]" in out
    assert (src / "answer.txt").read_text() == "42\n"
    assert sqlite3.connect(db).execute("SELECT who FROM attempts").fetchall() == [("42",)]
