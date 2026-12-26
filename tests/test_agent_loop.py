from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.agent import AgentLoop, OpenAICompatibleProvider, ScriptedProvider, load_script
from saferun.agent.providers import parse_openai_message
from saferun.runtime import RunContext, RunOptions, undo_run
from saferun.sandbox import SandboxConfig
from support.local_sandbox import LocalSandbox


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


@pytest.fixture
def project(tmp_path):
    src = tmp_path / "project"
    src.mkdir()
    (src / "README.md").write_text("hello\n")
    (src / "src").mkdir()
    (src / "src" / "app.py").write_text("print('v1')\n")
    db = tmp_path / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO users (name) VALUES ('alice')")
    conn.commit()
    conn.close()
    return src, db


def snapshot(src, db):
    files = {p.relative_to(src).as_posix(): p.read_bytes() for p in src.rglob("*") if p.is_file()}
    rows = sqlite3.connect(db).execute("SELECT * FROM users ORDER BY id").fetchall()
    return files, rows


def test_scripted_run_then_undo(tmp_path, project):
    src, db = project
    before = snapshot(src, db)
    steps = [
        {"tool": "write_file", "args": {"path": "src/app.py", "content": "print('v2')\n"}},
        {
            "tool": "db_execute",
            "args": {"sql": "INSERT INTO users (name) VALUES (?)", "params": ["bob"]},
        },
        {"tool": "db_execute", "args": {"sql": "UPDATE users SET name = 'ALICE' WHERE id = 1"}},
        {"tool": "run_command", "args": {"command": "echo g> gen.txt"}},
        {"tool": "delete_file", "args": {"path": "README.md"}},
        {"tool": "read_file", "args": {"path": "src/app.py"}},
        {"tool": "finish", "args": {"success": False, "summary": "tests failed, giving up"}},
    ]
    ctx = RunContext(
        tmp_path / "home",
        SandboxConfig(backend="local"),
        RunOptions(task="bump version", source_dir=src, db_path=db),
    ).open()
    result = AgentLoop(ctx, ScriptedProvider(steps)).run("bump version")
    ctx.close(result.status)
    assert result.status == "failed" and result.steps == 7
    # changes were applied to the host directory and the real database
    assert (src / "src" / "app.py").read_text() == "print('v2')\n"
    assert (src / "gen.txt").read_text().strip() == "g"
    assert not (src / "README.md").exists()
    rows = sqlite3.connect(db).execute("SELECT name FROM users ORDER BY id").fetchall()
    assert rows == [("ALICE",), ("bob",)]
    rec = ctx.journal.get_run(result.run_id)
    assert rec.status == "failed" and rec.snapshot is not None
    assert rec.meta["summary"] == "tests failed, giving up"
    kinds = [e.kind for e in ctx.journal.entries(result.run_id)]
    assert kinds == ["file", "db", "db", "file", "file"]
    # the tool result the model saw mentions the changed file
    tool_msgs = [m for m in result.messages if m["role"] == "tool"]
    assert "files changed: create gen.txt" in tool_msgs[3]["content"]

    report = undo_run(ctx.journal, result.run_id)
    assert report.clean, report.text()
    assert snapshot(src, db) == before


def test_staged_run_touches_nothing_until_applied(tmp_path, project):
    src, db = project
    before = snapshot(src, db)
    steps = [
        {"tool": "write_file", "args": {"path": "new.txt", "content": "n"}},
        {"tool": "db_execute", "args": {"sql": "DELETE FROM users"}},
        {"tool": "send_request", "args": {"service": "github", "method": "POST", "path": "/x"}},
    ]
    from saferun.secrets import SecretBroker, Service

    broker = SecretBroker(
        {"github": Service("github", "http://127.0.0.1:9")}, secrets={"github": "t"}
    )
    ctx = RunContext(
        tmp_path / "home",
        SandboxConfig(backend="local"),
        RunOptions(task="x", source_dir=src, db_path=db, staged=True),
        broker=broker,
    ).open()
    result = AgentLoop(ctx, ScriptedProvider(steps)).run("x")
    ctx.close(result.status)
    assert result.status == "succeeded"
    assert snapshot(src, db) == before
    entries = ctx.journal.entries(result.run_id)
    assert [e.kind for e in entries] == ["file", "db", "network"]
    assert entries[2].action.status is None  # staged: recorded, not sent
    ctx.apply_to_host()
    assert (src / "new.txt").read_text() == "n"


