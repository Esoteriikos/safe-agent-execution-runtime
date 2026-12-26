"""What several forks of one snapshot share, with and without a fresh identity.

Starts one sandbox, snapshots it, then restores K forks twice: once with
`fresh_identity` off, once on. Each fork is probed for its hostname, machine
id, boot id, the random state of the guest agent process, a kernel random
sample, a kernel-generated uuid and its clock. The result lists the fields
every fork of the group had in common and each fork's clock drift from the
host.

Usage: uv run python scripts/fork_identity.py [--backend docker|firecracker] [--forks K]
Writes results/<backend>/fork_identity.json.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import environment, write_result  # noqa: E402

from saferun.sandbox import SandboxConfig, compare_forks, create_sandbox, sandbox_from_snapshot  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="docker")
    parser.add_argument("--image", default="alpine:3.20")
    parser.add_argument("--forks", type=int, default=4)
    args = parser.parse_args()

    base = create_sandbox(SandboxConfig(backend=args.backend, image=args.image))
    base.start()
    base.write_file("marker.txt", b"same snapshot for every fork\n")
    snap = base.snapshot()
    groups = {}
    for fresh in (False, True):
        cfg = SandboxConfig(backend=args.backend, image=args.image, fresh_identity=fresh)
        forks = []
        probes = []
        t0 = time.perf_counter()
        for _ in range(args.forks):
            forks.append(sandbox_from_snapshot(snap, config=cfg))
        restore_s = time.perf_counter() - t0
        try:
            for f in forks:
                probes.append(f.probe())
        finally:
            for f in forks:
                f.destroy()
        report = compare_forks(probes, host_time=time.time())
        report["restore_all_s"] = restore_s
        report["probes"] = probes
        groups["with_fresh_identity" if fresh else "without_fresh_identity"] = report
        label = "with" if fresh else "without"
        print(
            f"{label} fresh identity: {args.forks} forks share {report['shared'] or 'nothing'}, "
            f"clock drift {max(report['clock_drift_s']):.1f}s max"
        )
    base.destroy()
    base.remove_snapshots()
    payload = {
        "command": (
            f"uv run python scripts/fork_identity.py --backend {args.backend} --forks {args.forks}"
        ),
        "environment": environment(args.backend),
        "forks": args.forks,
        **groups,
    }
    print(f"wrote {write_result('fork_identity', payload)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
