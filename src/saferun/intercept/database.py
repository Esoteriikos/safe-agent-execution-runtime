"""Database interception for sqlite3.

Every statement is recorded. For writes, the compensating statements that
undo it are computed by diffing the affected table by rowid before and
after. That is O(rows in the table) per statement but it needs no SQL
parsing beyond the statement type and table name, so it is right for any
WHERE clause, trigger-free. Tables declared WITHOUT ROWID cannot be
diffed this way and are recorded as not reversible.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from saferun.journal import DbAction, Journal

_IDENT = r'("[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$]*)'
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("insert", re.compile(rf"^\s*(?:INSERT|REPLACE)(?:\s+OR\s+\w+)?\s+INTO\s+{_IDENT}", re.I)),
    ("update", re.compile(rf"^\s*UPDATE(?:\s+OR\s+\w+)?\s+{_IDENT}", re.I)),
    ("delete", re.compile(rf"^\s*DELETE\s+FROM\s+{_IDENT}", re.I)),
    (
        "create_table",
        re.compile(
            rf"^\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_IDENT}", re.I
        ),
    ),
    ("drop_table", re.compile(rf"^\s*DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_IDENT}", re.I)),
    (
        "create_index",
        re.compile(rf"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?{_IDENT}", re.I),
    ),
    ("drop_index", re.compile(rf"^\s*DROP\s+INDEX\s+(?:IF\s+EXISTS\s+)?{_IDENT}", re.I)),
    ("alter", re.compile(r"^\s*ALTER\s+TABLE", re.I)),
    ("read", re.compile(r"^\s*(?:SELECT|WITH|EXPLAIN|PRAGMA)\b", re.I)),
    ("transaction", re.compile(r"^\s*(?:BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", re.I)),
]


def _unquote(name: str) -> str:
    if name[:1] in ('"', "`", "[") and len(name) >= 2:
        return name[1:-1]
    return name


def classify(sql: str) -> tuple[str, str | None]:
    for op, pattern in _PATTERNS:
        m = pattern.match(sql)
        if m:
            name = _unquote(m.group(1)) if m.groups() else None
            return op, name
    return "unknown", None


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class JournaledConnection:
    """Wraps a sqlite3 connection. Use `execute`/`executemany` as usual."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        journal: Journal,
        run_id: str,
        step: Callable[[str, str], int],
        database: str = "default",
    ) -> None:
        self.conn = conn
        self.journal = journal
        self.run_id = run_id
        self._step = step
        self.database = database

    def irreversible_reason(self, sql: str) -> str | None:
        """Before running `sql`: why it could not be undone, or None if it can.
        Used by the policy to warn or refuse ahead of the statement."""
        op, table = classify(sql)
        if op == "alter":
            return "ALTER TABLE has no recorded compensation"
        if op in ("insert", "update", "delete", "drop_table") and table:
            schema = self._schema("table", table)
            if schema and "WITHOUT ROWID" in schema.upper():
                return f"table {table} has no rowid; its rows cannot be diffed"
        if op == "other":
            return "statement type not understood; no compensation recorded"
        return None

    # ----- snapshots of one table -----------------------------------
    def _columns(self, table: str) -> list[str]:
        return [r[1] for r in self.conn.execute(f"PRAGMA table_info({q(table)})")]

    def _rows(self, table: str) -> dict[int, tuple[Any, ...]] | None:
        try:
            cur = self.conn.execute(f"SELECT rowid, * FROM {q(table)}")
        except sqlite3.OperationalError:
            return None
        return {int(r[0]): tuple(r[1:]) for r in cur}

    def _schema(self, kind: str, name: str) -> str | None:
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = ? AND name = ?", (kind, name)
        ).fetchone()
        return row[0] if row else None

    def _table_dump(self, table: str) -> list[dict[str, Any]] | None:
        rows = self._rows(table)
        if rows is None:
            return None
        cols = self._columns(table)
        placeholders = ",".join("?" for _ in range(len(cols) + 1))
        col_list = ",".join(["rowid", *(q(c) for c in cols)])
        return [
            {
                "sql": f"INSERT INTO {q(table)} ({col_list}) VALUES ({placeholders})",
                "params": [rid, *vals],
            }
            for rid, vals in rows.items()
        ]

    # ----- the public surface ---------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Cursor:
        op, table = classify(sql)
        step = self._step("db_execute", " ".join(sql.split())[:80])
        if op in ("read", "transaction"):
            cur = self.conn.execute(sql, params)
            self._record(step, sql, params, op, table, 0, [], True, "read or transaction control")
            return cur
        if op in ("insert", "update", "delete") and table:
            return self._execute_dml(step, sql, params, op, table)
        if op == "create_table" and table:
            existed = self._schema("table", table) is not None
            cur = self.conn.execute(sql, params)
            comp = [] if existed else [{"sql": f"DROP TABLE IF EXISTS {q(table)}", "params": []}]
            self._record(step, sql, params, op, table, 0, comp, True, "")
            return cur
        if op == "drop_table" and table:
            schema = self._schema("table", table)
            dump = self._table_dump(table) if schema else []
            indexes = [
                r[0]
                for r in self.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index'"
                    " AND tbl_name=? AND sql IS NOT NULL",
                    (table,),
                )
            ]
            cur = self.conn.execute(sql, params)
            if schema is None:
                self._record(step, sql, params, op, table, 0, [], True, "table did not exist")
            elif dump is None:
                self._record(
                    step,
                    sql,
                    params,
                    op,
                    table,
                    0,
                    [],
                    False,
                    "WITHOUT ROWID table cannot be dumped",
                )
            else:
                comp = [{"sql": schema, "params": []}, *dump] + [
                    {"sql": s, "params": []} for s in indexes
                ]
                self._record(step, sql, params, op, table, len(dump), comp, True, "")
            return cur
        if op == "create_index" and table:
            existed = self._schema("index", table) is not None
            cur = self.conn.execute(sql, params)
            comp = [] if existed else [{"sql": f"DROP INDEX IF EXISTS {q(table)}", "params": []}]
            self._record(step, sql, params, op, table, 0, comp, True, "")
            return cur
        if op == "drop_index" and table:
            schema = self._schema("index", table)
            cur = self.conn.execute(sql, params)
            comp = [{"sql": schema, "params": []}] if schema else []
            self._record(step, sql, params, op, table, 0, comp, True, "")
            return cur
        cur = self.conn.execute(sql, params)
        reason = (
            "ALTER TABLE has no recorded compensation"
            if op == "alter"
            else "statement type not understood; no compensation recorded"
        )
        self._record(step, sql, params, op, table, self.conn.total_changes, [], False, reason)
        return cur

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> None:
        for params in seq_of_params:
            self.execute(sql, params)

    def commit(self) -> None:
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def close(self) -> None:
        self.conn.close()

    # ----- internals ---------------------------------------------------
    def _execute_dml(
        self, step: int, sql: str, params: Sequence[Any] | dict[str, Any], op: str, table: str
    ) -> sqlite3.Cursor:
        before = self._rows(table)
        cur = self.conn.execute(sql, params)
        affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        if before is None:
            self._record(
                step, sql, params, op, table, affected, [], False, "table has no rowid; cannot diff"
            )
            return cur
        after = self._rows(table) or {}
        cols = self._columns(table)
        comp: list[dict[str, Any]] = []
        for rid in after.keys() - before.keys():
            comp.append({"sql": f"DELETE FROM {q(table)} WHERE rowid = ?", "params": [rid]})
        for rid in after.keys() & before.keys():
            if after[rid] != before[rid]:
                sets = ", ".join(f"{q(c)} = ?" for c in cols)
                comp.append(
                    {
                        "sql": f"UPDATE {q(table)} SET {sets} WHERE rowid = ?",
                        "params": [*before[rid], rid],
                    }
                )
        placeholders = ",".join("?" for _ in range(len(cols) + 1))
        col_list = ",".join(["rowid", *(q(c) for c in cols)])
        for rid in before.keys() - after.keys():
            comp.append(
                {
                    "sql": f"INSERT INTO {q(table)} ({col_list}) VALUES ({placeholders})",
                    "params": [rid, *before[rid]],
                }
            )
        self._record(step, sql, params, op, table, affected, comp, True, "")
        return cur

    def _record(
        self,
        step: int,
        sql: str,
        params: Sequence[Any] | dict[str, Any],
        op: str,
        table: str | None,
        affected: int,
        comp: list[dict[str, Any]],
        reversible: bool,
        reason: str,
    ) -> None:
        stored_params: list[Any] | dict[str, Any] | None
        if isinstance(params, dict):
            stored_params = {k: _jsonable(v) for k, v in params.items()}
        else:
            stored_params = [_jsonable(v) for v in params]
        action = DbAction(
            database=self.database,
            statement=sql,
            params=stored_params,
            op=op,
            table=table,
            rows_affected=affected,
            compensation=[
                {"sql": c["sql"], "params": [_jsonable(v) for v in c["params"]]} for c in comp
            ],
        )
        self.journal.record(self.run_id, step, action, reversible=reversible, reason=reason)


def _jsonable(value: Any) -> Any:
    if isinstance(value, bytes | bytearray | memoryview):
        return {"__bytes__": bytes(value).hex()}
    return value


def from_jsonable(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"__bytes__"}:
        return bytes.fromhex(value["__bytes__"])
    return value