def test_tool_errors_are_returned_to_the_model(tmp_path, project):
    src, db = project
    steps = [
        {"tool": "read_file", "args": {"path": "missing.txt"}},
        {"tool": "db_execute", "args": {"sql": "SELECT 1"}},
        {"tool": "send_request", "args": {"service": "github", "method": "GET", "path": "/"}},
        {"tool": "no_such_tool", "args": {}},
        {"say": "I give up"},
    ]
    ctx = RunContext(
        tmp_path / "home", SandboxConfig(backend="local"), RunOptions(source_dir=src)
    ).open()
    result = AgentLoop(ctx, ScriptedProvider(steps)).run("x")
    ctx.close(result.status)
    tool_msgs = [m["content"] for m in result.messages if m["role"] == "tool"]
    assert tool_msgs[0].startswith("error: FileNotFoundError")
    assert "no database" in tool_msgs[1]
    assert "no secret broker" in tool_msgs[2]
    assert "unknown tool" in tool_msgs[3]
    assert result.status == "succeeded" and result.summary == "I give up"


def test_max_steps(tmp_path, project):
    src, db = project
    steps = [{"tool": "list_files", "args": {}}] * 5
    ctx = RunContext(
        tmp_path / "home", SandboxConfig(backend="local"), RunOptions(source_dir=src)
    ).open()
    result = AgentLoop(ctx, ScriptedProvider(steps), max_steps=3).run("x")
    ctx.close(result.status)
    assert result.status == "max_steps" and result.steps == 3


def test_fork_from_snapshot_continues_where_the_parent_stopped(tmp_path, project):
    src, db = project
    home = tmp_path / "home"
    ctx = RunContext(
        home, SandboxConfig(backend="local"), RunOptions(source_dir=src, staged=True)
    ).open()
    AgentLoop(
        ctx, ScriptedProvider([{"tool": "write_file", "args": {"path": "a.txt", "content": "A"}}])
    ).run("x")
    ctx.close("succeeded")
    parent = ctx.journal.get_run(ctx.run_id)
    child = RunContext(
        home,
        SandboxConfig(backend="local"),
        RunOptions(source_dir=src, staged=True, parent_run=parent.id, snapshot=parent.snapshot),
    ).open()
    assert child.sandbox.read_file("a.txt") == b"A"
    AgentLoop(
        child, ScriptedProvider([{"tool": "write_file", "args": {"path": "b.txt", "content": "B"}}])
    ).run("y")
    child.close("succeeded")
    assert child.journal.get_run(child.run_id).parent_run == parent.id
    assert [e.action.path for e in child.journal.entries(child.run_id)] == ["b.txt"]
    assert not (src / "a.txt").exists()


def test_load_script(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"task": "t", "steps": [{"tool": "list_files"}]}))
    assert load_script(p) == ("t", [{"tool": "list_files"}])
    p.write_text(json.dumps([{"say": "hi"}]))
    assert load_script(p) == ("", [{"say": "hi"}])


class FakeOpenAI(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def log_message(self, *args):
        return None

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeOpenAI.requests.append({"auth": self.headers.get("Authorization"), "body": body})
        n = len(FakeOpenAI.requests)
        if n == 1:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "x.txt", "content": "from model"}),
                        },
                    }
                ],
            }
        else:
            message = {"role": "assistant", "content": "all done"}
        payload = json.dumps({"choices": [{"message": message}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def test_openai_compatible_provider(tmp_path, project):
    src, db = project
    FakeOpenAI.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        provider = OpenAICompatibleProvider(
            base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
            model="test-model",
            api_key="k",
        )
        ctx = RunContext(
            tmp_path / "home",
            SandboxConfig(backend="local"),
            RunOptions(source_dir=src, staged=True),
        ).open()
        result = AgentLoop(ctx, provider).run("write x")
        ctx.close(result.status)
    finally:
        server.shutdown()
        server.server_close()
    assert result.status == "succeeded" and result.summary == "all done"
    assert FakeOpenAI.requests[0]["auth"] == "Bearer k"
    assert FakeOpenAI.requests[0]["body"]["model"] == "test-model"
    assert FakeOpenAI.requests[0]["body"]["tools"][0]["type"] == "function"
    second = FakeOpenAI.requests[1]["body"]["messages"]
    assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "call_abc"
    assert "wrote" in second[-1]["content"]


def test_parse_openai_message_tolerates_bad_json():
    reply = parse_openai_message(
        {"content": "x", "tool_calls": [{"function": {"name": "f", "arguments": "{not json"}}]}
    )
    assert reply.tool_calls[0].arguments == {"_raw": "{not json"}
    assert reply.tool_calls[0].id.startswith("call_")
