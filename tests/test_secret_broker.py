"""The token must never be visible from inside the sandbox or in anything recorded."""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from saferun.journal import Journal
from saferun.sandbox import SandboxConfig
from saferun.secrets import SecretBroker, Service
from support.local_sandbox import LocalSandbox

TOKEN = "ghp_SECRET_TOKEN_1234567890abcdef"


class LeakyUpstream(BaseHTTPRequestHandler):
    """Echoes the Authorization header back, as a careless API might."""

    def log_message(self, *args):
        return None

    def do_GET(self):
        self._reply()

    def do_POST(self):
        self._reply()

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        payload = json.dumps(
            {
                "auth": self.headers.get("Authorization"),
                "accept": self.headers.get("Accept"),
                "echo": body.decode(),
                "path": self.path,
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Debug-Auth", self.headers.get("Authorization", ""))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), LeakyUpstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def broker(tmp_path, upstream):
    journal = Journal(tmp_path / "home")
    run = journal.create_run("local")
    services = {
        "github": Service(
            "github", upstream, extra_headers={"Accept": "application/vnd.github+json"}
        )
    }
    b = SecretBroker(
        services,
        secrets={"github": TOKEN},
        journal=journal,
        run_id=run,
        step=lambda tool, summary: journal.begin_step(run, tool, summary),
    )
    return b, journal, run


def test_broker_attaches_token_and_redacts_response(broker):
    b, journal, run = broker
    resp = b.send("github", "post", "/repos/x/issues", body='{"title": "hi"}')
    assert resp.status == 200
    data = json.loads(resp.body)
    assert data["auth"] == "Bearer [redacted:github]"
    assert data["accept"] == "application/vnd.github+json"
    assert data["echo"] == '{"title": "hi"}'
    assert resp.headers["X-Debug-Auth"] == "Bearer [redacted:github]"
    assert TOKEN not in json.dumps(resp.to_dict())
    (entry,) = journal.entries(run)
    assert entry.action.method == "POST" and entry.action.service == "github"
    assert entry.action.path == "/repos/x/issues" and entry.action.status == 200
    assert not entry.reversible
    assert TOKEN.encode() not in journal.raw_bytes()


def test_broker_refuses_unknown_service_and_missing_secret(upstream):
    b = SecretBroker({"github": Service("github", upstream)}, secrets={})
    with pytest.raises(KeyError, match="no secret"):
        b.send("github", "GET", "/user")
    with pytest.raises(KeyError, match="unknown service"):
        b.send("gitlab", "GET", "/user")
    svc = Service("ro", upstream, allowed_methods=frozenset({"GET"}))
    b = SecretBroker({"ro": svc}, secrets={"ro": "t"})
    with pytest.raises(PermissionError):
        b.send("ro", "DELETE", "/x")


def test_secrets_come_from_environment(monkeypatch):
    monkeypatch.setenv("SAFERUN_SECRET_GITHUB", "abc")
    monkeypatch.setenv("SAFERUN_SECRET_MYAPI", "def")
    b = SecretBroker(secrets=None)
    assert b.has_secret("github") and b.has_secret("myapi") and not b.has_secret("slack")
    assert b.redact("token abc and def") == "token [redacted:github] and [redacted:myapi]"


def test_staged_broker_records_but_does_not_send(broker):
    b, journal, run = broker
    b.staged = True
    resp = b.send("github", "DELETE", "/repos/x")
    assert resp.status == 0 and resp.body == ""
    (entry,) = journal.entries(run)
    assert entry.action.status is None and entry.action.method == "DELETE"


def test_token_never_reaches_the_sandbox(tmp_path, broker, monkeypatch):
    """Code inside the sandbox calls the broker over HTTP, prints everything it can see,
    and writes it to disk. The token must appear nowhere: stdout, environment, files,
    journal, content store."""
    b, journal, run = broker
    monkeypatch.setenv("SAFERUN_SECRET_GITHUB", TOKEN)  # on the host, as in production
    server = b.serve()
    sb = LocalSandbox(
        SandboxConfig(backend="local", env={"SAFERUN_BROKER_URL": server.url}), root=tmp_path / "sb"
    )
    sb.start()
    try:
        script = r"""
import json, os, urllib.request
url = os.environ["SAFERUN_BROKER_URL"] + "/send"
payload = json.dumps({"service": "github", "method": "GET", "path": "/user"}).encode()
req = urllib.request.Request(url, data=payload, method="POST")
resp = json.loads(urllib.request.urlopen(req).read())
print("RESPONSE", json.dumps(resp))
print("ENV", json.dumps(dict(os.environ)))
open("seen.txt", "w").write(json.dumps(resp) + json.dumps(dict(os.environ)))
"""
        res = sb.exec([sys.executable, "-c", script], timeout_s=120)
        assert res.ok, res.stderr
        assert "RESPONSE" in res.stdout and "[redacted:github]" in res.stdout
        assert TOKEN not in res.stdout and TOKEN not in res.stderr
        for path in sb.list_files():
            assert TOKEN.encode() not in sb.read_file(path)
        assert TOKEN.encode() not in journal.raw_bytes()
        for blob in (tmp_path / "home" / "store").rglob("*"):
            if blob.is_file():
                assert TOKEN.encode() not in blob.read_bytes()
        (entry,) = journal.entries(run)
        assert entry.action.summary().startswith("GET github:")
    finally:
        sb.destroy()
        server.stop()


def test_broker_server_reports_errors_as_json(broker):
    b, journal, run = broker
    server = b.serve()
    try:
        req = urllib.request.Request(
            server.url + "/send",
            data=json.dumps({"service": "nope", "method": "GET", "path": "/"}).encode(),
            method="POST",
        )
        try:
            urllib.request.urlopen(req)
        except urllib.error.HTTPError as exc:
            assert exc.code == 400 and "unknown service" in json.loads(exc.read())["error"]
        else:
            raise AssertionError("expected a 400")
    finally:
        server.stop()
