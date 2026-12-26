"""The secret broker: credentials stay on the host, the sandbox calls named actions.

A tool inside the sandbox asks for `send_request("github", "GET", "/user")`.
The broker, which runs outside the sandbox, looks up the service, attaches the
real token, performs the request, and returns the response with every
occurrence of the token replaced. The journal entry is written from the
request without the token, so the token is in no log, file or journal row.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from saferun.intercept.network import record_network
from saferun.journal import Journal

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]
StepFn = Callable[[str, str], int]

REDACTED = "[redacted:{service}]"


@dataclass
class Service:
    name: str
    base_url: str
    header: str = "Authorization"
    header_format: str = "Bearer {token}"
    allowed_methods: frozenset[str] | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)

    def url(self, path: str) -> str:
        return self.base_url.rstrip("/") + "/" + path.lstrip("/")


def default_services() -> dict[str, Service]:
    return {
        "github": Service(
            "github",
            "https://api.github.com",
            extra_headers={"Accept": "application/vnd.github+json"},
        ),
        "openai": Service("openai", "https://api.openai.com/v1"),
        "slack": Service("slack", "https://slack.com/api"),
    }


@dataclass
class BrokerResponse:
    status: int
    headers: dict[str, str]
    body: str
    service: str
    method: str
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "headers": self.headers,
            "body": self.body,
            "service": self.service,
            "method": self.method,
            "path": self.path,
        }


def urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


class SecretBroker:
    def __init__(
        self,
        services: dict[str, Service] | None = None,
        secrets: dict[str, str] | None = None,
        transport: Transport = urllib_transport,
        journal: Journal | None = None,
        run_id: str | None = None,
        step: StepFn | None = None,
        staged: bool = False,
    ) -> None:
        self.services = services if services is not None else default_services()
        self._secrets = dict(secrets) if secrets is not None else self._from_env()
        self.transport = transport
        self.journal = journal
        self.run_id = run_id
        self._step = step
        self.staged = staged

    def _from_env(self) -> dict[str, str]:
        prefix = "SAFERUN_SECRET_"
        return {k[len(prefix) :].lower(): v for k, v in os.environ.items() if k.startswith(prefix)}

    def has_secret(self, service: str) -> bool:
        return bool(self._secrets.get(service))

    def redact(self, text: str) -> str:
        for name, token in self._secrets.items():
            if token:
                text = text.replace(token, REDACTED.format(service=name))
        return text

    def send(
        self,
        service: str,
        method: str,
        path: str,
        body: str | bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> BrokerResponse:
        svc = self.services.get(service)
        if svc is None:
            raise KeyError(f"unknown service {service!r}; known: {sorted(self.services)}")
        method = method.upper()
        if svc.allowed_methods is not None and method not in svc.allowed_methods:
            raise PermissionError(f"{method} is not allowed for {service}")
        token = self._secrets.get(service)
        if not token:
            raise KeyError(
                f"no secret configured for {service}; set SAFERUN_SECRET_{service.upper()}"
            )
        data = body.encode() if isinstance(body, str) else body
        # The journal entry is built from the request as the sandbox sees it: no token.
        step = self._step(service, f"{method} {path}") if self._step else None
        if self.staged:
            self._record(step, method, svc, path, data or b"", None)
            return BrokerResponse(0, {}, "", service, method, path)
        real_headers = {**svc.extra_headers, **(headers or {})}
        real_headers[svc.header] = svc.header_format.format(token=token)
        if data is not None and "Content-Type" not in real_headers:
            real_headers["Content-Type"] = "application/json"
        status, resp_headers, resp_body = self.transport(method, svc.url(path), real_headers, data)
        self._record(step, method, svc, path, data or b"", status)
        return BrokerResponse(
            status=status,
            headers={k: self.redact(v) for k, v in resp_headers.items()},
            body=self.redact(resp_body.decode("utf-8", "replace")),
            service=service,
            method=method,
            path=path,
        )

    def _record(
        self,
        step: int | None,
        method: str,
        svc: Service,
        path: str,
        body: bytes,
        status: int | None,
    ) -> None:
        if self.journal is None or self.run_id is None or step is None:
            return
        host = svc.base_url.split("://", 1)[-1].split("/", 1)[0]
        record_network(
            self.journal, self.run_id, step, method, host, path, body, status, service=svc.name
        )

    def serve(self, host: str = "127.0.0.1", port: int = 0) -> BrokerServer:
        return BrokerServer(self, host, port).start()


class BrokerServer:
    """HTTP front for the broker so code inside the sandbox can call it.

    POST /send with {"service", "method", "path", "body", "headers"}.
    The reply never contains a secret; errors come back as JSON too.
    """

    def __init__(self, broker: SecretBroker, host: str, port: int) -> None:
        self.broker = broker

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return None

            def _reply(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/send":
                    self._reply(404, {"error": "unknown endpoint"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                    resp = broker.send(
                        req["service"],
                        req.get("method", "GET"),
                        req.get("path", "/"),
                        req.get("body"),
                        req.get("headers"),
                    )
                except (KeyError, PermissionError, ValueError) as exc:
                    self._reply(400, {"error": broker.redact(str(exc))})
                    return
                except OSError as exc:
                    self._reply(502, {"error": broker.redact(str(exc))})
                    return
                self._reply(200, resp.to_dict())

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> BrokerServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self) -> BrokerServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
