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

## What was rejected

- A subprocess-based sandbox as a product backend: it isolates nothing. It survives as a test double under `tests/support/`.
- Intercepting system calls for the file journal: ties the journal to one backend and catches nothing the diff misses.
- Parsing SQL WHERE clauses to compute compensation: the table diff is correct for any statement shape, including subqueries, at the cost of one table scan per write.
- Secrets in the sandbox environment: anything in the guest can be printed by the agent. The broker keeps tokens on the host.
- The Firecracker jailer for per-VM paths: each VM lives in its own directory with relative paths instead, which keeps a snapshot loadable from any directory.

## Results so far

All measurements come from the `measure` workflow on GitHub-hosted `ubuntu-24.04` runners (4 vCPU, x86_64, Firecracker v1.10.1, Docker 28, `/dev/kvm` through nested virtualization), commit d84d8d8, medians of 5. Raw JSON with hardware and software versions is in `results/<backend>/`.

| measurement | baseline | Firecracker | Docker |
|---|---|---|---|
| failing runs fully reverted (of 20) | fresh sandbox per attempt: 7/20 | 14/20 fully reverted, 19/20 local state restored | 14/20, 19/20 |
| fresh sandbox + copy an 8 MiB, 82-file workspace in | | 0.77 s | 2.74 s |
| snapshot of a running sandbox | | 2.98 s, 1074 MB (memory file + disk copy) | 0.06 s, 8.4 MB (image layer) |
| fork from snapshot | | 0.07 s | 0.10 s |
| 4 forks in parallel, keep the passing one | sequential fresh attempts until one passes (3): 2.02 s / 20.01 s | 0.16 s wall | 0.28 s wall |

The 6 failing runs that are not fully reverted each contain one action the journal marks irreversible: a POST, PUT or DELETE to the remote service (4 runs), `ALTER TABLE` (1), or an insert into a `WITHOUT ROWID` table (1). Local files and database rows are restored in all of those but the last.

The same scripts on a Windows 11 laptop with Docker Desktop 28.1.1 (WSL2), commits 986fc34 and 422235b: fresh container + copy 416.74 s, snapshot 25.13 s, fork 32.98 s, 4 parallel forks 19.95 s against 1310.10 s for 3 sequential attempts. `docker exec` there costs 2 s and more per call with stalls of minutes; the failing-run suite did not complete on it. Those numbers are in `results/docker-windows/`.

## Where it loses

- A Firecracker snapshot copies the whole memory file and root disk: about 1 GB and 3 s per snapshot, against Docker's 8 MB layer in 60 ms. A read-only root with a separate workspace drive and diff snapshots of memory are the known fix and are not built.
- Network side effects are recorded, not undone. A POST that created a remote resource stays created; the undo report names it.
- Database compensation covers SQLite tables with a rowid. `WITHOUT ROWID` tables and `ALTER TABLE` are recorded as irreversible, and the effects of triggers on other tables are not recorded.
- The workspace diff hashes every file after every step, which grows with the tree, and a write by a background process that finishes after the step is attributed to the next step.
- Applying a staged run replays statements against a database that may have moved on since the copy was taken; the compensations recorded for undo refer to the rowids of the copy.
- The guest has no network device of its own; the broker is reached from tools that run on the host.
