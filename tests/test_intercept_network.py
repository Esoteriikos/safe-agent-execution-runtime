from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from saferun.intercept import RecordingProxy
from saferun.journal import Journal


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return None

    def _reply(self, status: int):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        payload = json.dumps(
            {
                "method": self.command,
                "path": self.path,
                "body": body.decode(),
                "headers": dict(self.headers),
            }
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._reply(200)

    def do_POST(self):
        self._reply(201)


@pytest.fixture
def echo_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def via_proxy(proxy_url: str, url: str, method: str = "GET", data: bytes | None = None):
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url}),
    )
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_proxy_records_requests(tmp_path, echo_server):
    j = Journal(tmp_path / "home")
    run = j.create_run("process")
    with RecordingProxy(j, run, lambda t, s: j.begin_step(run, t, s)) as proxy:
        status, body = via_proxy(proxy.url, f"{echo_server}/items?x=1")
        assert status == 200 and json.loads(body)["path"] == "/items?x=1"
        status, body = via_proxy(proxy.url, f"{echo_server}/items", "POST", b'{"a":1}')
        assert status == 201 and json.loads(body)["body"] == '{"a":1}'
    entries = j.entries(run)
    assert [(e.action.method, e.action.path, e.action.status) for e in entries] == [
        ("GET", "/items?x=1", 200),
        ("POST", "/items", 201),
    ]
    assert entries[0].reversible and not entries[1].reversible
    assert "no compensating request" in entries[1].reason
    assert entries[0].action.host.startswith("127.0.0.1:")
    assert len(entries[1].action.request_hash) == 64


def test_proxy_blocks_hosts_not_allowed(tmp_path, echo_server):
    j = Journal(tmp_path / "home")
    run = j.create_run("process")
    with RecordingProxy(
        j, run, lambda t, s: j.begin_step(run, t, s), allow_hosts={"example.org"}
    ) as proxy:
        status, _ = via_proxy(proxy.url, f"{echo_server}/blocked", "POST", b"x")
    assert status == 403
    (entry,) = j.entries(run)
    assert entry.action.status == 403 and entry.action.method == "POST"
