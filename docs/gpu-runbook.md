# Runbook: measurements on a Linux host with KVM

Every measurement in the README is produced by the `measure` workflow (`.github/workflows/measure.yml`) on GitHub-hosted `ubuntu-24.04` runners, which expose `/dev/kvm`. The same commands run on any x86_64 or aarch64 Linux host with KVM, Docker and `mkfs.ext4`. Run them in this order from the repository root. Expected times are from the runners (4 vCPU).

| step | command | needs | time | fills |
|---|---|---|---|---|
| 1 | `uv sync --frozen` | Python 3.12+, uv | 10 s | |
| 2 | `sudo sh scripts/fetch_firecracker.sh /usr/local/bin` | network | 5 s | |
| 3 | `mkdir -p images && sh scripts/fetch_kernel.sh images/vmlinux` | network | 10 s | |
| 4 | `sudo sh scripts/build_rootfs.sh images/rootfs.ext4 512 && sudo chown $(id -u) images/rootfs.ext4` | Docker, e2fsprogs | 30 s | |
| 5 | `export SAFERUN_FC_KERNEL=$PWD/images/vmlinux SAFERUN_FC_ROOTFS=$PWD/images/rootfs.ext4 SAFERUN_FC_STATE=/tmp/saferun-fc` | | | |
| 6 | `uv run pytest -q -m kvm` | /dev/kvm readable and writable by the user | 10 s | |
| 7 | `uv run python scripts/failing_runs.py --backend firecracker` | KVM | 60 s | README row "failing runs, Firecracker"; `results/firecracker/failing_runs.json` |
| 8 | `uv run python scripts/bench_snapshot.py --backend firecracker` | KVM, 6 GB free disk | 30 s | rows "snapshot" and "fork", Firecracker; `results/firecracker/snapshot_fork.json` |
| 9 | `uv run python scripts/parallel_forks.py --backend firecracker` | KVM, 2 GB RAM free | 10 s | row "4 forks in parallel", Firecracker; `results/firecracker/parallel_forks.json` |
| 10 | `uv run python scripts/fork_identity.py --backend firecracker` | KVM | 10 s | row "machine identity shared by 4 forks", Firecracker; `results/firecracker/fork_identity.json` |
| 11 | `uv run python scripts/load_journal.py --backend firecracker` | KVM | 30 s | row "undo a 200-step run", Firecracker; `results/firecracker/load_journal.json`; the table in `docs/writeup.md` |
| 12 | `uv sync --group ui-test && uv run playwright install --with-deps chromium && uv run python scripts/review_screenshot.py --backend firecracker --out docs/review.png` | KVM, Chromium | 60 s | the README screenshot `docs/review.png`; `results/firecracker/review_screenshot.json` |
| 13 | the same five measurement scripts with `--backend docker` | Docker | 150 s | the Docker rows; `results/docker/` |

If `/dev/kvm` is owned by root only: `sudo chmod 666 /dev/kvm` for the session, or add the user to the `kvm` group.

