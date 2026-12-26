# safe-agent-execution-runtime: write-up

## The question

Can an AI agent try something, fail, and leave no damage behind? Agents edit files, run commands, change databases and call services. Those systems share no transaction, so when a run goes wrong there is no single rollback. The baseline most people use is a fresh container per attempt: it discards file changes and nothing else.

## The design

- **One Firecracker microVM per run**, with a Docker backend behind the same interface. The VM boots a guest agent as init that serves exec and file operations over vsock. Snapshot is a Firecracker full snapshot plus a copy of the root disk; a fork loads the snapshot in a new directory and maps the memory file privately.
- **A journal of every action**: SQLite rows plus a content-addressed store. Each row carries the run, the step, a sequence number and whether it can be undone, with a reason when it cannot.
- **Files by diff**: the workspace is hashed before and after each tool call and each command. Writes from tools and from programs the agent runs are recorded the same way.
- **Database by table diff**: a sqlite3 wrapper diffs the affected table by rowid around each write and stores compensating statements.
- **Network through a broker**: the agent names a service, the broker on the host attaches the credential, performs the request and removes the token from the response, logs and journal. A recording proxy covers plain HTTP from inside the sandbox.
- **Undo walks the journal backwards.** Undoing one step is refused when a later step touched the same file.
- **Staged runs** operate on a copy of the directory and the database; `diff` previews every change and `apply` lands them.
- **Every fork is a new machine.** A restored snapshot is a byte-for-byte copy of the original. After each restore the host sends the guest an `identity` op: new hostname, new `/etc/machine-id`, 64 bytes credited to the kernel entropy pool with a forced CRNG reseed, the clock set to the host's time, the agent's own random state reseeded, and the sandbox id exported to every command. A `probe` op reports those fields so tests and `scripts/fork_identity.py` can show what forks share.
- **Several forks, keep the best.** `saferun race` starts every candidate from the same snapshot or source directory as its own staged run, scores them (check command, the agent's verdict, irreversible actions, number of actions, time), keeps the best run for `diff` and `apply`, and discards the rest with their snapshots and staged copies.
- **Rules.** A policy file says which commands may run, which services and hosts may be called, and whether an action that cannot be undone is allowed, allowed with a warning, or refused. Refusals are journaled as `denied:<tool>` steps.
- **Review in the browser.** `saferun review` serves one screen per run from the journal alone: every step with its file, database and network actions, how long it took and whether it can be undone; the before and after of the selected action; the actions the policy refused and why; what has been undone; and the forks of the run side by side with the one that was kept. Undo and apply call the same functions as the CLI, and apply asks for confirmation with the list of files and statements it will write. Plain HTML, CSS and JavaScript from the standard-library server, light and dark, keyboard-driven, no outside requests. A Chromium test in CI selects an action, applies with confirmation, undoes, and checks for console errors.

## What was rejected

- A subprocess-based sandbox as a product backend: it isolates nothing. It survives as a test double under `tests/support/`.
- Intercepting system calls for the file journal: ties the journal to one backend and catches nothing the diff misses.
- Parsing SQL WHERE clauses to compute compensation: the table diff is correct for any statement shape, including subqueries, at the cost of one table scan per write.
- Secrets in the sandbox environment: anything in the guest can be printed by the agent. The broker keeps tokens on the host.
- The Firecracker jailer for per-VM paths: each VM lives in its own directory with relative paths instead, which keeps a snapshot loadable from any directory.
- Letting the guest notice the fork itself: Firecracker 1.10 with the 6.1 guest kernel already reseeds the kernel CRNG on restore through vmgenid, and the runner test confirmed that kernel random bytes differed between forks. User space did not follow: the agent process kept its random state, and hostname, machine id and clock were copies. The host drives the refresh.
- Running race candidates live and undoing the losers: a loser's undo can hit an irreversible action. Staged candidates never touch the real directory or database, so losing is free.
- Dropping refused actions silently: the review would not show what the agent tried. Denials are steps in the journal.

## Results

All measurements come from the `measure` workflow on GitHub-hosted `ubuntu-24.04` runners (4 vCPU, x86_64, Firecracker v1.10.1, Docker 28, `/dev/kvm` through nested virtualization), commit d84d8d8 unless noted, medians of 5. Raw JSON with hardware and software versions is in `results/<backend>/`.

| measurement | baseline | Firecracker | Docker |
|---|---|---|---|
| failing runs fully reverted (of 20) | fresh sandbox per attempt: 7/20 | 14/20 fully reverted, 19/20 local state restored | 14/20, 19/20 |
| fresh sandbox + copy an 8 MiB, 82-file workspace in | | 0.77 s | 2.74 s |
| snapshot of a running sandbox | | 2.98 s, 1074 MB (memory file + disk copy) | 0.06 s, 8.4 MB (image layer) |
| fork from snapshot | | 0.07 s | 0.10 s |
| 4 forks in parallel, keep the passing one | sequential fresh attempts until one passes (3): 2.02 s / 20.01 s | 0.16 s wall | 0.28 s wall |
| fields shared by 4 forks of one snapshot, no refresh (commit 2904a3a, `scripts/fork_identity.py`) | | hostname, machine id, agent process random state, clock | machine id, boot id, clock |
| fields shared by 4 forks after the identity refresh | | clock only, and it is the host's time (drift under 5 s) | boot id and clock |

The 6 runs that are not fully reverted each contain one action the journal records as irreversible: a POST, PUT or DELETE to the remote service (4 runs), `ALTER TABLE` (1), or an insert into a `WITHOUT ROWID` table (1). In 5 of the 6, every local file and database row is restored and the undo report names the one remote action.

On Firecracker without a refresh, kernel random bytes and kernel-generated uuids already differed between forks: the guest kernel reseeds on restore. Docker forks are new containers, so hostname and kernel state are fresh anyway; `docker commit` carries `/etc/machine-id` into every fork, and the refresh rewrites it.

The same scripts on a Windows 11 laptop with Docker Desktop 28.1.1 (WSL2), commits 986fc34 and 422235b: fresh container + copy 416.74 s, snapshot 25.13 s, fork 32.98 s, 4 parallel forks 19.95 s against 1310.10 s for 3 sequential attempts. A `docker exec` round trip on that setup takes about 2 s. Those numbers are in `results/docker-windows/`.

Load test (`scripts/load_journal.py`, commit f83b328, same runners): 200 steps, each a journaled 4 KiB file write, a row insert and a command, on a 500-file workspace, against the same file write and command on a bare sandbox with nothing recorded.

| | Firecracker | Docker |
|---|---|---|
| bare step (write + command), median | 2.6 ms | 64 ms |
| journaled step (write + insert + command), median / p95 | 77 ms / 218 ms | 221 ms / 232 ms |
| whole run of 200 steps | 19.7 s | 44.4 s |
| actions journaled | 400 | 400 |
| content store / journal size after the run | 10 KB / 201 KB | 10 KB / 201 KB |
| close (snapshot and apply) | 3.28 s | 0.15 s |
| undo of all 400 actions | 0.06 s | 0.02 s |
| files and rows restored | all | all |

The journal's cost per step is the workspace hash after each tool call and command, three hashes per step here: about 75 ms on Firecracker for 500 files over vsock, and about 160 ms on Docker, where each `docker exec` is already 60 ms. The store stays small because unchanged content is shared and the before-images of 4 KiB files are deduplicated. Undo is a walk over the journal with one write per action, so it is two to three orders of magnitude faster than the run it reverses.

The failure tests in `tests/test_failures.py` show undo restoring files and database after the host process died mid-run, after the sandbox vanished between two tool calls, and when run a second time. The second of those found a bug while being written: a sandbox that was gone returned an empty file listing, which the watcher journaled as every file deleted. Every workspace operation now checks that the sandbox is alive before it answers.

## Usage notes

- Network requests are recorded with their method, host, path and body. A request that changed remote state is listed in the undo report and in the review as an action that cannot be undone, and a policy with `irreversible = "block"` refuses it before it is sent.
- Database compensation covers SQLite tables with a rowid. `ALTER TABLE` and writes to `WITHOUT ROWID` tables are recorded as actions that cannot be undone, and the undo report names them. Rows that a trigger changes in another table are not part of the compensation.
- `apply` replays a staged run's statements on the real database as it is at that moment. Undo after `apply` uses the compensations recorded on the copy.
- Command rules match regular expressions against the command text the agent sends. The sandbox boundary and the journal cover every command whatever its text.
- The identity refresh covers the hostname, the machine id, the kernel's entropy pool, the clock and the agent process. Processes the agent started before the snapshot keep their own state in every fork.
