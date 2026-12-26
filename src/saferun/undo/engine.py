"""Undo a whole run or one step by walking the journal backwards.

Files are restored from the content store. Database statements are undone
with the compensating statements the interception layer recorded. Network
actions have no compensation; they are listed with the reason.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from saferun.intercept.database import from_jsonable
from saferun.journal import DbAction, Entry, FileAction, Journal, NetworkAction
from saferun.workspace import Workspace

DbOpener = Callable[[str], sqlite3.Connection]


@dataclass
class UndoResult:
    entry: Entry
    status: str  # reverted | skipped | failed | not_reversible | already_undone
    detail: str = ""

    def line(self) -> str:
        a = self.entry.action
        text = f"step {self.entry.step:>3}  {a.kind:<7} {a.summary()}: {self.status}"
        return f"{text} ({self.detail})" if self.detail else text


@dataclass
class UndoReport:
    run_id: str
    step: int | None
    results: list[UndoResult] = field(default_factory=list)

    @property
    def reverted(self) -> list[UndoResult]:
        return [r for r in self.results if r.status == "reverted"]

    @property
    def exceptions(self) -> list[UndoResult]:
        return [r for r in self.results if r.status in ("failed", "not_reversible", "skipped")]

    @property
    def clean(self) -> bool:
        return not self.exceptions

    def text(self) -> str:
        head = f"undo {self.run_id}" + (f" step {self.step}" if self.step else "")
        lines = [head, f"reverted {len(self.reverted)}, exceptions {len(self.exceptions)}"]
        lines += [r.line() for r in self.results]
        return "\n".join(lines)


class UndoEngine:
    def __init__(self, journal: Journal, target: Workspace, db_opener: DbOpener | None = None):
        self.journal = journal
        self.target = target
        self.db_opener = db_opener

    def undo(self, run_id: str, step: int | None = None) -> UndoReport:
        entries = self.journal.entries(run_id)
        report = UndoReport(run_id, step)
        later_paths: set[str] = set()
        if step is not None:
            for e in entries:
                if e.step > step and isinstance(e.action, FileAction) and e.undone_at is None:
                    later_paths.add(e.action.path)
            entries = [e for e in entries if e.step == step]
        done: list[int] = []
        connections: dict[str, sqlite3.Connection] = {}
        try:
            for entry in reversed(entries):
                result = self._undo_one(entry, later_paths, connections)
                report.results.append(result)
                if result.status == "reverted":
                    done.append(entry.id)
            for conn in connections.values():
                conn.commit()
        finally:
            for conn in connections.values():
                conn.close()
        self.journal.mark_undone(done)
        return report

    def _undo_one(
        self, entry: Entry, later_paths: set[str], connections: dict[str, sqlite3.Connection]
    ) -> UndoResult:
        if entry.undone_at is not None:
            return UndoResult(entry, "already_undone", f"at {entry.undone_at}")
        if not entry.reversible:
            return UndoResult(entry, "not_reversible", entry.reason)
        action = entry.action
        try:
            if isinstance(action, FileAction):
                if action.path in later_paths:
                    return UndoResult(
                        entry, "skipped", "a later step changed this path; undo that step first"
                    )
                return self._undo_file(entry, action)
            if isinstance(action, DbAction):
                return self._undo_db(entry, action, connections)
            if isinstance(action, NetworkAction):
                return UndoResult(entry, "reverted", entry.reason)
        except Exception as exc:  # noqa: BLE001 - report, do not abort the rest of the undo
            return UndoResult(entry, "failed", f"{type(exc).__name__}: {exc}")
        return UndoResult(entry, "failed", "unknown action kind")

    def _undo_file(self, entry: Entry, action: FileAction) -> UndoResult:
        t = self.target
        if action.op == "create":
            if t.exists(action.path):
                t.remove(action.path)
            return UndoResult(entry, "reverted")
        if action.op == "modify" or action.op == "delete":
            assert action.before_hash is not None
            t.write_file(action.path, self.journal.store.get(action.before_hash))
            return UndoResult(entry, "reverted")
        if action.op == "mkdir":
            if t.exists(action.path):
                t.remove(action.path)
            return UndoResult(entry, "reverted")
        if action.op == "rmdir":
            t.mkdir(action.path)
            return UndoResult(entry, "reverted")
        return UndoResult(entry, "failed", f"unknown file op {action.op}")

    def _undo_db(
        self, entry: Entry, action: DbAction, connections: dict[str, sqlite3.Connection]
    ) -> UndoResult:
        if not action.compensation:
            return UndoResult(entry, "reverted", "nothing to undo")
        if self.db_opener is None:
            return UndoResult(entry, "failed", "no database opener configured")
        conn = connections.get(action.database)
        if conn is None:
            conn = connections[action.database] = self.db_opener(action.database)
        for comp in action.compensation:
            conn.execute(comp["sql"], [from_jsonable(p) for p in comp["params"]])
        return UndoResult(entry, "reverted", f"{len(action.compensation)} statement(s)")
