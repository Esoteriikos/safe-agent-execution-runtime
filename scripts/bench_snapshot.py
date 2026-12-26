"""Time and disk per snapshot and per fork, against starting a fresh container.

The workspace holds a few megabytes of files. Baseline: start a new sandbox
from the base image and copy the workspace in, which is what "fresh container
per attempt" costs. Snapshot: `snapshot()` on a running sandbox. Fork: start a
sandbox from that snapshot.

Usage: uv run python scripts/bench_snapshot.py [--backend docker|firecracker] [--repeat N] [--mib M]
Writes results/<backend>/snapshot_fork.json.
"""

from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import environment, write_result  # noqa: E402
from saferun.sandbox import SandboxConfig, create_sandbox, sandbox_from_snapshot  # noqa: E402


def fill(sb, mib: int) -> None:
    chunk = os.urandom(256 * 1024)
    for i in range(mib * 4):
        sb.write_file(f"data/part{i:04d}.bin", chunk)
    for i in range(50):
        sb.write_file(f"src/mod{i}.py", f"VALUE = {i}\n".encode())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="docker")
    parser.add_argument("--image", default="alpine:3.20")
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--mib", type=int, default=8)
    args = parser.parse_args()
    cfg = SandboxConfig(backend=args.backend, image=args.image)

    base = create_sandbox(cfg)
    t0 = time.perf_counter()
    base.start()
    start_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    fill(base, args.mib)
    fill_s = time.perf_counter() - t0
    files = len(base.list_files())
    print(
        f"base sandbox started in {start_s:.2f}s, {files} files ({args.mib} MiB) written in {fill_s:.2f}s"
    )

    baseline: list[float] = []
    for _ in range(args.repeat):
        t0 = time.perf_counter()
        fresh = create_sandbox(cfg)
        fresh.start()
        fill(fresh, args.mib)
        baseline.append(time.perf_counter() - t0)
        fresh.destroy()
    print(f"baseline fresh sandbox + workspace copy: {statistics.median(baseline):.2f}s median")

    snaps: list[float] = []
    sizes: list[int] = []
    refs = []
    for _ in range(args.repeat):
        t0 = time.perf_counter()
        ref = base.snapshot()
        snaps.append(time.perf_counter() - t0)
        refs.append(ref)
        sizes.append(base.snapshot_size_bytes(ref))
    print(
        f"snapshot: {statistics.median(snaps):.2f}s median, {statistics.median(sizes) / 1e6:.1f} MB"
    )

    forks: list[float] = []
    for ref in refs:
        t0 = time.perf_counter()
        child = sandbox_from_snapshot(ref, config=cfg)
        assert child.exists("src/mod0.py")
        forks.append(time.perf_counter() - t0)
        child.destroy()
    print(f"fork from snapshot: {statistics.median(forks):.2f}s median")

    base.destroy()
    base.remove_snapshots()

    payload = {
        "command": f"uv run python scripts/bench_snapshot.py --backend {args.backend} --repeat {args.repeat} --mib {args.mib}",
        "environment": environment(args.backend),
        "workspace": {"files": files, "mib": args.mib},
        "repeat": args.repeat,
        "baseline_fresh_sandbox_s": {"median": statistics.median(baseline), "all": baseline},
        "snapshot_s": {"median": statistics.median(snaps), "all": snaps},
        "snapshot_disk_bytes": {"median": statistics.median(sizes), "all": sizes},
        "fork_s": {"median": statistics.median(forks), "all": forks},
        "base_start_s": start_s,
    }
    print(f"wrote {write_result('snapshot_fork', payload)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
