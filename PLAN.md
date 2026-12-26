# Plan: safe-agent-execution-runtime

From the roadmap in `Github_Updates/github-roadmap.md`. Standards in `Github_Updates/projects/STANDARDS.md`.

### System B: `safe-agent-execution-runtime`

**Question:** can an agent try something, fail, and leave no damage behind?

**Parts:** microVM sandbox manager, action journal, undo engine, secret broker, review web app.

| Level | Features |
|---|---|
| 1 Works | Start, pause and fork a sandbox; journal of file, network and database actions |
| 2 Measured | Undo a whole run or one step; secrets injected outside the sandbox; time and memory per fork |
| 3 Hard part | Safe forking (fresh identity and random state); preview of changes before they apply; run several forks and keep the best |
| 4 Proven | Rules for allowed sites and commands; replay a failed run in the browser; escape and leak tests; warnings for actions that cannot be undone |

- **Hard problem:** undoing changes across systems that have no shared transaction.
- **Baseline:** containers for isolation, started fresh for each attempt.
- **Done when:** a test suite of failing runs is fully reverted, or each exception is listed, and no secret is readable inside the sandbox.
- **Needs:** Linux with KVM. No GPU.

## Status

Level 2. Levels 1 and 2 are met by real runs on GitHub-hosted KVM runners (Firecracker) and Docker; level 3 is in progress.

Runs still open:

- Failing-run suite on Docker Desktop (Windows laptop): `docker exec` stalls for minutes at a time; two attempts did not finish. The suite's numbers come from the runner. Command: `SAFERUN_RESULTS_DIR=docker-windows uv run python scripts/failing_runs.py --backend docker`.
- Firecracker on a bare-metal KVM host (no nested virtualization): same commands as the `measure` workflow, see `docs/gpu-runbook.md`; the runner numbers stand until then.

What is built:

- Backends: `firecracker` (microVM, primary) and `docker`. The Firecracker backend boots, pauses, takes full snapshots, loads them as forks over the Firecracker API and talks to a guest agent over vsock; its contract test and the three measurement scripts pass on `ubuntu-24.04` runners, which expose `/dev/kvm`.
- Journal, undo, secret broker, agent loop and CLI are backend-independent and tested with a local subprocess double under `tests/support/`.
- Undo property tests: random sequences of up to 12 file and database actions, undone whole or step by step in reverse; workspace and database equal the starting state in every example (65 examples per run).
- The leak test runs code inside a sandbox that calls the broker and prints its whole environment; the token appears in no stdout, environment, file, journal row or content blob.
- Measurements: 20 scripted failing runs, snapshot and fork timings, parallel forks, both backends, in `results/` and the README.
- Level 3 (fresh identity for forks, preview before apply, keep the best of several forks) and level 4 are not merged yet.

## Decisions

- **Backends are pluggable; Firecracker is primary, Docker second.** A subprocess-based sandbox was first written as a product backend for fast tests; it isolates nothing, so it was moved to `tests/support/` as a test double.
- **Each Firecracker VM lives in its own directory and uses relative paths** for the rootfs and the vsock socket. A snapshot's state file keeps those relative paths, so a fork loads the snapshot in a new directory with its own disk copy. Needs confirmation on a KVM host; the alternative is the Firecracker jailer, which gives each VM a chroot with identical absolute paths.
- **The guest agent is init.** No service manager in the guest; the kernel panics and reboots if the agent dies, which is the behaviour a sandbox should have.
- **Files are journaled by diffing the workspace, not by intercepting syscalls.** Same code for every backend; catches writes made by commands as well as by tools. The cost is a full hash of the workspace after each step.
- **Database compensation by table diff, not SQL parsing.** Right for any statement shape, including those with subqueries; limited to rowid tables and to the target table.
- **Secrets go through a broker with named services**, not into the sandbox environment. Code inside the sandbox reaches the broker over HTTP (`SAFERUN_BROKER_URL`) and gets responses with the token removed.
- **Staged runs operate on a copy** of the directory and the database; `apply` replays the recorded statements on the real database. Undo after apply uses compensations recorded on the copy, which is only exact if nothing else wrote to the real database in between. That is the hard problem showing through and is left visible rather than hidden.
- **Undoing one step refuses conflicts** rather than merging: if a later step touched the same path, the report says which step to undo first.
- **Measurements run on GitHub-hosted runners, not only on this laptop.** The standard asks for a Linux host with KVM; GitHub's `ubuntu-24.04` x86_64 runners expose `/dev/kvm` through nested virtualization, so the `measure` workflow installs Firecracker, builds the guest images and runs every measurement on both backends on one machine. Docker Desktop on the Windows laptop stalls on `docker exec` for minutes, so its numbers are kept apart under `results/docker-windows/`.
- **A Firecracker snapshot copies the whole root disk and memory file.** Simple and correct, and the cost shows in the results: 1 GB and about 3 s per snapshot. A copy-on-write disk (a read-only root plus a workspace drive) and diff snapshots of memory are the known fix and are not built.
- **What PLAN.md got wrong:** level 1 asked for "journal of file, network and database actions" and level 2 for undo and the broker; in practice undo and the broker were needed to test the journal at all, so both landed with level 1. "Time and memory per fork" is measured as time and disk; memory per fork is the snapshot memory file, which is shared.
