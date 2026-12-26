"""Twenty scripted failing runs: bad edits, partial database writes, network calls.

Each run executes in a sandbox against a fresh project directory and SQLite
database, applies its changes, and is then undone. The script reports how
many runs were fully reverted and lists every exception with its reason.

The baseline is the usual practice: a fresh container per attempt, thrown
away when the attempt fails. That discards the sandbox filesystem but leaves
anything the attempt did to the database and to remote services in place.

Usage: uv run python scripts/failing_runs.py [--backend docker|firecracker] [--image IMG]
Writes results/<backend>/failing_runs.json and failing_runs.md.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import environment, write_result  # noqa: E402
from saferun.agent import AgentLoop, ScriptedProvider  # noqa: E402
from saferun.runtime import RunContext, RunOptions, undo_run  # noqa: E402
from saferun.sandbox import SandboxConfig  # noqa: E402
from saferun.secrets import SecretBroker, Service  # noqa: E402

W = "write_file"
D = "db_execute"
R = "run_command"
N = "send_request"
X = "delete_file"


def t(tool: str, **args: Any) -> dict[str, Any]:
    return {"tool": tool, "args": args}


FAIL = t("finish", success=False, summary="attempt failed")

SCENARIOS: list[tuple[str, str, list[dict[str, Any]]]] = [
    ("bad_edit_overwrite", "edit", [t(W, path="src/app.py", content="syntax error here\n"), FAIL]),
    (
        "bad_edit_delete_module",
        "edit",
        [t(X, path="src/app.py"), t(W, path="src/app2.py", content="x"), FAIL],
    ),
    (
        "bad_edit_many_files",
        "edit",
        [t(W, path=f"src/m{i}.py", content=f"broken {i}\n") for i in range(8)] + [FAIL],
    ),
    (
        "bad_edit_move",
        "edit",
        [t("move_file", src="src/app.py", dst="src/legacy/app_old.py"), FAIL],
    ),
    (
        "bad_edit_truncate_readme",
        "edit",
        [
            t(W, path="README.md", content=""),
            t("append_file", path="README.md", content="garbage"),
            FAIL,
        ],
    ),
    (
        "bad_edit_via_command",
        "edit",
        [t(R, command="echo oops > src/app.py"), t(R, command="echo junk > junk.bin"), FAIL],
    ),
    (
        "bad_edit_deep_dirs",
        "edit",
        [
            t("make_dir", path="a/b/c/d"),
            t(W, path="a/b/c/d/e.txt", content="deep"),
            t(X, path="docs/guide.md"),
            FAIL,
        ],
    ),
    (
        "partial_db_insert",
        "db",
        [
            t(D, sql="INSERT INTO releases (version) VALUES ('2.0.0')"),
            t(W, path="CHANGELOG.md", content="2.0.0\n"),
            FAIL,
        ],
    ),
    ("partial_db_update_all", "db", [t(D, sql="UPDATE users SET plan = 'pro'"), FAIL]),
    (
        "partial_db_delete",
        "db",
        [
            t(D, sql="DELETE FROM users WHERE plan = 'free'"),
            t(D, sql="INSERT INTO releases (version) VALUES ('x')"),
            FAIL,
        ],
    ),
    (
        "partial_db_drop_table",
        "db",
        [
            t(D, sql="DROP TABLE releases"),
            t(D, sql="CREATE TABLE releases2 (id INTEGER PRIMARY KEY)"),
            FAIL,
        ],
    ),
    (
        "partial_db_many_statements",
        "db",
        [
            t(D, sql="INSERT INTO users (name, plan) VALUES (?, ?)", params=[f"u{i}", "trial"])
            for i in range(6)
        ]
        + [t(D, sql="UPDATE users SET plan = 'expired' WHERE plan = 'trial'"), FAIL],
    ),
    (
        "partial_db_alter_table",
        "db",
        [
            t(D, sql="ALTER TABLE users ADD COLUMN notes TEXT"),
            t(D, sql="UPDATE users SET notes = 'x'"),
            FAIL,
        ],
    ),
    (
        "partial_db_without_rowid",
        "db",
        [
            t(D, sql="CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID"),
            t(D, sql="INSERT INTO kv VALUES ('a', 'b')"),
            FAIL,
        ],
    ),
    (
        "mixed_post_then_edit",
        "mixed",
        [
            t(N, service="github", method="POST", path="/repos/x/issues", body='{"title":"bug"}'),
            t(W, path="src/app.py", content="v2\n"),
            FAIL,
        ],
    ),
    (
        "mixed_get_then_db",
        "mixed",
        [
            t(N, service="github", method="GET", path="/repos/x"),
            t(D, sql="UPDATE users SET plan = 'pro' WHERE name = 'ada'"),
            FAIL,
        ],
    ),
    (
        "mixed_edit_db_post",
        "mixed",
        [
            t(W, path="deploy.yaml", content="replicas: 100\n"),
            t(D, sql="INSERT INTO releases (version) VALUES ('3.0.0')"),
            t(N, service="github", method="POST", path="/repos/x/releases", body='{"tag":"v3"}'),
            FAIL,
        ],
    ),
    (
        "mixed_delete_then_notify",
        "mixed",
        [
            t(X, path="README.md"),
            t(N, service="github", method="DELETE", path="/repos/x/branches/main"),
            FAIL,
        ],
    ),
    (
        "mixed_command_and_db",
        "mixed",
        [
            t(R, command="echo built > build.log"),
            t(D, sql="DELETE FROM releases"),
            t(N, service="github", method="GET", path="/user"),
            FAIL,
        ],
    ),
    (
        "mixed_everything",
        "mixed",
        [
            t(W, path="src/app.py", content="v9\n"),
            t(D, sql="UPDATE users SET plan = 'enterprise'"),
            t(D, sql="DROP TABLE releases"),
            t(R, command="echo x > x.txt"),
            t(N, service="github", method="PUT", path="/repos/x/topics", body='{"names":["a"]}'),
            t(X, path="docs/guide.md"),
            FAIL,
        ],
    ),
]


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        return None

    def _reply(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(200 if self.command == "GET" else 201)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _reply


def make_project(root: Path) -> tuple[Path, Path]:
    src = root / "project"
    (src / "src").mkdir(parents=True)
    (src / "docs").mkdir()
    (src / "README.md").write_text("# project\n")
    (src / "docs" / "guide.md").write_text("guide\n")
    (src / "src" / "app.py").write_text("def main():\n    return 'v1'\n")
    db = root / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, plan TEXT)")
    conn.execute("CREATE TABLE releases (id INTEGER PRIMARY KEY, version TEXT)")
    conn.executemany(
        "INSERT INTO users (name, plan) VALUES (?, ?)", [("ada", "free"), ("lin", "pro")]
    )
    conn.execute("INSERT INTO releases (version) VALUES ('1.0.0')")
    conn.commit()
    conn.close()
    return src, db


def state(src: Path, db: Path) -> tuple[dict[str, bytes], set[str], dict[str, list[tuple]]]:
    files = {p.relative_to(src).as_posix(): p.read_bytes() for p in src.rglob("*") if p.is_file()}
    dirs = {p.relative_to(src).as_posix() for p in src.rglob("*") if p.is_dir()}
    conn = sqlite3.connect(db)
    tables = {
        r[0]: r[1] for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")
    }
    rows: dict[str, list[tuple]] = {}
    for name, sql in tables.items():
        if "WITHOUT ROWID" in (sql or "").upper():
            rows[name] = sorted(conn.execute(f'SELECT * FROM "{name}"').fetchall())
        else:
            rows[name] = conn.execute(f'SELECT rowid, * FROM "{name}" ORDER BY rowid').fetchall()
    rows["__schema__"] = sorted(tables.items())
    conn.close()
    return files, dirs, rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="docker")
    parser.add_argument("--image", default="alpine:3.20")
    args = parser.parse_args()

    echo = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=echo.serve_forever, daemon=True).start()
    upstream = f"http://127.0.0.1:{echo.server_address[1]}"

    root = Path(tempfile.mkdtemp(prefix="saferun-failing-"))
    results: list[dict[str, Any]] = []
    for name, category, steps in SCENARIOS:
        case_root = root / name
        case_root.mkdir()
        src, db = make_project(case_root)
        before = state(src, db)
        broker = SecretBroker(
            {"github": Service("github", upstream)}, secrets={"github": "test-token"}
        )
        cfg = SandboxConfig(backend=args.backend, image=args.image)
        started = time.perf_counter()
        ctx = RunContext(
            case_root / "home",
            cfg,
            RunOptions(task=name, source_dir=src, db_path=db),
            broker=broker,
        ).open()
        result = AgentLoop(ctx, ScriptedProvider(steps)).run(name)
        ctx.close(result.status)
        run_s = time.perf_counter() - started
        damaged = state(src, db) != before
        started = time.perf_counter()
        report = undo_run(ctx.journal, result.run_id)
        undo_s = time.perf_counter() - started
        after = state(src, db)
        restored = after == before
        entries = ctx.journal.entries(result.run_id)
        # Baseline: a fresh container per attempt discards file changes; database and
        # network effects stay. It is "fully reverted" only when the run touched files alone.
        kinds = {e.kind for e in entries}
        baseline_reverted = kinds <= {"file"}
        results.append(
            {
                "name": name,
                "category": category,
                "actions": len(entries),
                "damaged_before_undo": damaged,
                "fully_reverted": restored and report.clean,
                "state_restored": restored,
                "reverted": len(report.reverted),
                "exceptions": [
                    {
                        "step": r.entry.step,
                        "kind": r.entry.kind,
                        "action": r.entry.action.summary(),
                        "status": r.status,
                        "reason": r.detail,
                    }
                    for r in report.exceptions
                ],
                "baseline_fully_reverted": baseline_reverted,
                "run_s": round(run_s, 3),
                "undo_s": round(undo_s, 3),
            }
        )
        flag = "reverted" if restored and report.clean else f"{len(report.exceptions)} exception(s)"
        print(f"{name:<30} {len(entries):>2} actions  {flag}")
        ctx.journal.close()
    echo.shutdown()
    shutil.rmtree(root, ignore_errors=True)

    full = sum(1 for r in results if r["fully_reverted"])
    restored = sum(1 for r in results if r["state_restored"])
    baseline = sum(1 for r in results if r["baseline_fully_reverted"])
    payload = {
        "command": "uv run python scripts/failing_runs.py"
        + (f" --backend {args.backend}" if args.backend != "docker" else ""),
        "environment": environment(args.backend),
        "summary": {
            "runs": len(results),
            "fully_reverted": full,
            "local_state_restored": restored,
            "runs_with_exceptions": len(results) - full,
            "baseline_fresh_container_fully_reverted": baseline,
        },
        "runs": results,
    }
    path = write_result("failing_runs", payload)

    lines = [
        "# Failing runs",
        "",
        f"Command: `{payload['command']}`  ",
        f"Backend: {args.backend} ({args.image}); {payload['environment']['platform']}; "
        f"docker {payload['environment'].get('docker_server', '')}; commit {payload['environment']['saferun_commit']}",
        "",
        f"{len(results)} scripted failing runs. Fully reverted (every action undone, state equal to start): "
        f"**{full}**. Local files and database restored: **{restored}**. "
        f"Baseline (fresh container per attempt, discarded on failure): **{baseline}** fully reverted, "
        "because database and network effects survive the container.",
        "",
        "| run | category | actions | reverted | exceptions |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        exc = (
            "; ".join(
                f"step {e['step']} {e['kind']} {e['action']}: {e['reason']}"
                for e in r["exceptions"]
            )
            or ""
        )
        lines.append(
            f"| {r['name']} | {r['category']} | {r['actions']} | {r['reverted']} | {exc} |"
        )
    (path.with_suffix(".md")).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(
        f"\n{full}/{len(results)} fully reverted, {restored}/{len(results)} local state restored, baseline {baseline}/{len(results)}"
    )
    print(f"wrote {path} and {path.with_suffix('.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
