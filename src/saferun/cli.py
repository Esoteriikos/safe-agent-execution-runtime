"""Command line: run an agent in a sandbox, inspect the journal, undo, fork, diff, apply."""

from __future__ import annotations

import argparse
import contextlib
import sqlite3
import sys
import tempfile
from pathlib import Path

from saferun import __version__
from saferun.agent import AgentLoop, OpenAICompatibleProvider, ScriptedProvider, load_script
from saferun.journal import Journal
from saferun.policy import Policy
from saferun.race import Candidate, race
from saferun.report import format_diff, format_journal
from saferun.review import ReviewServer
from saferun.runtime import RunContext, RunOptions, apply_run, resolve_home, undo_run
from saferun.sandbox import BACKENDS, SandboxConfig
from saferun.secrets import SecretBroker

DEMO_SCRIPT = [
    {
        "tool": "write_file",
        "args": {"path": "src/app.py", "content": "def main():\n    return 'v2'\n"},
    },
    {"tool": "db_execute", "args": {"sql": "INSERT INTO releases (version) VALUES ('2.0.0')"}},
    {"tool": "db_execute", "args": {"sql": "UPDATE users SET plan = 'pro'"}},
    {"tool": "run_command", "args": {"command": "echo built > build.log"}},
    {"tool": "delete_file", "args": {"path": "README.md"}},
    {"tool": "finish", "args": {"success": False, "summary": "tests fail on the new version"}},
]


def _config(args: argparse.Namespace) -> SandboxConfig:
    cfg = SandboxConfig(backend=args.backend)
    if getattr(args, "image", None):
        cfg.image = args.image
    if getattr(args, "network", None):
        cfg.network = args.network
    return cfg


def _policy(args: argparse.Namespace) -> Policy:
    path = getattr(args, "policy", None)
    return Policy.load(path) if path else Policy.from_env()


def _provider(args: argparse.Namespace, task: str) -> tuple[object, str]:
    if args.provider == "scripted":
        if not args.script:
            raise SystemExit("--provider scripted needs --script FILE")
        script_task, steps = load_script(Path(args.script))
        return ScriptedProvider(steps), task or script_task
    return OpenAICompatibleProvider(args.api_base, args.model), task


def cmd_run(args: argparse.Namespace) -> int:
    home = resolve_home(args.home)
    provider, task = _provider(args, args.task or "")
    options = RunOptions(
        task=task,
        source_dir=Path(args.workdir).resolve() if args.workdir else None,
        db_path=Path(args.db).resolve() if args.db else None,
        staged=args.staged,
        policy=_policy(args),
    )
    broker = SecretBroker()
    ctx = RunContext(home, _config(args), options, broker=broker).open()
    print(f"run {ctx.run_id} started on {ctx.sandbox.name}")
    result = AgentLoop(ctx, provider, max_steps=args.max_steps).run(task)
    ctx.close(result.status)
    print(f"run {result.run_id} {result.status}: {result.summary}")
    print(format_journal(ctx.journal, result.run_id))
    if args.staged:
        print(
            f"staged: nothing applied. Preview with `saferun diff {result.run_id}`,"
            f" apply with `saferun apply {result.run_id}`."
        )
    return 0 if result.status == "succeeded" else 1


def cmd_runs(args: argparse.Namespace) -> int:
    journal = Journal(resolve_home(args.home))
    for rec in journal.list_runs():
        n = len(journal.entries(rec.id))
        flag = " staged" if rec.staged else ""
        head = f"{rec.id}  {rec.created_at[:19]}  {rec.backend:<11} {rec.status:<9}"
        print(f"{head} {n:>3} actions{flag}  {rec.task[:50]}")
    return 0


def cmd_journal(args: argparse.Namespace) -> int:
    journal = Journal(resolve_home(args.home))
    print(format_journal(journal, args.run))
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    journal = Journal(resolve_home(args.home))
    print(format_diff(journal, args.run))
    return 0


def cmd_undo(args: argparse.Namespace) -> int:
    journal = Journal(resolve_home(args.home))
    report = undo_run(journal, args.run, args.step)
    print(report.text())
    return 0 if report.clean else 1


def cmd_apply(args: argparse.Namespace) -> int:
    journal = Journal(resolve_home(args.home))
    rec = journal.get_run(args.run)
    try:
        files, statements = apply_run(journal, rec.id)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(f"applied {files} file change(s) to {rec.source_dir}")
    if rec.meta.get("db_path"):
        print(f"replayed {statements} database statement(s) on {rec.meta['db_path']}")
    return 0


