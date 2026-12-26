"""RunContext: one agent run, with every action journaled.

It starts a sandbox (optionally seeded from a host directory or a snapshot),
keeps the workspace watcher in sync, opens the journaled database, binds the
secret broker to the run, and at the end snapshots the sandbox and applies
the changes to the host directory unless the run is staged.
"""

from __future__ import annotations

import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from saferun.intercept import FileTools, JournaledConnection, WorkspaceWatcher
from saferun.journal import FileAction, Journal
from saferun.policy import Policy
from saferun.sandbox import (
    Sandbox,
    SandboxConfig,
    SnapshotRef,
    create_sandbox,
    sandbox_from_snapshot,
)
from saferun.secrets import SecretBroker
from saferun.undo import UndoEngine, UndoReport
from saferun.workspace import HostDir, copy_tree

DEFAULT_HOME = ".saferun"


def resolve_home(home: str | Path | None) -> Path:
    import os

    if home is not None:
        return Path(home)
    return Path(os.environ.get("SAFERUN_HOME", DEFAULT_HOME))


@dataclass
class RunOptions:
    task: str = ""
    source_dir: Path | None = None
    db_path: Path | None = None
    staged: bool = False
    parent_run: str | None = None
    snapshot: SnapshotRef | None = None
    meta: dict[str, object] = field(default_factory=dict)
    policy: Policy = field(default_factory=Policy)


class RunContext:
    def __init__(
        self,
        home: Path,
        config: SandboxConfig,
        options: RunOptions | None = None,
        broker: SecretBroker | None = None,
    ) -> None:
        self.home = Path(home)
        self.config = config
        self.options = options or RunOptions()
        self.policy = self.options.policy
        self.journal = Journal(self.home)
        self.broker = broker
        self.sandbox: Sandbox | None = None
        self.watcher: WorkspaceWatcher | None = None
        self.files: FileTools | None = None
        self.db: JournaledConnection | None = None
        self.run_id: str = ""
        self._live_db_path: Path | None = None

    # ----- lifecycle ---------------------------------------------------
    def open(self) -> RunContext:
        opts = self.options
        if opts.snapshot is not None:
            self.sandbox = sandbox_from_snapshot(opts.snapshot, config=self.config)
        else:
            self.sandbox = create_sandbox(self.config)
            self.sandbox.start()
        self.run_id = self.journal.create_run(
            backend=self.sandbox.name,
            task=opts.task,
            staged=opts.staged,
            source_dir=str(opts.source_dir) if opts.source_dir else None,
            sandbox_id=self.sandbox.id,
            parent_run=opts.parent_run,
            meta={
                **opts.meta,
                "db_path": str(opts.db_path) if opts.db_path else None,
                "identity": (
                    {
                        "hostname": self.sandbox.identity.hostname,
                        "machine_id": self.sandbox.identity.machine_id,
                    }
                    if self.sandbox.identity
                    else None
                ),
            },
        )
        if opts.source_dir is not None and opts.snapshot is None:
            copy_tree(HostDir(opts.source_dir), self.sandbox)
        self.watcher = WorkspaceWatcher(self.sandbox, self.journal, self.run_id)
        self.watcher.sync()
        self.files = FileTools(self.watcher, self.step)
        if opts.db_path is not None:
            self._open_db(opts.db_path)
        if self.broker is not None:
            self.broker.journal = self.journal
            self.broker.run_id = self.run_id
            self.broker._step = self.step
            self.broker.staged = opts.staged
        return self

    def _open_db(self, db_path: Path) -> None:
        live = Path(db_path)
        if self.options.staged:
            stage = self.home / "stage" / self.run_id
            stage.mkdir(parents=True, exist_ok=True)
            staged_copy = stage / live.name
            if live.exists():
                shutil.copyfile(live, staged_copy)
            live = staged_copy
        live.parent.mkdir(parents=True, exist_ok=True)
        self._live_db_path = live
        self.db = JournaledConnection(
            sqlite3.connect(live), self.journal, self.run_id, self.step, database=db_path.name
        )

    def step(self, tool: str, summary: str = "") -> int:
        return self.journal.begin_step(self.run_id, tool, summary)

    def deny(self, tool: str, what: str, reason: str) -> str:
        """Record a refused action as a step of its own and tell the agent why."""
        self.step(f"denied:{tool}", f"{what[:80]} -- {reason}"[:200])
        return f"denied: {reason}"

    def run_command(self, cmd: str | list[str], timeout_s: float | None = None) -> str:
        assert self.sandbox is not None and self.watcher is not None
        shown = cmd if isinstance(cmd, str) else " ".join(cmd)
        decision = self.policy.check_command(cmd)
        if not decision.allowed:
            return self.deny("run_command", shown, decision.reason)
        step = self.step("run_command", shown[:120])
        res = self.sandbox.exec(cmd, timeout_s=timeout_s)
        changed = self.watcher.record_changes(step)
        text = f"exit code {res.exit_code}\n"
        if res.stdout:
            text += f"stdout:\n{res.stdout}"
        if res.stderr:
            text += f"stderr:\n{res.stderr}"
        if changed:
            text += "\nfiles changed: " + ", ".join(a.summary() for a in changed)
        return self.redact(text)

    def redact(self, text: str) -> str:
        return self.broker.redact(text) if self.broker else text

    def close(self, status: str) -> None:
        if self.sandbox is None:
            return
        if self.db is not None:
            self.db.commit()
            self.db.close()
            self.db = None
        # The agent's last step ends here; the snapshot that follows is timed on its own.
        self.journal.finish_steps(self.run_id)
        try:
            if self.sandbox.started:
                t0 = time.perf_counter()
                snap = self.sandbox.snapshot()
                self.journal.set_snapshot(self.run_id, snap)
                self.journal.update_meta(self.run_id, snapshot_s=time.perf_counter() - t0)
            if self.options.source_dir is not None and not self.options.staged:
                self.apply_to_host()
        finally:
            self.sandbox.destroy()
            self.journal.set_status(self.run_id, status)

    # ----- applying and undoing -------------------------------------
    def apply_to_host(self) -> int:
        """Write the run's final file state into the source directory."""
        assert self.options.source_dir is not None
        return apply_files(self.journal, self.run_id, HostDir(self.options.source_dir))

    def undo(self, step: int | None = None) -> UndoReport:
        return undo_run(self.journal, self.run_id, step)


