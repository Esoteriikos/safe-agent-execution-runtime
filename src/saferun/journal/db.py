"""The action journal: runs, steps and actions in one SQLite file."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from saferun.sandbox.base import SnapshotRef, new_id

from .models import Action, Entry, action_from_dict, action_to_dict
from .store import ContentStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    backend TEXT NOT NULL,
    task TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    staged INTEGER NOT NULL DEFAULT 0,
    source_dir TEXT,
    sandbox_id TEXT,
    snapshot_backend TEXT,
    snapshot_ref TEXT,
    parent_run TEXT,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS steps (
    run_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    tool TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, step)
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    reversible INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL,
    undone_at TEXT
);
CREATE INDEX IF NOT EXISTS actions_run ON actions (run_id, seq);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass
class StepRecord:
    step: int
    started_at: str
    finished_at: str | None
    tool: str
    summary: str

    @property
    def refused(self) -> bool:
        return self.tool.startswith("denied:")

    @property
    def duration_s(self) -> float | None:
        if not self.finished_at:
            return None
        start = datetime.fromisoformat(self.started_at)
        end = datetime.fromisoformat(self.finished_at)
        return max(0.0, (end - start).total_seconds())


@dataclass
class RunRecord:
    id: str
    created_at: str
    backend: str
    task: str
    status: str
    staged: bool
    source_dir: str | None
    sandbox_id: str | None
    snapshot: SnapshotRef | None
    parent_run: str | None
    meta: dict[str, Any]


_OPEN_LOCK = threading.Lock()


class Journal:
    """Owns `journal.sqlite` and `store/` under one home directory."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.store = ContentStore(self.home / "store")
        self.path = self.home / "journal.sqlite"
        # Several runs (a race) open one journal at once: switching to WAL and
        # creating the schema is done by one thread at a time.
        with _OPEN_LOCK:
            self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Columns added after the first release, for journals written before them."""
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(steps)")}
        if "finished_at" not in cols:
            self._conn.execute("ALTER TABLE steps ADD COLUMN finished_at TEXT")

    def close(self) -> None:
        self._conn.close()

    # ----- runs --------------------------------------------------------
    def create_run(
        self,
        backend: str,
        task: str = "",
        staged: bool = False,
        source_dir: str | None = None,
        sandbox_id: str | None = None,
        parent_run: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> str:
        run_id = new_id("run")
        self._conn.execute(
            "INSERT INTO runs (id, created_at, backend, task, status, staged, source_dir,"
            " sandbox_id, parent_run, meta) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                now(),
                backend,
                task,
                "running",
                int(staged),
                source_dir,
                sandbox_id,
                parent_run,
                json.dumps(meta or {}),
            ),
        )
        self._conn.commit()
        return run_id

    def get_run(self, run_id: str) -> RunRecord:
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"no run {run_id}")
        cols = [d[0] for d in self._conn.execute("SELECT * FROM runs LIMIT 0").description]
        data = dict(zip(cols, row, strict=True))
        snap = None
        if data["snapshot_ref"]:
            snap = SnapshotRef(data["snapshot_backend"], data["snapshot_ref"], data["sandbox_id"])
        return RunRecord(
            id=data["id"],
            created_at=data["created_at"],
            backend=data["backend"],
            task=data["task"],
            status=data["status"],
            staged=bool(data["staged"]),
            source_dir=data["source_dir"],
            sandbox_id=data["sandbox_id"],
            snapshot=snap,
            parent_run=data["parent_run"],
            meta=json.loads(data["meta"]),
        )

    def list_runs(self) -> list[RunRecord]:
        ids = [r[0] for r in self._conn.execute("SELECT id FROM runs ORDER BY created_at")]
        return [self.get_run(i) for i in ids]

    def set_status(self, run_id: str, status: str) -> None:
        self._conn.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run_id))
        self._conn.commit()

    def set_snapshot(self, run_id: str, snapshot: SnapshotRef) -> None:
        self._conn.execute(
            "UPDATE runs SET snapshot_backend = ?, snapshot_ref = ? WHERE id = ?",
            (snapshot.backend, snapshot.ref, run_id),
        )
        self._conn.commit()

    def update_meta(self, run_id: str, **values: Any) -> None:
        meta = self.get_run(run_id).meta
        meta.update(values)
        self._conn.execute("UPDATE runs SET meta = ? WHERE id = ?", (json.dumps(meta), run_id))
        self._conn.commit()

    # ----- steps -------------------------------------------------------
    def begin_step(self, run_id: str, tool: str, summary: str = "") -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(step), 0) + 1 FROM steps WHERE run_id = ?", (run_id,)
        ).fetchone()
        step = int(row[0])
        ts = now()
        # The previous step ends when the next one begins; close() ends the last.
        self._conn.execute(
            "UPDATE steps SET finished_at = ? WHERE run_id = ? AND finished_at IS NULL",
            (ts, run_id),
        )
        self._conn.execute(
            "INSERT INTO steps (run_id, step, started_at, tool, summary) VALUES (?,?,?,?,?)",
            (run_id, step, ts, tool, summary),
        )
        self._conn.commit()
        return step

    def finish_steps(self, run_id: str) -> None:
        self._conn.execute(
            "UPDATE steps SET finished_at = ? WHERE run_id = ? AND finished_at IS NULL",
            (now(), run_id),
        )
        self._conn.commit()

    def step_records(self, run_id: str) -> list[StepRecord]:
        return [
            StepRecord(*r)
            for r in self._conn.execute(
                "SELECT step, started_at, finished_at, tool, summary FROM steps"
                " WHERE run_id = ? ORDER BY step",
                (run_id,),
            )
        ]

    def steps(self, run_id: str) -> list[tuple[int, str, str, str]]:
        return [
            tuple(r)
            for r in self._conn.execute(
                "SELECT step, started_at, tool, summary FROM steps WHERE run_id = ? ORDER BY step",
                (run_id,),
            )
        ]

    # ----- actions -----------------------------------------------------
    def record(
        self, run_id: str, step: int, action: Action, reversible: bool, reason: str = ""
    ) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM actions WHERE run_id = ?", (run_id,)
        ).fetchone()
        seq = int(row[0])
        cur = self._conn.execute(
            "INSERT INTO actions (run_id, step, seq, ts, kind, reversible, reason, payload)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                run_id,
                step,
                seq,
                now(),
                action.kind,
                int(reversible),
                reason,
                json.dumps(action_to_dict(action)),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def entries(self, run_id: str, step: int | None = None) -> list[Entry]:
        sql = "SELECT id, run_id, step, seq, ts, reversible, reason, payload, undone_at"
        sql += " FROM actions WHERE run_id = ?"
        params: list[Any] = [run_id]
        if step is not None:
            sql += " AND step = ?"
            params.append(step)
        sql += " ORDER BY seq"
        out: list[Entry] = []
        for row in self._conn.execute(sql, params):
            out.append(
                Entry(
                    id=row[0],
                    run_id=row[1],
                    step=row[2],
                    seq=row[3],
                    ts=row[4],
                    reversible=bool(row[5]),
                    reason=row[6],
                    action=action_from_dict(json.loads(row[7])),
                    undone_at=row[8],
                )
            )
        return out

    def mark_undone(self, action_ids: list[int]) -> None:
        ts = now()
        self._conn.executemany(
            "UPDATE actions SET undone_at = ? WHERE id = ?", [(ts, i) for i in action_ids]
        )
        self._conn.commit()

    def raw_bytes(self) -> bytes:
        """The journal file plus the WAL, for leak tests."""
        self._conn.execute("PRAGMA wal_checkpoint(FULL)")
        return self.path.read_bytes()
