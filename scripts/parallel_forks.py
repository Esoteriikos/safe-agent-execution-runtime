"""Run several forks of one snapshot in parallel and keep the one that passes.

Each fork tries a different candidate change, then runs the project's check.
The experiment compares the wall time of K forks in parallel against K
sequential attempts that each start a fresh sandbox.

Usage: uv run python scripts/parallel_forks.py [--backend docker|firecracker] [--forks K]
Writes results/<backend>/parallel_forks.json.
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import environment, write_result  # noqa: E402
from saferun.sandbox import Sandbox, SandboxConfig, create_sandbox, sandbox_from_snapshot  # noqa: E402

CHECK = "sh check.sh"
CHECK_SCRIPT = "#!/bin/sh\ngrep -q 'answer = 42' src/solution.py\n"


def seed(sb: Sandbox) -> None:
    sb.write_file("check.sh", CHECK_SCRIPT.encode())
    sb.write_file("src/solution.py", b"answer = 0\n")
    for i in range(200):
        sb.write_file(f"src/mod{i}.py", f"VALUE = {i}\n".encode())


def attempt(sb: Sandbox, candidate: int) -> bool:
    sb.write_file("src/solution.py", f"answer = {candidate}\n".encode())
    return sb.exec(CHECK, timeout_s=60).ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="docker")
    parser.add_argument("--image", default="alpine:3.20")
    parser.add_argument("--forks", type=int, default=4)
    args = parser.parse_args()
    cfg = SandboxConfig(backend=args.backend, image=args.image)
    candidates = [41, 7, 42, 13, 99, 42, 1, 3][: args.forks]

    base = create_sandbox(cfg)
    base.start()
    seed(base)
    snap = base.snapshot()

    def fork_attempt(c: int) -> tuple[int, bool, float]:
        t0 = time.perf_counter()
        child = sandbox_from_snapshot(snap, config=cfg)
        try:
            ok = attempt(child, c)
        finally:
            child.destroy()
        return c, ok, time.perf_counter() - t0

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.forks) as pool:
        outcomes = list(pool.map(fork_attempt, candidates))
    parallel_s = time.perf_counter() - t0
    winners = [c for c, ok, _ in outcomes if ok]
    print(f"parallel: {args.forks} forks in {parallel_s:.2f}s, passing candidates {winners}")

    t0 = time.perf_counter()
    seq_outcomes = []
    for c in candidates:
        t1 = time.perf_counter()
        fresh = create_sandbox(cfg)
        fresh.start()
        seed(fresh)
        ok = attempt(fresh, c)
        fresh.destroy()
        seq_outcomes.append((c, ok, time.perf_counter() - t1))
        if ok:
            break  # a sequential search stops at the first pass
    sequential_s = time.perf_counter() - t0
    print(f"sequential: {len(seq_outcomes)} fresh attempts until first pass in {sequential_s:.2f}s")

    base.destroy()
    base.remove_snapshots()

    payload = {
        "command": f"uv run python scripts/parallel_forks.py --backend {args.backend} --forks {args.forks}",
        "environment": environment(args.backend),
        "candidates": candidates,
        "parallel": {
            "wall_s": parallel_s,
            "attempts": [{"candidate": c, "passed": ok, "s": s} for c, ok, s in outcomes],
            "kept": winners[:1],
        },
        "sequential_fresh": {
            "wall_s": sequential_s,
            "attempts": [{"candidate": c, "passed": ok, "s": s} for c, ok, s in seq_outcomes],
        },
    }
    print(f"wrote {write_result('parallel_forks', payload)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
