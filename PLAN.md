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

Level 1 reached on 2026-12-26. Level 2 in progress.

- Backends: `firecracker` (microVM, primary) and `docker`. The Firecracker backend is written against the Firecracker API (boot, pause, full snapshot, snapshot load for forks, vsock guest agent) and its contract test is marked `kvm`; the development machine is Windows 11 without KVM, so that test has not run yet. The docker backend passes the same contract test on Docker Desktop (WSL2).
- Journal, undo, secret broker, agent loop and CLI are backend-independent and tested with a local subprocess double under `tests/support/`.
- Undo property tests: random sequences of up to 12 file and database actions, undone whole or step by step in reverse; workspace and database equal the starting state in every example (65 examples per run).
- The leak test runs code inside a sandbox that calls the broker and prints its whole environment; the token appears in no stdout, environment, file, journal row or content blob.
- `saferun demo --backend docker --image python:3.12-alpine` runs end to end here: 5 actions, 5 reverted, 0 exceptions.
- Review web app and level 3 items are not started.

## Decisions

- **Backends are pluggable; Firecracker is primary, Docker second.** A subprocess-based sandbox was first written as a product backend for fast tests; it isolates nothing, so it was moved to `tests/support/` as a test double.
- **Each Firecracker VM lives in its own directory and uses relative paths** for the rootfs and the vsock socket. A snapshot's state file keeps those relative paths, so a fork loads the snapshot in a new directory with its own disk copy. Needs confirmation on a KVM host; the alternative is the Firecracker jailer, which gives each VM a chroot with identical absolute paths.
- **The guest agent is init.** No service manager in the guest; the kernel panics and reboots if the agent dies, which is the behaviour a sandbox should have.
- **Files are journaled by diffing the workspace, not by intercepting syscalls.** Same code for every backend; catches writes made by commands as well as by tools. The cost is a full hash of the workspace after each step.
- **Database compensation by table diff, not SQL parsing.** Right for any statement shape, including those with subqueries; limited to rowid tables and to the target table.
- **Secrets go through a broker with named services**, not into the sandbox environment. Code inside the sandbox reaches the broker over HTTP (`SAFERUN_BROKER_URL`) and gets responses with the token removed.
- **Staged runs operate on a copy** of the directory and the database; `apply` replays the recorded statements on the real database. Undo after apply uses compensations recorded on the copy, which is only exact if nothing else wrote to the real database in between. That is the hard problem showing through and is left visible rather than hidden.
- **Undoing one step refuses conflicts** rather than merging: if a later step touched the same path, the report says which step to undo first.
- **What PLAN.md got wrong:** level 1 asked for "journal of file, network and database actions" and level 2 for undo and the broker; in practice undo and the broker were needed to test the journal at all, so both landed with level 1. "Time and memory per fork" is measured as time and disk; memory per fork is the snapshot memory file, which is shared.