def final_file_state(journal: Journal, run_id: str) -> dict[str, str | None]:
    """path -> final hash (None means deleted), plus directories as 'dir' entries."""
    state: dict[str, str | None] = {}
    for e in journal.entries(run_id):
        a = e.action
        if not isinstance(a, FileAction):
            continue
        if a.op in ("create", "modify"):
            state[a.path] = a.after_hash
        elif a.op == "delete":
            state[a.path] = None
        elif a.op == "mkdir":
            state[a.path] = "dir"
        elif a.op == "rmdir":
            state[a.path] = None
    return state


def apply_files(journal: Journal, run_id: str, target: HostDir) -> int:
    state = final_file_state(journal, run_id)
    count = 0
    for path, digest in sorted(state.items(), key=lambda kv: (kv[1] is None, kv[0].count("/"))):
        if digest is None:
            if target.exists(path):
                target.remove(path)
        elif digest == "dir":
            target.mkdir(path)
        else:
            target.write_file(path, journal.store.get(digest))
        count += 1
    for path, digest in sorted(state.items(), key=lambda kv: -kv[0].count("/")):
        if digest is None and target.exists(path):
            target.remove(path)
    return count


def apply_run(journal: Journal, run_id: str) -> tuple[int, int]:
    """Land a staged run: write its final files into the source directory and
    replay its write statements on the real database. Returns (files, statements)."""
    from saferun.report import replay_db

    rec = journal.get_run(run_id)
    if not rec.source_dir:
        raise ValueError(f"run {run_id} has no source directory")
    files = apply_files(journal, rec.id, HostDir(Path(rec.source_dir)))
    statements = 0
    db_path = rec.meta.get("db_path")
    if db_path:
        statements = replay_db(journal, rec.id, Path(db_path))
    journal.update_meta(rec.id, applied=True)
    return files, statements


def undo_run(journal: Journal, run_id: str, step: int | None = None) -> UndoReport:
    """Undo a finished run against its source directory and database."""
    rec = journal.get_run(run_id)
    if rec.source_dir is None:
        raise ValueError(f"run {run_id} has no source directory to undo against")
    db_path = rec.meta.get("db_path")

    def opener(name: str) -> sqlite3.Connection:
        if not db_path:
            raise ValueError("run has no database")
        return sqlite3.connect(db_path)

    engine = UndoEngine(journal, HostDir(Path(rec.source_dir)), db_opener=opener)
    return engine.undo(run_id, step)
