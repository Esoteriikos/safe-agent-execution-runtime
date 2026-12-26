# safe-agent-execution-runtime

A runtime where an AI agent can try something, fail, and leave no damage: every file, database and network action the agent takes is journaled inside a Firecracker microVM and can be undone, step by step or as a whole. The question it answers: can an agent try something, fail, and leave no damage behind?

## Review in the browser

![The review screen for one failed run on Firecracker: eight steps with their file and database actions, the time each took and whether it can be undone; a check command whose byte-code write the journal caught; one refused command in red with the policy reason; the diff of the selected file edit; and three forks side by side, the kept one marked, with the check passed in one and failed in two](docs/review.png)

```sh
uv run saferun review          # http://127.0.0.1:8765, one screen per run
```

Look at the steps table: every file and database action in order, how long each step took, whether it can be undone, the check command whose stray `__pycache__` write the journal recorded like any other change, and the `curl ... | sh` command the default policy refused with the pattern that matched. The right side holds the before and after of the selected action and the three forks of this run side by side: each changed the file, the check passed in the kept one and failed in the two discarded ones. The snapshot taken at close is timed apart from the steps. Apply opens a confirmation that lists the files and statements it will write; undo and apply call the same code as the CLI. Taken by `scripts/review_screenshot.py` from run `run-577861996f` on the Firecracker backend in the `measure` workflow (GitHub `ubuntu-24.04` runner, commit 069c42b, run 52021665390): a scripted agent on a throwaway project and SQLite database, then a race of three scripted candidates from the run's snapshot judged by `python3 tests/check_price.py`.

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
uv run saferun race "make the tests pass" --n 3 --check "pytest -q" --workdir ./myproject
uv run saferun review                # web app: replay any run step by step, undo or apply it
uv run saferun journal run-…
```

`race` starts several candidates from the same snapshot, each as its own staged run with a fresh machine identity, scores them by the check command, the agent's own verdict and the number of actions that cannot be undone, keeps the best and discards the rest. `--policy rules.json` (or `SAFERUN_POLICY`) names the commands, services and hosts a run may use and whether an action that cannot be undone is allowed, warned about or refused; refusals show up as steps in the journal and in the review.

The model is any server that speaks the OpenAI chat API (`SAFERUN_API_BASE`, `SAFERUN_MODEL`, `SAFERUN_API_KEY`). `--provider scripted --script examples/bad_release.json` replays a fixed list of tool calls instead.

Secrets never enter the sandbox. The agent calls `send_request("github", "POST", "/repos/…")`; the broker on the host attaches the token, performs the request and removes the token from the response, the logs and the journal.

## Results

Both backends are measured by the `measure` workflow on GitHub-hosted `ubuntu-24.04` runners (4 vCPU, x86_64, Firecracker v1.10.1, Docker 28), which expose `/dev/kvm`. The same scripts run on any Linux host with KVM; `docs/gpu-runbook.md` lists them in order. Times are medians of 5. Full numbers for every run are in `results/<backend>/` and in [docs/writeup.md](docs/writeup.md).

| measurement | baseline | this project | hardware | commit | command |
|---|---|---|---|---|---|
| failing runs fully reverted (of 20), Firecracker | fresh microVM per attempt: 7/20 | 14/20 fully reverted, 19/20 with every local file and database row restored | GitHub ubuntu-24.04 runner, KVM | d84d8d8 | `uv run python scripts/failing_runs.py --backend firecracker` |
| failing runs fully reverted (of 20), Docker | fresh container per attempt: 7/20 | 14/20 fully reverted, 19/20 with every local file and database row restored | GitHub ubuntu-24.04 runner | d84d8d8 | `uv run python scripts/failing_runs.py --backend docker` |
| fork from snapshot (8 MiB workspace, 82 files), Firecracker | fresh microVM + copy the workspace in: 0.77 s | 0.07 s | GitHub ubuntu-24.04 runner, KVM | d84d8d8 | `uv run python scripts/bench_snapshot.py --backend firecracker` |
| fork from snapshot (8 MiB workspace, 82 files), Docker | fresh container + copy the workspace in: 2.74 s | 0.10 s | GitHub ubuntu-24.04 runner | d84d8d8 | `uv run python scripts/bench_snapshot.py --backend docker` |
| snapshot of a running sandbox (8 MiB workspace), Docker | fresh container + copy the workspace in: 2.74 s | 0.06 s, 8.4 MB on disk | GitHub ubuntu-24.04 runner | d84d8d8 | `uv run python scripts/bench_snapshot.py --backend docker` |
| 4 forks in parallel, keep the one that passes, Firecracker | sequential fresh attempts until one passes (3 needed): 2.02 s | 0.16 s wall | GitHub ubuntu-24.04 runner, KVM | d84d8d8 | `uv run python scripts/parallel_forks.py --backend firecracker` |
| 4 forks in parallel, keep the one that passes, Docker | sequential fresh attempts until one passes (3 needed): 20.01 s | 0.28 s wall | GitHub ubuntu-24.04 runner | d84d8d8 | `uv run python scripts/parallel_forks.py --backend docker` |
| machine identity shared by 4 forks of one snapshot, Firecracker | plain snapshot restore: hostname, machine id and the agent's random state are the same in every fork | every fork has its own hostname, machine id, entropy and random state; only the clock agrees, set to the host's time | GitHub ubuntu-24.04 runner, KVM | 78481f6 | `uv run python scripts/fork_identity.py --backend firecracker` |
| undo a 200-step run (200 file writes and 200 row inserts on a 500-file workspace), Firecracker | redo the run from a fresh sandbox: 19.7 s of agent steps | 0.06 s, every file and row back to its starting content | GitHub ubuntu-24.04 runner, KVM | f83b328 | `uv run python scripts/load_journal.py --backend firecracker` |
| undo a 200-step run (200 file writes and 200 row inserts on a 500-file workspace), Docker | redo the run from a fresh sandbox: 44.4 s of agent steps | 0.02 s, every file and row back to its starting content | GitHub ubuntu-24.04 runner | f83b328 | `uv run python scripts/load_journal.py --backend docker` |
| machine identity shared by 4 forks of one snapshot, Docker | `docker commit` restore: the same machine id in every fork | every fork has its own hostname and machine id | GitHub ubuntu-24.04 runner | 78481f6 | `uv run python scripts/fork_identity.py --backend docker` |

The failing-run suite (`scripts/failing_runs.py`) is 20 scripted runs that edit files, change a SQLite database and call an HTTP service standing in for GitHub, then fail. A fresh container per attempt discards file changes only; the journal also reverses the database changes, and every remote request it cannot reverse is named in the undo report with its method, host and path.

## Design

The hard problem is undoing changes across systems that share no transaction: a file edit, a SQL update and an HTTP call cannot be rolled back together, so the runtime records enough at the time of each action to reverse it later, and names every action it cannot reverse in the undo report, with the reason.

- **Sandbox**: one Firecracker microVM per run. Each VM runs in its own directory with a private copy of the rootfs referenced by a relative path, so a full snapshot (memory file plus VM state plus disk copy) loads in a fresh directory for a fork. Forks map the memory file privately and share it. The guest agent is one standard-library Python file that runs as init and serves exec and file operations over vsock. A Docker backend (container per sandbox, `docker commit` for snapshots) implements the same interface.
- **Journal**: SQLite plus a content-addressed store keyed by SHA-256. Every action has a run, a step, a sequence number and a reversibility flag with a reason.
- **Files**: the workspace is diffed before and after every tool call and every command, so writes by the agent's tools and writes by programs it runs are recorded the same way, with the previous content in the store. The alternative, intercepting system calls, was rejected: it ties the journal to one backend and misses nothing the diff does not also catch.
- **Database**: a sqlite3 wrapper records every statement. For writes it diffs the affected table by rowid before and after and stores compensating statements (delete for an insert, restore for an update, re-insert for a delete, recreate for a drop). Parsing WHERE clauses was rejected: the diff is right for any statement, and the cost is one table scan per write.
- **Network**: a recording proxy for plain HTTP from inside the sandbox, and direct recording for broker calls. Requests that change remote state are recorded with their method, host, path and request body, and the undo report lists each one.
- **Undo**: walks the journal backwards. Undoing one step checks that no later step touched the same file and otherwise names the step to undo first, so a partial undo never produces a state no run ever had.
- **Staged runs**: the run happens on a copy; `diff` shows every change and `apply` writes them to the real directory and replays the recorded statements on the real database.
- **Forks are new machines**: after every snapshot restore the host sends the guest a new hostname, a new machine id, 64 bytes of entropy with a forced reseed of the kernel's random generator, the host's time and a reseed of the agent's own random state, so two forks of one snapshot never agree on anything a program could use to tell them apart as the same machine.
- **Races**: candidates run as staged forks of one snapshot, so a loser costs nothing to discard: nothing it did reaches the real directory or database, and only the winner's journal is kept for `diff` and `apply`.
- **Rules**: a policy file is checked before each command, statement and request. A refusal is a journal step the agent sees and the review shows, so what the agent tried is on record.
- **Review**: `saferun review` serves a web app from the journal alone: runs, the journal with warnings, the state of the files after any step, the preview, and undo or apply from the page.

## Resume names

safe-agent-execution-runtime; agent sandbox with journaled undo; Firecracker microVM runtime for AI agents.