def cmd_race(args: argparse.Namespace) -> int:
    """Run every candidate from the same start, keep the best one staged."""
    home = resolve_home(args.home)
    journal = Journal(home)
    candidates: list[Candidate] = []
    for path in args.script or []:
        script_task, steps = load_script(Path(path))
        candidates.append(
            Candidate(Path(path).stem, lambda steps=steps: ScriptedProvider(list(steps)))
        )
        args.task = args.task or script_task
    for i in range(args.n if not args.script else 0):
        candidates.append(
            Candidate(
                f"sample-{i + 1}",
                lambda: OpenAICompatibleProvider(args.api_base, args.model),
            )
        )
    if not candidates:
        raise SystemExit("give --script FILE (repeatable) or --n K with the openai provider")
    snapshot = source_dir = db_path = None
    parent_run = None
    cfg = _config(args)
    if args.run:
        parent = journal.get_run(args.run)
        if parent.snapshot is None:
            raise SystemExit(f"run {parent.id} has no snapshot to fork from")
        snapshot, parent_run = parent.snapshot, parent.id
        source_dir = Path(parent.source_dir) if parent.source_dir else None
        db_path = Path(parent.meta["db_path"]) if parent.meta.get("db_path") else None
        cfg = SandboxConfig(backend=parent.backend)
    if args.workdir:
        source_dir = Path(args.workdir).resolve()
    if args.db:
        db_path = Path(args.db).resolve()
    result = race(
        home,
        cfg,
        candidates,
        args.task or "",
        snapshot=snapshot,
        source_dir=source_dir,
        db_path=db_path,
        check=args.check,
        parent_run=parent_run,
        parallel=not args.sequential,
        max_steps=args.max_steps,
        policy=_policy(args),
    )
    print(result.text())
    if result.winner is None:
        return 1
    print()
    print(format_diff(journal, result.winner.run_id))
    if args.apply:
        files, statements = apply_run(journal, result.winner.run_id)
        print(f"\napplied {files} file change(s) and {statements} database statement(s)")
    return 0


def cmd_fork(args: argparse.Namespace) -> int:
    home = resolve_home(args.home)
    journal = Journal(home)
    parent = journal.get_run(args.run)
    if parent.snapshot is None:
        raise SystemExit(f"run {parent.id} has no snapshot to fork from")
    provider, task = _provider(args, args.task or parent.task)
    options = RunOptions(
        task=task,
        source_dir=Path(parent.source_dir) if parent.source_dir else None,
        db_path=Path(parent.meta["db_path"]) if parent.meta.get("db_path") else None,
        staged=not args.apply,
        parent_run=parent.id,
        snapshot=parent.snapshot,
        policy=_policy(args),
    )
    cfg = SandboxConfig(backend=parent.backend)
    ctx = RunContext(home, cfg, options, broker=SecretBroker()).open()
    print(f"run {ctx.run_id} forked from {parent.id}")
    result = AgentLoop(ctx, provider, max_steps=args.max_steps).run(task)
    ctx.close(result.status)
    print(f"run {result.run_id} {result.status}: {result.summary}")
    print(format_journal(ctx.journal, result.run_id))
    return 0 if result.status == "succeeded" else 1


def cmd_review(args: argparse.Namespace) -> int:
    """Serve the review web app: replay runs step by step, undo or apply them."""
    server = ReviewServer(resolve_home(args.home), host=args.host, port=args.port)
    print(f"review app at {server.url}  (Ctrl-C to stop)")
    if args.once:
        server.start()
        server.stop()
        return 0
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()
    return 0


def make_demo_workspace(root: Path) -> tuple[Path, Path]:
    src = root / "project"
    (src / "src").mkdir(parents=True)
    (src / "README.md").write_text("# demo project\n", encoding="utf-8")
    (src / "src" / "app.py").write_text("def main():\n    return 'v1'\n", encoding="utf-8")
    db = root / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, plan TEXT)")
    conn.execute("CREATE TABLE releases (id INTEGER PRIMARY KEY, version TEXT)")
    conn.executemany(
        "INSERT INTO users (name, plan) VALUES (?, ?)", [("ada", "free"), ("lin", "free")]
    )
    conn.execute("INSERT INTO releases (version) VALUES ('1.0.0')")
    conn.commit()
    conn.close()
    return src, db


def _state(src: Path, db: Path) -> tuple[dict[str, bytes], list[tuple]]:
    files = {p.relative_to(src).as_posix(): p.read_bytes() for p in src.rglob("*") if p.is_file()}
    conn = sqlite3.connect(db)
    rows = (
        conn.execute("SELECT * FROM users").fetchall()
        + conn.execute("SELECT * FROM releases").fetchall()
    )
    conn.close()
    return files, rows


