from __future__ import annotations

import sqlite3

import pytest

from saferun.intercept import JournaledConnection
from saferun.intercept.database import classify, from_jsonable
from saferun.journal import Journal


def apply_compensation(conn: sqlite3.Connection, entries) -> None:
    for e in reversed(entries):
        for comp in e.action.compensation:
            conn.execute(comp["sql"], [from_jsonable(p) for p in comp["params"]])
    conn.commit()


def dump(conn: sqlite3.Connection, table: str):
    return conn.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid").fetchall()


@pytest.fixture
def db(tmp_path):
    j = Journal(tmp_path / "home")
    run = j.create_run("process")
    raw = sqlite3.connect(tmp_path / "app.sqlite")
    raw.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, score REAL)")
    raw.executemany("INSERT INTO users (name, score) VALUES (?, ?)", [("a", 1.0), ("b", 2.0)])
    raw.commit()
    wrapped = JournaledConnection(
        raw, j, run, lambda tool, summary: j.begin_step(run, tool, summary), database="app"
    )
    return j, run, raw, wrapped


def test_classify():
    assert classify('insert into "my table" values (1)') == ("insert", "my table")
    assert classify("UPDATE OR IGNORE t SET x=1") == ("update", "t")
    assert classify("delete from `t` where 1") == ("delete", "t")
    assert classify("CREATE TABLE IF NOT EXISTS t (x)") == ("create_table", "t")
    assert classify("drop table if exists [t]") == ("drop_table", "t")
    assert classify("CREATE UNIQUE INDEX ix ON t(x)") == ("create_index", "ix")
    assert classify("SELECT 1") == ("read", None)
    assert classify("ALTER TABLE t ADD COLUMN y") == ("alter", None)
    assert classify("VACUUM") == ("unknown", None)


def test_dml_compensation_restores_table(db):
    j, run, raw, wrapped = db
    before = dump(raw, "users")
    wrapped.execute("INSERT INTO users (name, score) VALUES (?, ?)", ("c", 3.0))
    wrapped.execute("UPDATE users SET score = score * 10 WHERE name IN ('a', 'c')")
    wrapped.execute("DELETE FROM users WHERE name = :n", {"n": "b"})
    wrapped.executemany("INSERT INTO users (name, score) VALUES (?, ?)", [("d", 4.0), ("e", 5.0)])
    wrapped.execute("SELECT count(*) FROM users")
    wrapped.commit()
    assert dump(raw, "users") != before
    entries = j.entries(run)
    ops = [e.action.op for e in entries]
    assert ops == ["insert", "update", "delete", "insert", "insert", "read"]
    assert all(e.reversible for e in entries)
    assert entries[1].action.rows_affected == 2 and len(entries[1].action.compensation) == 2
    assert entries[2].action.params == {"n": "b"}
    apply_compensation(raw, entries)
    assert dump(raw, "users") == before


def test_ddl_compensation(db):
    j, run, raw, wrapped = db
    before = dump(raw, "users")
    wrapped.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body BLOB)")
    wrapped.execute("INSERT INTO notes (body) VALUES (?)", (b"\x00\xff",))
    wrapped.execute("CREATE INDEX users_name ON users(name)")
    wrapped.execute("DROP INDEX users_name")
    wrapped.execute("DROP TABLE users")
    wrapped.commit()
    entries = j.entries(run)
    assert all(e.reversible for e in entries), [e.reason for e in entries]
    assert entries[1].action.compensation[0]["params"] == [1]
    assert {"__bytes__": "00ff"} in entries[1].action.params
    apply_compensation(raw, entries)
    assert dump(raw, "users") == before
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"users"}


def test_without_rowid_and_alter_are_not_reversible(db):
    j, run, raw, wrapped = db
    raw.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID")
    wrapped.execute("INSERT INTO kv VALUES ('a', 'b')")
    wrapped.execute("ALTER TABLE users ADD COLUMN extra TEXT")
    entries = j.entries(run)
    assert [e.reversible for e in entries] == [False, False]
    assert "rowid" in entries[0].reason and "ALTER" in entries[1].reason
