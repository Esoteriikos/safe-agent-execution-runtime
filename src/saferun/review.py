"""The review web app: replay a run step by step in the browser, undo or apply it.

Standard library only. `saferun review` serves it on localhost. Pages:

- `/`                      every run, newest first
- `/run/<id>`              the journal of one run, its preview and its warnings
- `/run/<id>/replay?step=k` the workspace, database and network state after step k
- `/run/<id>/file?path=p&step=k` the content of one file after step k
- `POST /run/<id>/undo[?step=k]`, `POST /run/<id>/apply`

Everything shown comes from the journal, which never holds a credential.
"""

from __future__ import annotations

import html
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from saferun.journal import DbAction, FileAction, Journal, NetworkAction
from saferun.report import format_diff
from saferun.runtime import apply_run, undo_run

STYLE = """
body{font:14px/1.45 system-ui,sans-serif;margin:0;color:#1d1d1f;background:#fafafa}
header{background:#111;color:#eee;padding:10px 20px}header a{color:#9cf;text-decoration:none}
main{max-width:1100px;margin:0 auto;padding:16px 20px}
table{border-collapse:collapse;width:100%}td,th{padding:5px 8px;border-bottom:1px solid #e3e3e3;
text-align:left;vertical-align:top}th{background:#f0f0f0}
code,pre{font:12.5px/1.4 ui-monospace,Menlo,Consolas,monospace}pre{background:#fff;border:1px solid
#e3e3e3;padding:10px;overflow:auto}
.ok{color:#1a7f37}.irr{color:#b35900;font-weight:600}.denied{color:#a40000;font-weight:600}
.undone{color:#666;text-decoration:line-through}.warn{background:#fff4e5;border:1px solid #f0c080;
padding:8px 12px;margin:10px 0}.cur{background:#eef6ff}
form{display:inline}button{font:inherit;padding:4px 10px;margin-right:6px}
nav a{margin-right:12px}.muted{color:#666}
"""


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _state_after(journal: Journal, run_id: str, step: int) -> dict[str, object]:
    """What the run has changed up to and including `step`."""
    files: dict[str, dict[str, object]] = {}
    dirs: dict[str, str] = {}
    db: list[tuple[int, DbAction, bool, str]] = []
    net: list[tuple[int, NetworkAction, bool, str]] = []
    for e in journal.entries(run_id):
        if e.step > step:
            break
        a = e.action
        if isinstance(a, FileAction):
            if a.op in ("mkdir", "rmdir"):
                dirs[a.path] = "created" if a.op == "mkdir" else "removed"
                continue
            rec = files.setdefault(a.path, {"first": a.op, "before": a.before_hash})
            rec["op"] = a.op
            rec["after"] = a.after_hash
            rec["step"] = e.step
        elif isinstance(a, DbAction):
            if a.op not in ("read", "transaction"):
                db.append((e.step, a, e.reversible, e.reason))
        elif isinstance(a, NetworkAction):
            net.append((e.step, a, e.reversible, e.reason))
    return {"files": files, "dirs": dirs, "db": db, "net": net}


def _file_label(rec: dict[str, object]) -> str:
    first, last = rec["first"], rec["op"]
    if last == "delete":
        return "deleted" if first != "create" else "created then deleted"
    if first == "create":
        return "created"
    return "modified"


