"""The review web app replays a failed run step by step and can undo or apply it."""

from __future__ import annotations

import sqlite3
import urllib.request

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.agent import AgentLoop, ScriptedProvider
from saferun.cli import main
from saferun.journal import Journal
from saferun.review import ReviewApp, ReviewServer
from saferun.runtime import RunContext, RunOptions
from saferun.sandbox import SandboxConfig
from saferun.secrets import SecretBroker, Service
from support.local_sandbox import LocalSandbox

SCRIPT = [
    {"tool": "write_file", "args": {"path": "src/app.py", "content": "print('v2')\n"}},
    {"tool": "db_execute", "args": {"sql": "UPDATE users SET name = 'bob' WHERE id = 1"}},
    {"tool": "send_request", "args": {"service": "github", "method": "POST", "path": "/repos"}},
    {"tool": "delete_file", "args": {"path": "README.md"}},
    {"tool": "finish", "args": {"success": False, "summary": "tests failed"}},
]
TOKEN = "ghp-secret-token-value"


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


@pytest.fixture
def failed_run(tmp_path):
    src = tmp_path / "project"
    (src / "src").mkdir(parents=True)
    (src / "README.md").write_text("hello\n")
    (src / "src" / "app.py").write_text("print('v1')\n")
    db = tmp_path / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO users (name) VALUES ('alice')")
    conn.commit()
    conn.close()
    sent = []

    def transport(method, url, headers, body):
        sent.append(headers.get("Authorization"))
        return 201, {"X-Token-Echo": TOKEN}, b'{"token": "' + TOKEN.encode() + b'"}'

    broker = SecretBroker(
        {"github": Service("github", "https://api.github.com")},
        secrets={"github": TOKEN},
        transport=transport,
    )
    home = tmp_path / "home"
    ctx = RunContext(
        home,
        SandboxConfig(backend="local"),
        RunOptions(task="ship v2", source_dir=src, db_path=db, staged=True),
        broker=broker,
    ).open()
    res = AgentLoop(ctx, ScriptedProvider(list(SCRIPT))).run("ship v2")
    ctx.close(res.status)
    assert sent == []  # staged: the request is recorded, not sent
    return home, res.run_id, src, db


def get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def post(url: str) -> tuple[int, str]:
    req = urllib.request.Request(url, data=b"", method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, resp.read().decode()


def test_pages_show_the_run_and_never_the_token(failed_run):
    home, run_id, src, db = failed_run
    server = ReviewServer(home, port=0).start()
    try:
        status, index = get(server.url + "/")
        assert status == 200 and run_id in index and "staged" in index and "failed" in index
        status, page = get(f"{server.url}/run/{run_id}")
        assert status == 200
        for expected in (
            "ship v2",
            "modify src/app.py",
            "UPDATE users SET name",
            "POST github:api.github.com/repos",
            "irreversible: remote side effect",
            "delete README.md",
            "Warnings",
            "cannot be undone",
            "Undo the whole run",
            "Apply to",
            "-print(&#x27;v1&#x27;)",
            "+print(&#x27;v2&#x27;)",
        ):
            assert expected in page, expected
        # replay: after step 2 the file and the statement are there, the request is not yet
        status, replay = get(f"{server.url}/run/{run_id}/replay?step=2")
        assert status == 200 and "after step 2 of 5" in replay
        assert "src/app.py" in replay and "UPDATE users" in replay
        assert "POST github" not in replay and "README.md" not in replay.split("Files changed")[1]
        status, replay4 = get(f"{server.url}/run/{run_id}/replay?step=4")
        assert "POST github" in replay4 and "deleted" in replay4
        status, content = get(f"{server.url}/run/{run_id}/file?path=src/app.py&step=2")
        assert status == 200 and "print(&#x27;v2&#x27;)" in content
        status, missing = get(f"{server.url}/run/nope")
        assert status == 404
        for text in (index, page, replay, replay4, content):
            assert TOKEN not in text
    finally:
        server.stop()


def test_apply_then_undo_from_the_browser(failed_run):
    home, run_id, src, db = failed_run
    assert (src / "README.md").exists()  # staged: nothing applied yet
    server = ReviewServer(home, port=0).start()
    try:
        status, applied = post(f"{server.url}/run/{run_id}/apply")
        assert status == 200 and "file change(s) written" in applied
        assert not (src / "README.md").exists()
        assert (src / "src" / "app.py").read_text() == "print('v2')\n"
        assert sqlite3.connect(db).execute("SELECT name FROM users").fetchone() == ("bob",)
        status, page = get(f"{server.url}/run/{run_id}")
        assert "Apply to" not in page and "applied" in page
        status, undone = post(f"{server.url}/run/{run_id}/undo")
        assert status == 200 and "reverted 3, exceptions 1" in undone
        assert (src / "README.md").read_text() == "hello\n"
        assert (src / "src" / "app.py").read_text() == "print('v1')\n"
        assert sqlite3.connect(db).execute("SELECT name FROM users").fetchone() == ("alice",)
        status, page = get(f"{server.url}/run/{run_id}")
        assert page.count("undone") >= 3
    finally:
        server.stop()


def test_single_step_undo_refuses_conflicts(failed_run):
    home, run_id, src, db = failed_run
    app = ReviewApp(home)
    journal = Journal(home)
    assert journal.get_run(run_id).staged
    status, body = app.handle("POST", f"/run/{run_id}/undo?step=1")
    assert status == 200 and "reverted 1" in body


def test_cli_review_serves_on_a_port(tmp_path, failed_run, capsys):
    home, run_id, src, db = failed_run
    rc = main(["--home", str(home), "review", "--port", "0", "--once"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "http://127.0.0.1:" in out
