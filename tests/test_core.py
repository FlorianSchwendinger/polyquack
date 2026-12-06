"""Core behaviour: dialect validation, DB-API error mapping, user transaction statements, types."""

import datetime
from pathlib import Path

import pytest

import polyquack
from polyquack import (
    Connection,
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
    UnsupportedDialectError,
    connect,
)


def test_unknown_dialect_fails_at_connect(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedDialectError):
        connect(tmp_path / "x.duckdb", dialect="informix")


def test_dialect_is_normalized(tmp_path: Path) -> None:
    with connect(tmp_path / "x.duckdb", dialect="  TSQL ") as conn:
        assert conn.dialect == "tsql"


def test_hierarchy_is_dbapi() -> None:
    assert issubclass(UnsupportedDialectError, InterfaceError)
    assert issubclass(ProgrammingError, polyquack.DatabaseError)


def test_missing_table_is_programming_error(conn: Connection) -> None:
    with pytest.raises(ProgrammingError):
        conn.execute("SELECT * FROM nope")


def test_duplicate_key_is_integrity_error(conn: Connection) -> None:
    conn.execute("CREATE TABLE u2 (id INT PRIMARY KEY)")
    conn.execute("INSERT INTO u2 VALUES (1)")
    with pytest.raises(IntegrityError):
        conn.execute("INSERT INTO u2 VALUES (1)")


def test_user_commit_statement_commits(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    with connect(path, dialect="tsql") as conn:
        conn.execute("CREATE TABLE t (id INT)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.execute("COMMIT TRANSACTION")
    with connect(path, dialect="tsql") as conn:
        assert conn.execute("SELECT count(*) FROM t") == [(1,)]


def test_user_rollback_statement_discards(conn: Connection) -> None:
    conn.execute("INSERT INTO users (id, name) VALUES (5, 'e')")
    conn.execute("ROLLBACK TRANSACTION")
    assert conn.execute("SELECT count(*) FROM users") == [(2,)]


def test_user_begin_inside_open_transaction_is_harmless(conn: Connection) -> None:
    conn.execute("INSERT INTO users (id, name) VALUES (6, 'f')")
    conn.execute("BEGIN TRANSACTION")
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM users") == [(2,)]


def test_explain_marks_control_statements(tmp_path: Path) -> None:
    with connect(tmp_path / "x.duckdb", dialect="tsql") as conn:
        assert conn.explain("SELECT 1; COMMIT") == ["SELECT 1", "-- polyquack: commit"]


def test_closed_connection_raises_interface_error(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.duckdb", dialect="postgres")
    conn.close()
    with pytest.raises(InterfaceError):
        conn.cursor()


def test_types() -> None:
    assert polyquack.Date(2026, 12, 4) == datetime.date(2026, 12, 4)
    assert polyquack.Timestamp(2026, 12, 4, 10, 30) == datetime.datetime(2026, 12, 4, 10, 30)
    assert polyquack.Binary(bytearray(b"ab")) == b"ab"


def test_operational_error_class_exists() -> None:
    assert issubclass(OperationalError, polyquack.DatabaseError)
