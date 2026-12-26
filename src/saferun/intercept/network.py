"""Network interception: a recording forward proxy, plus direct recording.

Point HTTP_PROXY inside the sandbox at the proxy. Plain HTTP requests are
forwarded and recorded with method, host, path, request hash and response
status. HTTPS goes through CONNECT, so only the host is visible; the tunnel
is recorded as one action with an unknown status.
"""

from __future__ import annotations

import hashlib
import http.client
import select
import socket
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from saferun.journal import Journal, NetworkAction
from saferun.policy import host_allowed

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def reversibility(method: str) -> tuple[bool, str]:
    if method.upper() in SAFE_METHODS:
        return True, "read-only request; nothing to undo"
    return False, "remote side effect; no compensating request is known"


def request_hash(method: str, host: str, path: str, body: bytes) -> str:
    h = hashlib.sha256()
    h.update(f"{method} {host}{path}\n".encode())
    h.update(body)
    return h.hexdigest()


def record_network(
    journal: Journal,
    run_id: str,
    step: int,
    method: str,
    host: str,
    path: str,
    body: bytes,
    status: int | None,
    service: str | None = None,
) -> int:
    reversible, reason = reversibility(method)
    action = NetworkAction(
        method=method.upper(),
        host=host,
        path=path,
        request_hash=request_hash(method, host, path, body),
        status=status,
        service=service,
    )
    return journal.record(run_id, step, action, reversible=reversible, reason=reason)


class RecordingProxy:
    def __init__(
        self,
        journal: Journal,
        run_id: str,
        step: Callable[[str, str], int],
        host: str = "127.0.0.1",
        port: int = 0,
        allow_hosts: set[str] | None = None,
    ) -> None:
        self.journal = journal
        self.run_id = run_id
        self._step = step
        self.allow_hosts = allow_hosts
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return None

            def _forward(self) -> None:
                parts = urlsplit(self.path)
                if not parts.netloc:
                    self.send_error(400, "proxy needs an absolute URI")
                    return
                target_path = parts.path or "/"
                if parts.query:
                    target_path += "?" + parts.query
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                if not host_allowed(parts.hostname or "", proxy.allow_hosts):
                    proxy._record(self.command, parts.netloc, target_path, body, 403)
                    self.send_error(403, "host not allowed")
                    return
                step = proxy._step("network", f"{self.command} {parts.netloc}{target_path}")
                conn_cls = (
                    http.client.HTTPSConnection
                    if parts.scheme == "https"
                    else http.client.HTTPConnection
                )
                try:
                    upstream = conn_cls(parts.hostname, parts.port, timeout=30)
                    headers = {
                        k: v
                        for k, v in self.headers.items()
                        if k.lower() not in ("proxy-connection", "proxy-authorization")
                    }
                    headers["Connection"] = "close"
                    upstream.request(self.command, target_path, body=body, headers=headers)
                    resp = upstream.getresponse()
                    data = resp.read()
                except OSError as exc:
                    proxy._record(self.command, parts.netloc, target_path, body, None, step)
                    self.send_error(502, str(exc))
                    return
                proxy._record(self.command, parts.netloc, target_path, body, resp.status, step)
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() in ("transfer-encoding", "connection", "content-length"):
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def do_CONNECT(self) -> None:  # noqa: N802
                host, _, port = self.path.partition(":")
                if not host_allowed(host, proxy.allow_hosts):
                    proxy._record("CONNECT", self.path, "", b"", 403)
                    self.send_error(403, "host not allowed")
                    return
                step = proxy._step("network", f"CONNECT {self.path}")
                try:
                    remote = socket.create_connection((host, int(port or 443)), timeout=30)
                except OSError as exc:
                    proxy._record("CONNECT", self.path, "", b"", None, step)
                    self.send_error(502, str(exc))
                    return
                proxy._record("CONNECT", self.path, "", b"", 200, step)
                self.send_response(200, "Connection Established")
                self.end_headers()
                self.close_connection = True
                conns = [self.connection, remote]
                try:
                    while True:
                        readable, _, _ = select.select(conns, [], [], 60)
                        if not readable:
                            break
                        for s in readable:
                            data = s.recv(65536)
                            if not data:
                                return
                            (remote if s is self.connection else self.connection).sendall(data)
                finally:
                    remote.close()

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _record(
        self,
        method: str,
        host: str,
        path: str,
        body: bytes,
        status: int | None,
        step: int | None = None,
    ) -> None:
        if step is None:
            step = self._step("network", f"{method} {host}{path}")
        record_network(self.journal, self.run_id, step, method, host, path, body, status)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> RecordingProxy:
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self) -> RecordingProxy:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