def cmd_demo(args: argparse.Namespace) -> int:
    """A scripted agent edits files and the database, fails, and the run is undone."""
    root = Path(tempfile.mkdtemp(prefix="saferun-demo-"))
    src, db = make_demo_workspace(root)
    home = root / "home"
    before = _state(src, db)
    print(f"workspace {src}")
    ctx = RunContext(
        home, _config(args), RunOptions(task="ship version 2", source_dir=src, db_path=db)
    ).open()
    result = AgentLoop(ctx, ScriptedProvider(DEMO_SCRIPT)).run("ship version 2")
    ctx.close(result.status)
    print(f"run {result.run_id} {result.status}: {result.summary}")
    print(format_journal(ctx.journal, result.run_id))
    print()
    after = _state(src, db)
    changed_files = {
        p for p in set(before[0]) | set(after[0]) if before[0].get(p) != after[0].get(p)
    }
    changed_rows = [r for r in after[1] if r not in before[1]] + [
        r for r in before[1] if r not in after[1]
    ]
    print(f"files changed: {sorted(changed_files)}")
    print(f"database rows changed: {len(changed_rows)}")
    print()
    report = undo_run(ctx.journal, result.run_id)
    print(report.text())
    restored = _state(src, db) == before
    print()
    print("workspace and database match the starting state" if restored else "MISMATCH after undo")
    return 0 if restored and report.clean else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="saferun", description=__doc__)
    parser.add_argument("--version", action="version", version=f"saferun {__version__}")
    parser.add_argument("--home", help="journal directory (default .saferun or $SAFERUN_HOME)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_backend(p: argparse.ArgumentParser) -> None:
        p.add_argument("--backend", default="firecracker", choices=sorted(BACKENDS))
        p.add_argument("--image", help="docker image (docker backend)")
        p.add_argument("--network", help="docker network mode (docker backend)")

    def add_policy(p: argparse.ArgumentParser) -> None:
        p.add_argument("--policy", help="JSON or TOML rules file ($SAFERUN_POLICY)")

    def add_provider(p: argparse.ArgumentParser) -> None:
        p.add_argument("--provider", default="openai", choices=["openai", "scripted"])
        p.add_argument("--script", help="JSON script for the scripted provider")
        p.add_argument("--api-base", help="OpenAI-compatible base URL ($SAFERUN_API_BASE)")
        p.add_argument("--model", help="model name ($SAFERUN_MODEL)")
        p.add_argument("--max-steps", type=int, default=30)

    p = sub.add_parser("run", help="run an agent on a task inside a sandbox")
    p.add_argument("task", nargs="?", help="what the agent should do")
    p.add_argument("--workdir", help="host directory the agent works on")
    p.add_argument("--db", help="sqlite database the agent may change")
    p.add_argument("--staged", action="store_true", help="record changes without applying them")
    add_backend(p)
    add_provider(p)
    add_policy(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("runs", help="list runs")
    p.set_defaults(func=cmd_runs)
    p = sub.add_parser("journal", help="show every action of a run")
    p.add_argument("run")
    p.set_defaults(func=cmd_journal)
    p = sub.add_parser("diff", help="show the changes a run made or staged")
    p.add_argument("run")
    p.set_defaults(func=cmd_diff)
    p = sub.add_parser("undo", help="undo a run, or one step of it")
    p.add_argument("run")
    p.add_argument("--step", type=int)
    p.set_defaults(func=cmd_undo)
    p = sub.add_parser("apply", help="apply a staged run to its source directory and database")
    p.add_argument("run")
    p.set_defaults(func=cmd_apply)
    p = sub.add_parser("fork", help="start a new run from a finished run's snapshot")
    p.add_argument("run")
    p.add_argument("--task")
    p.add_argument("--apply", action="store_true", help="apply the fork's result (default: staged)")
    add_provider(p)
    add_policy(p)
    p.set_defaults(func=cmd_fork)
    p = sub.add_parser("race", help="run several candidates from one start and keep the best")
    p.add_argument("task", nargs="?", help="what every candidate should do")
    p.add_argument("--script", action="append", help="a scripted candidate (repeatable)")
    p.add_argument("--n", type=int, default=3, help="samples from the model when no --script")
    p.add_argument("--check", help="command that must exit 0 for a candidate to pass")
    p.add_argument("--run", help="fork every candidate from this run's snapshot")
    p.add_argument("--workdir", help="host directory the candidates start from")
    p.add_argument("--db", help="sqlite database the candidates may change (staged)")
    p.add_argument("--apply", action="store_true", help="apply the winner right away")
    p.add_argument("--sequential", action="store_true", help="one candidate at a time")
    p.add_argument("--api-base", help="OpenAI-compatible base URL ($SAFERUN_API_BASE)")
    p.add_argument("--model", help="model name ($SAFERUN_MODEL)")
    p.add_argument("--max-steps", type=int, default=30)
    add_backend(p)
    add_policy(p)
    p.set_defaults(func=cmd_race)
    p = sub.add_parser("review", help="web app: replay a run step by step, undo or apply it")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--once", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_review)
    p = sub.add_parser("demo", help="scripted failing run on a throwaway workspace, then undo")
    add_backend(p)
    p.set_defaults(func=cmd_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