class ReviewApp:
    def __init__(self, home: Path) -> None:
        self.home = Path(home)

    def journal(self) -> Journal:
        return Journal(self.home)

    # ----- pages ------------------------------------------------------
    def page(self, title: str, body: str) -> str:
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>{esc(title)} - saferun</title><style>{STYLE}</style></head><body>"
            "<header><a href='/'>saferun review</a> &nbsp; <span class='muted'>"
            f"{esc(self.home)}</span></header><main>{body}</main></body></html>"
        )

    def index(self) -> str:
        journal = self.journal()
        rows = []
        for rec in reversed(journal.list_runs()):
            entries = journal.entries(rec.id)
            irreversible = sum(1 for e in entries if not e.reversible)
            flags = []
            if rec.staged:
                flags.append("staged")
            if rec.meta.get("applied"):
                flags.append("applied")
            if rec.meta.get("race_winner"):
                flags.append("race winner")
            rows.append(
                f"<tr><td><a href='/run/{esc(rec.id)}'>{esc(rec.id)}</a></td>"
                f"<td>{esc(rec.created_at[:19])}</td><td>{esc(rec.backend)}</td>"
                f"<td>{esc(rec.status)}</td><td>{len(entries)}</td>"
                f"<td class='{'irr' if irreversible else ''}'>{irreversible}</td>"
                f"<td>{esc(' '.join(flags))}</td><td>{esc(rec.task[:80])}</td></tr>"
            )
        table = (
            "<table><tr><th>run</th><th>started</th><th>backend</th><th>status</th>"
            "<th>actions</th><th>irreversible</th><th></th><th>task</th></tr>"
            + "".join(rows)
            + "</table>"
        )
        return self.page("runs", f"<h1>Runs</h1>{table or '<p>no runs yet</p>'}")

    def run(self, run_id: str) -> str:
        journal = self.journal()
        rec = journal.get_run(run_id)
        entries = journal.entries(run_id)
        by_step: dict[int, list] = {}
        for e in entries:
            by_step.setdefault(e.step, []).append(e)
        steps = journal.steps(run_id)
        rows = []
        for step, started, tool, summary in steps:
            denied = tool.startswith("denied:")
            head = (
                f"<tr class='{'denied' if denied else ''}'><td><a href='/run/{esc(run_id)}/replay"
                f"?step={step}'>{step}</a></td><td>{esc(started[11:19])}</td>"
                f"<td>{esc(tool)}</td><td colspan='3'>{esc(summary)}</td></tr>"
            )
            rows.append(head)
            for e in by_step.get(step, []):
                if e.undone_at:
                    cls, flag = "undone", "undone"
                elif e.reversible:
                    cls, flag = "ok", "reversible"
                else:
                    cls, flag = "irr", f"irreversible: {e.reason}"
                rows.append(
                    f"<tr><td></td><td></td><td class='muted'>{esc(e.action.kind)}</td>"
                    f"<td>{esc(e.action.summary())}</td><td class='{cls}'>{esc(flag)}</td></tr>"
                )
        warnings = []
        for step, _s, tool, summary in steps:
            if tool.startswith("denied:"):
                warnings.append(f"step {step}: {tool[7:]} refused ({esc(summary)})")
        for e in entries:
            if not e.reversible and not e.undone_at:
                warnings.append(
                    f"step {e.step}: {esc(e.action.summary())} cannot be undone ({esc(e.reason)})"
                )
        warn_html = (
            "<div class='warn'><b>Warnings</b><ul>"
            + "".join(f"<li>{w}</li>" for w in warnings)
            + "</ul></div>"
            if warnings
            else ""
        )
        base = f"/run/{esc(run_id)}"
        actions = (
            f"<form method='post' action='{base}/undo'><button>Undo the whole run</button></form>"
        )
        if rec.staged and not rec.meta.get("applied") and rec.status != "discarded":
            target = esc(rec.source_dir or "source")
            actions += (
                f"<form method='post' action='{base}/apply'>"
                f"<button>Apply to {target}</button></form>"
            )
        meta = (
            f"<p>task: {esc(rec.task) or '(none)'}<br>backend: {esc(rec.backend)} &nbsp; status: "
            f"{esc(rec.status)}{' &nbsp; staged' if rec.staged else ''}"
            f"{' &nbsp; applied' if rec.meta.get('applied') else ''}<br>"
            f"source: {esc(rec.source_dir or '-')} &nbsp; "
            f"database: {esc(rec.meta.get('db_path') or '-')}"
            + (
                f"<br>forked from <a href='/run/{esc(rec.parent_run)}'>{esc(rec.parent_run)}</a>"
                if rec.parent_run
                else ""
            )
            + "</p>"
        )
        replay_link = (
            f"<p><a href='/run/{esc(run_id)}/replay?step=1'>Replay step by step</a></p>"
            if steps
            else ""
        )
        body = (
            f"<h1>run {esc(run_id)}</h1>{meta}{warn_html}<p>{actions}</p>{replay_link}"
            "<h2>Journal</h2><table><tr><th>step</th><th>time</th><th>tool</th><th>action</th>"
            f"<th>undo</th></tr>{''.join(rows)}</table>"
            f"<h2>Preview</h2><pre>{esc(format_diff(journal, run_id))}</pre>"
        )
        return self.page(run_id, body)

    def replay(self, run_id: str, step: int) -> str:
        journal = self.journal()
        steps = journal.steps(run_id)
        total = len(steps)
        step = max(1, min(step, total)) if total else 0
        state = _state_after(journal, run_id, step)
        nav = f"<nav><a href='/run/{esc(run_id)}'>&larr; run</a>"
        if step > 1:
            nav += f"<a href='/run/{esc(run_id)}/replay?step={step - 1}'>&larr; step {step - 1}</a>"
        if step < total:
            nav += f"<a href='/run/{esc(run_id)}/replay?step={step + 1}'>step {step + 1} &rarr;</a>"
        nav += "</nav>"
        step_rows = "".join(
            f"<tr class='{'cur' if s == step else ''}"
            f"{' denied' if tool.startswith('denied:') else ''}'>"
            f"<td><a href='/run/{esc(run_id)}/replay?step={s}'>{s}</a></td><td>{esc(tool)}</td>"
            f"<td>{esc(summary)}</td></tr>"
            for s, _t, tool, summary in steps
        )
        files = state["files"]
        assert isinstance(files, dict)
        file_rows = "".join(
            f"<tr><td><a href='/run/{esc(run_id)}/file?path={esc(path)}&step={step}'>"
            f"{esc(path)}</a></td>"
            f"<td>{_file_label(rec)}</td><td class='muted'>step {rec['step']}</td></tr>"
            for path, rec in sorted(files.items())
        )
        dirs = state["dirs"]
        assert isinstance(dirs, dict)
        file_rows += "".join(
            f"<tr><td>{esc(path)}/</td><td>directory {esc(label)}</td><td></td></tr>"
            for path, label in sorted(dirs.items())
        )
        db_rows = "".join(
            f"<tr><td>{s}</td><td><code>{esc(' '.join(a.statement.split()))}</code>"
            f"{(' <span class=muted>params=' + esc(a.params) + '</span>') if a.params else ''}</td>"
            f"<td class='{'ok' if rev else 'irr'}'>{'reversible' if rev else esc(reason)}</td></tr>"
            for s, a, rev, reason in state["db"]  # type: ignore[union-attr]
        )
        net_rows = "".join(
            f"<tr><td>{s}</td><td>{esc(a.summary())}</td>"
            f"<td class='{'ok' if rev else 'irr'}'>{'reversible' if rev else esc(reason)}</td></tr>"
            for s, a, rev, reason in state["net"]  # type: ignore[union-attr]
        )
        undo_one = (
            f"<form method='post' action='/run/{esc(run_id)}/undo?step={step}'>"
            f"<button>Undo step {step} only</button></form>"
            if total
            else ""
        )
        body = (
            f"<h1>run {esc(run_id)}: after step {step} of {total}</h1>{nav}"
            f"<p>{undo_one}</p>"
            "<h2>Steps</h2><table><tr><th>step</th><th>tool</th><th>summary</th></tr>"
            f"{step_rows}</table>"
            "<h2>Files changed so far</h2><table><tr><th>path</th><th>change</th><th>last</th></tr>"
            f"{file_rows or '<tr><td colspan=3 class=muted>none</td></tr>'}</table>"
            "<h2>Database statements so far</h2>"
            "<table><tr><th>step</th><th>statement</th><th>undo</th></tr>"
            f"{db_rows or '<tr><td colspan=3 class=muted>none</td></tr>'}</table>"
            "<h2>Network requests so far</h2>"
            "<table><tr><th>step</th><th>request</th><th>undo</th></tr>"
            f"{net_rows or '<tr><td colspan=3 class=muted>none</td></tr>'}</table>"
        )
        return self.page(f"{run_id} step {step}", body)

    def file(self, run_id: str, path: str, step: int) -> str:
        journal = self.journal()
        state = _state_after(journal, run_id, step)
        files = state["files"]
        assert isinstance(files, dict)
        rec = files.get(path)
        if rec is None:
            content = f"<p class='muted'>this file was not changed by step {step}</p>"
        elif rec["after"] is None:
            content = "<p class='muted'>deleted</p>"
        else:
            data = journal.store.get(str(rec["after"]))
            try:
                content = f"<pre>{esc(data.decode('utf-8'))}</pre>"
            except UnicodeDecodeError:
                content = f"<p class='muted'>binary, {len(data)} bytes</p>"
        body = (
            f"<h1>{esc(path)} after step {step}</h1>"
            f"<nav><a href='/run/{esc(run_id)}/replay?step={step}'>&larr; replay</a></nav>{content}"
        )
        return self.page(path, body)

    # ----- actions ----------------------------------------------------
    def undo(self, run_id: str, step: int | None) -> str:
        report = undo_run(self.journal(), run_id, step)
        body = (
            f"<h1>undo {esc(run_id)}{f' step {step}' if step else ''}</h1>"
            f"<nav><a href='/run/{esc(run_id)}'>&larr; run</a></nav><pre>{esc(report.text())}</pre>"
        )
        return self.page("undo", body)

    def apply(self, run_id: str) -> str:
        files, statements = apply_run(self.journal(), run_id)
        body = (
            f"<h1>applied {esc(run_id)}</h1><nav><a href='/run/{esc(run_id)}'>&larr; run</a></nav>"
            f"<p>{files} file change(s) written, {statements} database statement(s) replayed.</p>"
        )
        return self.page("apply", body)

    # ----- routing ----------------------------------------------------
    def handle(self, method: str, raw_path: str) -> tuple[int, str]:
        url = urlsplit(raw_path)
        parts = [p for p in url.path.split("/") if p]
        query = parse_qs(url.query)
        step = int(query["step"][0]) if query.get("step") else None
        try:
            if not parts:
                return 200, self.index()
            if parts[0] != "run" or len(parts) < 2:
                return 404, self.page("not found", "<p>not found</p>")
            run_id = parts[1]
            sub = parts[2] if len(parts) > 2 else ""
            if method == "POST" and sub == "undo":
                return 200, self.undo(run_id, step)
            if method == "POST" and sub == "apply":
                return 200, self.apply(run_id)
            if method != "GET":
                return 405, self.page("method not allowed", "<p>method not allowed</p>")
            if sub == "":
                return 200, self.run(run_id)
            if sub == "replay":
                return 200, self.replay(run_id, step or 1)
            if sub == "file":
                return 200, self.file(run_id, query.get("path", [""])[0], step or 1)
            return 404, self.page("not found", "<p>not found</p>")
        except KeyError as exc:
            return 404, self.page("not found", f"<p>{esc(exc)}</p>")
        except ValueError as exc:
            return 400, self.page("error", f"<p>{esc(exc)}</p>")


class ReviewServer:
    def __init__(self, home: Path, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.app = ReviewApp(home)
        app = self.app

        class Handler(BaseHTTPRequestHandler):
            def _serve(self, method: str) -> None:
                status, body = app.handle(method, self.path)
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                self._serve("GET")

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self._serve("POST")

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer((host, port), Handler)
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> ReviewServer:
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self.server.serve_forever()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
