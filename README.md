# safe-agent-execution-runtime

A runtime where an AI agent can try something, fail, and leave no damage: every file, database and network action the agent takes is journaled inside a Firecracker microVM and can be undone, step by step or as a whole. The question it answers: can an agent try something, fail, and leave no damage behind?

## Quickstart

Needs a Linux host with `/dev/kvm`, the `firecracker` binary on `PATH`, Python 3.12+ and `uv`. Docker is used once to build the guest filesystem.

```sh
git clone https://github.com/Esoteriikos/safe-agent-execution-runtime
cd safe-agent-execution-runtime
uv sync

scripts/fetch_kernel.sh vmlinux            # guest kernel from the Firecracker project
sudo scripts/build_rootfs.sh rootfs.ext4   # Alpine + python3 + the guest agent as init
export SAFERUN_FC_KERNEL=$PWD/vmlinux SAFERUN_FC_ROOTFS=$PWD/rootfs.ext4

uv run saferun demo
```

The demo makes a throwaway project and SQLite database, runs a scripted agent that edits a file, inserts and updates rows, runs a command, deletes the README and then reports failure, prints the journal, undoes the run, and checks that the workspace and database match the starting state:

```
run run-5e4000d5f3 failed: tests fail on the new version
step   1  write_file    src/app.py
          file    modify src/app.py  [ok]
step   2  db_execute    INSERT INTO releases (version) VALUES ('2.0.0')
          db      app.sqlite: INSERT INTO releases (version) VALUES ('2.0.0')  [ok]
step   3  db_execute    UPDATE users SET plan = 'pro'
          db      app.sqlite: UPDATE users SET plan = 'pro'  [ok]
step   4  run_command   echo built > build.log
          file    create build.log  [ok]
step   5  delete_file   README.md
          file    delete README.md  [ok]
5 actions, 0 irreversible

undo run-5e4000d5f3
reverted 5, exceptions 0
...
workspace and database match the starting state
```

`saferun demo --backend docker --image python:3.12-alpine` runs the same thing in a container.

### Running an agent on your own project

```sh
cp .env.example .env            # model endpoint and SAFERUN_SECRET_<SERVICE> tokens
uv run saferun run "add a /health endpoint and a test for it" \
    --workdir ./myproject --db ./myproject/app.sqlite --staged
uv run saferun diff run-…       # every file, database and network change, before anything is applied
uv run saferun apply run-…      # or: uv run saferun undo run-…   /   undo run-… --step 3
uv run saferun fork run-… --task "same, but keep the old route too"
uv run saferun journal run-…
```

The model is any server that speaks the OpenAI chat API (`SAFERUN_API_BASE`, `SAFERUN_MODEL`, `SAFERUN_API_KEY`). `--provider scripted --script examples/bad_release.json` replays a fixed list of tool calls instead.

Secrets never enter the sandbox. The agent calls `send_request("github", "POST", "/repos/…")`; the broker on the host attaches the token, performs the request and removes the token from the response, the logs and the journal.

## Results

| measurement | baseline | this project | hardware | commit | command |
|---|---|---|---|---|---|
| failing runs fully reverted (of 20) | fresh container per attempt | | | | `uv run python scripts/failing_runs.py` |
| snapshot: wall time, disk | start a fresh container | | | | `uv run python scripts/bench_snapshot.py` |
| fork: wall time, disk | start a fresh container | | | | `uv run python scripts/bench_snapshot.py` |
| 4 forks in parallel, keep the one that passes | 4 sequential attempts | | | | `uv run python scripts/parallel_forks.py` |

Each command writes its raw numbers to `results/` with the hardware, software versions and commit it ran on.

## Design

The hard problem is undoing changes across systems that share no transaction: a file edit, a SQL update and an HTTP call cannot be rolled back together, so the runtime records enough at the time of each action to reverse it later, and says plainly when it cannot.

- **Sandbox**: one Firecracker microVM per run. Each VM runs in its own directory with a private copy of the rootfs referenced by a relative path, so a full snapshot (memory file plus VM state plus disk copy) loads in a fresh directory for a fork. Forks map the memory file privately and share it. The guest agent is one standard-library Python file that runs as init and serves exec and file operations over vsock. A Docker backend (container per sandbox, `docker commit` for snapshots) implements the same interface.
- **Journal**: SQLite plus a content-addressed store keyed by SHA-256. Every action has a run, a step, a sequence number and a reversibility flag with a reason.
- **Files**: the workspace is diffed before and after every tool call and every command, so writes by the agent's tools and writes by programs it runs are recorded the same way, with the previous content in the store. The alternative, intercepting system calls, was rejected: it ties the journal to one backend and misses nothing the diff does not also catch.
- **Database**: a sqlite3 wrapper records every statement. For writes it diffs the affected table by rowid before and after and stores compensating statements (delete for an insert, restore for an update, re-insert for a delete, recreate for a drop). Parsing WHERE clauses was rejected: the diff is right for any statement, and the cost is one table scan per write.
- **Network**: a recording proxy for plain HTTP from inside the sandbox, and direct recording for broker calls. Unsafe methods are marked irreversible with the reason; undo lists them instead of pretending.
- **Undo**: walks the journal backwards. Undoing one step refuses a file that a later step changed and says which step to undo first.
- **Staged runs**: the run happens on a copy; `diff` shows every change and `apply` writes them to the real directory and replays the recorded statements on the real database.

## Limits

- Network side effects are recorded, not undone. A POST that created a remote resource stays created; the undo report names it.
- Database compensation covers SQLite tables with a rowid. Tables declared WITHOUT ROWID and ALTER TABLE are recorded as irreversible. Effects of triggers on other tables are not recorded.
- The workspace diff hashes every file after every step, which is slow for large trees and misses changes that happen while a command is still running in the background.
- Applying a staged run replays statements against a database that may have moved on since the copy was taken; the compensations recorded for undo refer to the rowids of the copy.
- A fork restores the parent's memory, so two forks share the same random state, hostname and clock until the guest is given a fresh identity; that is the next piece of work.
- The guest agent has no network of its own; the broker is reached from tools that run on the host.

## Resume names

safe-agent-execution-runtime; agent sandbox with journaled undo; Firecracker microVM runtime for AI agents.
