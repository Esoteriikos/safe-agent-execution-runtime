from __future__ import annotations

import json
import sqlite3

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.cli import main, make_demo_workspace
from support.local_sandbox import LocalSandbox


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


def test_help_and_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert "saferun" in capsys.readouterr().out


def test_demo_runs_end_to_end(capsys):
    assert main(["demo", "--backend", "local"]) == 0
    out = capsys.readouterr().out
    assert "failed: tests fail on the new version" in out
    assert "workspace and database match the starting state" in out
    assert "irreversible" in out


def _run_id(out: str) -> str:
    for line in out.splitlines():
        if line.startswith("run ") and " started" in line:
            return line.split()[1]
    raise AssertionError(out)


def test_run_journal_diff_undo_apply_fork(tmp_path, capsys):
    src, db = make_demo_workspace(tmp_path)
    home = str(tmp_path / "home")
    script = tmp_path / "s.json"
    script.write_text(
        json.dumps(
            {
                "task": "x",
                "steps": [
                    {"tool": "write_file", "args": {"path": "src/app.py", "content": "changed\n"}},
                    {"tool": "db_execute", "args": {"sql": "DELETE FROM users WHERE name = 'ada'"}},
                    {"tool": "finish", "args": {"success": True, "summary": "ok"}},
                ],
            }
        )
    )
    base = ["--home", home]
    # staged run: nothing touched
    rc = main(
        [
            *base,
            "run",
            "--backend",
            "local",
            "--provider",
            "scripted",
            "--script",
            str(script),
            "--workdir",
            str(src),
            "--db",
            str(db),
            "--staged",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    run = _run_id(out)
    assert "staged: nothing applied" in out
    assert (src / "src" / "app.py").read_text() == "def main():\n    return 'v1'\n"
    assert sqlite3.connect(db).execute("SELECT count(*) FROM users").fetchone()[0] == 2

    assert main([*base, "diff", run]) == 0
    out = capsys.readouterr().out
    assert "--- src/app.py (modified)" in out and "+changed" in out and "-    return 'v1'" in out
    assert "DELETE FROM users WHERE name = 'ada'" in out

    assert main([*base, "apply", run]) == 0
    out = capsys.readouterr().out
    assert "applied 1 file change(s)" in out and "replayed 1 database statement(s)" in out
    assert (src / "src" / "app.py").read_text() == "changed\n"
    assert sqlite3.connect(db).execute("SELECT count(*) FROM users").fetchone()[0] == 1

    assert main([*base, "journal", run]) == 0
    out = capsys.readouterr().out
    assert "write_file" in out and "2 actions, 0 irreversible" in out

    assert main([*base, "undo", run]) == 0
    out = capsys.readouterr().out
    assert "reverted 2, exceptions 0" in out
    assert (src / "src" / "app.py").read_text() == "def main():\n    return 'v1'\n"
    assert sqlite3.connect(db).execute("SELECT count(*) FROM users").fetchone()[0] == 2

    # fork from the staged run's snapshot: the child sees the parent's edit, stays staged
    fork_script = tmp_path / "f.json"
    fork_script.write_text(
        json.dumps([{"tool": "read_file", "args": {"path": "src/app.py"}}, {"say": "seen"}])
    )
    assert main([*base, "fork", run, "--provider", "scripted", "--script", str(fork_script)]) == 0
    out = capsys.readouterr().out
    assert f"forked from {run}" in out and "succeeded: seen" in out

    assert main([*base, "runs"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 2 and "staged" in out


def test_undo_step_and_unknown_run(tmp_path, capsys):
    home = str(tmp_path / "home")
    src, db = make_demo_workspace(tmp_path)
    script = tmp_path / "s.json"
    script.write_text(
        json.dumps(
            [
                {"tool": "write_file", "args": {"path": "a.txt", "content": "1"}},
                {"tool": "write_file", "args": {"path": "b.txt", "content": "2"}},
            ]
        )
    )
    main(
        [
            "--home",
            home,
            "run",
            "--backend",
            "local",
            "--provider",
            "scripted",
            "--script",
            str(script),
            "--workdir",
            str(src),
        ]
    )
    run = _run_id(capsys.readouterr().out)
    assert main(["--home", home, "undo", run, "--step", "1"]) == 0
    assert not (src / "a.txt").exists() and (src / "b.txt").exists()
    assert main(["--home", home, "journal", "run-nope"]) == 2
    assert "no run" in capsys.readouterr().err
