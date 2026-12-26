"""Text views of a run: the journal and the diff of its changes."""

from __future__ import annotations

import difflib
import sqlite3
from pathlib import Path

from saferun.intercept.database import from_jsonable
from saferun.journal import DbAction, FileAction, Journal, NetworkAction


def format_journal(journal: Journal, run_id: str) -> str:
    rec = journal.get_run(run_id)
    lines = [
        f"run {rec.id}  backend={rec.backend}  status={rec.status}"
        + ("  staged" if rec.staged else ""),
        f"task: {rec.task}" if rec.task else "task: (none)",
    ]
    if rec.source_dir:
        lines.append(f"source: {rec.source_dir}")
    entries = journal.entries(run_id)
    by_step: dict[int, list] = {}
    for e in entries:
        by_step.setdefault(e.step, []).append(e)
    for step, _started, tool, summary in journal.steps(run_id):
        lines.append(f"step {step:>3}  {tool:<13} {summary}")
        for e in by_step.get(step, []):
            flag = "undone" if e.undone_at else ("ok" if e.reversible else "irreversible")
            tail = f" ({e.reason})" if e.reason and not e.reversible else ""
            lines.append(f"          {e.kind:<7} {e.action.summary()}  [{flag}]{tail}")
    total = len(entries)
    irreversible = sum(1 for e in entries if not e.reversible)
    lines.append(f"{total} actions, {irreversible} irreversible")
    for step, _started, tool, summary in journal.steps(run_id):
        if tool.startswith("denied:"):
            lines.append(f"denied at step {step}: {tool[7:]} {summary}")
    for e in entries:
        if not e.reversible and not e.undone_at:
            lines.append(f"cannot be undone: step {e.step} {e.action.summary()} ({e.reason})")
    return "\n".join(lines)


def _text(data: bytes) -> list[str] | None:
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def format_diff(journal: Journal, run_id: str) -> str:
    """One unified diff per changed file (first before, last after), then db and network."""
    first_before: dict[str, bytes | None] = {}
    last_after: dict[str, bytes | None] = {}
    db_lines: list[str] = []
    net_lines: list[str] = []
    dir_first: dict[str, str] = {}
    dir_last: dict[str, str] = {}
    for e in journal.entries(run_id):
        a = e.action
        if isinstance(a, FileAction):
            if a.op in ("mkdir", "rmdir"):
                dir_first.setdefault(a.path, a.op)
                dir_last[a.path] = a.op
                continue
            before = journal.store.get(a.before_hash) if a.before_hash else None
            after = journal.store.get(a.after_hash) if a.after_hash else None
            first_before.setdefault(a.path, before)
            last_after[a.path] = after
        elif isinstance(a, DbAction):
            if a.op not in ("read", "transaction"):
                db_lines.append(
                    f"  {a.database}: {' '.join(a.statement.split())}"
                    + (f"  params={a.params}" if a.params else "")
                    + (f"  rows={a.rows_affected}" if a.rows_affected else "")
                    + ("" if e.reversible else f"  [irreversible: {e.reason}]")
                )
        elif isinstance(a, NetworkAction):
            status = "staged, not sent" if a.status is None else f"status {a.status}"
            net_lines.append(f"  {a.summary().split(' -> ')[0]}  ({status})")
    out: list[str] = []
    for path in sorted(first_before):
        before, after = first_before[path], last_after.get(path)
        if before == after:
            continue
        if before is None:
            label = "created"
        elif after is None:
            label = "deleted"
        else:
            label = "modified"
        out.append(f"--- {path} ({label})")
        b_lines = _text(before) if before is not None else []
        a_lines = _text(after) if after is not None else []
        if b_lines is None or a_lines is None:
            out.append(f"  binary: {len(before or b'')} -> {len(after or b'')} bytes")
            continue
        out.extend(
            line.rstrip("\n")
            for line in difflib.unified_diff(
                b_lines, a_lines, fromfile=f"a/{path}", tofile=f"b/{path}", n=2
            )
        )
    for path in sorted(dir_last):
        if dir_first[path] == dir_last[path]:
            label = "directory created" if dir_last[path] == "mkdir" else "directory removed"
            out.append(f"--- {path}/ ({label})")
    if db_lines:
        out.append("database statements:")
        out.extend(db_lines)
    if net_lines:
        out.append("network requests:")
        out.extend(net_lines)
    return "\n".join(out) if out else "no changes recorded"


def replay_db(journal: Journal, run_id: str, db_path: Path) -> int:
    """Apply a staged run's write statements to the real database, in order."""
    conn = sqlite3.connect(db_path)
    count = 0
    try:
        for e in journal.entries(run_id):
            a = e.action
            if isinstance(a, DbAction) and a.op not in ("read", "transaction"):
                params = a.params or []
                if isinstance(params, dict):
                    conn.execute(a.statement, {k: from_jsonable(v) for k, v in params.items()})
                else:
                    conn.execute(a.statement, [from_jsonable(v) for v in params])
                count += 1
        conn.commit()
    finally:
        conn.close()
    return count
