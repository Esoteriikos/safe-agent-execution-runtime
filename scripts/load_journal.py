"""Load test: journal overhead per step and undo time on a long run.

One sandbox, a workspace of F files, then N steps that each write one file
through the journaled tools, insert one row through the journaled database
and run one command. The baseline is the same N file writes on a sandbox
with no journal around it. Reports the time per step with and without the
journal, the size the journal and content store reached, and how long the
whole undo took.

Usage: uv run python scripts/load_journal.py [--backend docker|firecracker] [--steps N] [--files F]
Writes results/<backend>/load_journal.json.
"""

from __future__ import annotations

import argparse
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import environment, write_result  # noqa: E402
from saferun.agent.tools import dispatch  # noqa: E402
from saferun.journal import Journal  # noqa: E402
from saferun.runtime import RunContext, RunOptions, undo_run  # noqa: E402
from saferun.sandbox import SandboxConfig, create_sandbox  # noqa: E402


def make_project(root: Path, files: int) -> tuple[Path, Path]:
    src = root / "project"
    (src / "src").mkdir(parents=True)
    for i in range(files):
        (src / "src" / f"mod{i:04d}.py").write_text(f"VALUE = {i}\n")
    db = root / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, step INTEGER, note TEXT)")
    conn.commit()
    conn.close()
    return src, db


def size_of(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="docker")
    parser.add_argument("--image", default="alpine:3.20")
    parser.add_argument("--steps", type=int, default=200)
    parser.add_argument("--files", type=int, default=500)
    args = parser.parse_args()
    cfg = SandboxConfig(backend=args.backend, image=args.image)
    root = Path(tempfile.mkdtemp(prefix="saferun-load-"))
    src, db = make_project(root, args.files)
    payload_text = "x" * 4096 + "\n"

    # baseline: the same writes on a bare sandbox, nothing recorded
    bare = create_sandbox(cfg)
    bare.start()
    bare_times: list[float] = []
    for i in range(args.steps):
        t0 = time.perf_counter()
        bare.write_file(f"src/mod{i % args.files:04d}.py", payload_text.encode())
        bare.exec("true")
        bare_times.append(time.perf_counter() - t0)
    bare.destroy()

    home = root / "home"
    ctx = RunContext(home, cfg, RunOptions(task="load", source_dir=src, db_path=db)).open()
    step_times: list[float] = []
    for i in range(args.steps):
        t0 = time.perf_counter()
        dispatch(
            ctx, "write_file", {"path": f"src/mod{i % args.files:04d}.py", "content": payload_text}
        )
        dispatch(
            ctx,
            "db_execute",
            {"sql": "INSERT INTO events (step, note) VALUES (?, ?)", "params": [i, "n"]},
        )
        dispatch(ctx, "run_command", {"command": "true"})
        step_times.append(time.perf_counter() - t0)
    t0 = time.perf_counter()
    ctx.close("failed")
    close_s = time.perf_counter() - t0
    journal = Journal(home)
    entries = journal.entries(ctx.run_id)
    store_bytes = size_of(home / "store")
    journal_bytes = (home / "journal.sqlite").stat().st_size
    t0 = time.perf_counter()
    report = undo_run(journal, ctx.run_id)
    undo_s = time.perf_counter() - t0
    restored = (
        all(
            (src / "src" / f"mod{i:04d}.py").read_text() == f"VALUE = {i}\n"
            for i in range(args.files)
        )
        and sqlite3.connect(db).execute("SELECT count(*) FROM events").fetchone()[0] == 0
    )

    print(
        f"{args.steps} steps on {args.files} files: journaled step median {statistics.median(step_times):.3f}s"
        f" (file+row+command), bare write+command median {statistics.median(bare_times):.3f}s"
    )
    print(
        f"{len(entries)} actions journaled, store {store_bytes / 1e6:.1f} MB, journal {journal_bytes / 1e6:.1f} MB,"
        f" close (snapshot+apply) {close_s:.2f}s, undo {undo_s:.2f}s, reverted {len(report.reverted)},"
        f" exceptions {len(report.exceptions)}, restored {restored}"
    )
    payload = {
        "command": (
            f"uv run python scripts/load_journal.py --backend {args.backend}"
            f" --steps {args.steps} --files {args.files}"
        ),
        "environment": environment(args.backend),
        "steps": args.steps,
        "files": args.files,
        "bare_step_s": {
            "median": statistics.median(bare_times),
            "p95": sorted(bare_times)[int(0.95 * len(bare_times))],
        },
        "journaled_step_s": {
            "median": statistics.median(step_times),
            "p95": sorted(step_times)[int(0.95 * len(step_times))],
            "total": sum(step_times),
        },
        "actions": len(entries),
        "store_bytes": store_bytes,
        "journal_bytes": journal_bytes,
        "close_s": close_s,
        "undo_s": undo_s,
        "reverted": len(report.reverted),
        "exceptions": len(report.exceptions),
        "restored": restored,
    }
    print(f"wrote {write_result('load_journal', payload)}")
    return 0 if restored and report.clean else 1


if __name__ == "__main__":
    sys.exit(main())
