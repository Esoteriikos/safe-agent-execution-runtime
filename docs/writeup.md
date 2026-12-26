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
- **Review in the browser.** `saferun review` lists runs, replays one step by step with the files, statements and requests up to that step, shows the preview and the warnings, and can undo or apply from the page.

## What was rejected

- A subprocess-based sandbox as a product backend: it isolates nothing. It survives as a test double under `tests/support/`.
- Intercepting system calls for the file journal: ties the journal to one backend and catches nothing the diff misses.
- Parsing SQL WHERE clauses to compute compensation: the table diff is correct for any statement shape, including subqueries, at the cost of one table scan per write.
- Secrets in the sandbox environment: anything in the guest can be printed by the agent. The broker keeps tokens on the host.
- The Firecracker jailer for per-VM paths: each VM lives in its own directory with relative paths instead, which keeps a snapshot loadable from any directory.
- Letting the guest notice the fork itself: Firecracker 1.10 with the 6.1 guest kernel already reseeds the kernel CRNG on restore through vmgenid, and the runner test confirmed that kernel random bytes differed between forks. User space did not follow: the agent process kept its random state, and hostname, machine id and clock were copies. The host drives the refresh.
- Running race candidates live and undoing the losers: a loser's undo can hit an irreversible action. Staged candidates never touch the real directory or database, so losing is free.
- Dropping refused actions silently: the review would not show what the agent tried. Denials are steps in the journal.

## Results so far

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

The 6 failing runs that are not fully reverted each contain one action the journal marks irreversible: a POST, PUT or DELETE to the remote service (4 runs), `ALTER TABLE` (1), or an insert into a `WITHOUT ROWID` table (1). Local files and database rows are restored in all of those but the last.

On Firecracker without a refresh, kernel random bytes and kernel-generated uuids already differed between forks: the guest kernel reseeds on restore. Docker forks are new containers, so hostname and kernel state are fresh anyway; `docker commit` carries `/etc/machine-id` into every fork, and the refresh rewrites it.

The same scripts on a Windows 11 laptop with Docker Desktop 28.1.1 (WSL2), commits 986fc34 and 422235b: fresh container + copy 416.74 s, snapshot 25.13 s, fork 32.98 s, 4 parallel forks 19.95 s against 1310.10 s for 3 sequential attempts. `docker exec` there costs 2 s and more per call with stalls of minutes; the failing-run suite did not complete on it. Those numbers are in `results/docker-windows/`.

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

## Where it loses

- A Firecracker snapshot copies the whole memory file and root disk: about 1 GB and 3 s per snapshot, against Docker's 8 MB layer in 60 ms. A read-only root with a separate workspace drive and diff snapshots of memory are the known fix and are not built.
- Network side effects are recorded, not undone. A POST that created a remote resource stays created; the undo report names it, and the policy can refuse it up front.
- Database compensation covers SQLite tables with a rowid. `WITHOUT ROWID` tables and `ALTER TABLE` are recorded as irreversible, and the effects of triggers on other tables are not recorded.
- The workspace diff hashes every file after every step, which grows with the tree: on a 500-file workspace the journal turns a 2.6 ms step into a 77 ms step on Firecracker (30 times) and a 64 ms step into 221 ms on Docker. A write by a background process that finishes after the step is attributed to the next step.
- Applying a staged run replays statements against a database that may have moved on since the copy was taken; the compensations recorded for undo refer to the rowids of the copy.
- The guest has no network device of its own; the broker is reached from tools that run on the host.
- Command rules are regular expressions over the command text. A command that reaches the same effect through a script file or an interpreter one-liner is not caught by them; the sandbox boundary and the journal are what hold then.
- The fresh identity covers what the runtime controls: hostname, machine id, kernel entropy, clock and the agent's own process. A long-running process the agent started before the snapshot keeps its random state in every fork.
