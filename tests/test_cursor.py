"""Cursor behaviour: fetch methods, description and arraysize."""

import pytest

from polyquack import Connection
from polyquack.errors import ConnectionClosedError, InterfaceError, ProgrammingError


def test_fetchone_then_none(conn: Connection) -> None:
    cursor = conn.cursor().execute("SELECT id FROM users ORDER BY id")
    assert cursor.fetchone() == (1,)
    assert cursor.fetchone() == (2,)
    assert cursor.fetchone() is None


def test_fetchmany_uses_arraysize(conn: Connection) -> None:
    cursor = conn.cursor()
    cursor.arraysize = 2
    cursor.execute("SELECT id FROM users ORDER BY id")
    assert cursor.fetchmany() == [(1,), (2,)]
    assert cursor.fetchmany() == []


def test_fetchall_returns_remaining(conn: Connection) -> None:
    cursor = conn.cursor().execute("SELECT id FROM users ORDER BY id")
    cursor.fetchone()
    assert cursor.fetchall() == [(2,)]


def test_description_names_only(conn: Connection) -> None:
    cursor = conn.cursor().execute("SELECT id, name FROM users")
    assert cursor.description is not None
    assert [col[0] for col in cursor.description] == ["id", "name"]
    assert all(col[1] is None for col in cursor.description)


def test_description_none_for_dml(conn: Connection) -> None:
    cursor = conn.cursor().execute("INSERT INTO users (id, name) VALUES (9, 'x')")
    assert cursor.description is None


def test_fetch_before_execute_raises(conn: Connection) -> None:
    with pytest.raises(ProgrammingError):
        conn.cursor().fetchone()


def test_close_releases_rows(conn: Connection) -> None:
    cursor = conn.cursor().execute("SELECT id FROM users")
    cursor.close()
    with pytest.raises(ConnectionClosedError):
        cursor.fetchall()


def test_executemany_sums_rowcount(conn: Connection) -> None:
    cursor = conn.cursor()
    cursor.executemany("INSERT INTO users (id, name) VALUES ($1, $2)", [(10, "a"), (11, "b")])
    assert cursor.rowcount == 2
    assert conn.execute("SELECT count(*) FROM users") == [(4,)]


def test_rowcount_for_dml_and_minus_one_for_queries(conn: Connection) -> None:
    cursor = conn.cursor().execute("UPDATE users SET name = 'z' WHERE id = 1")
    assert cursor.rowcount == 1
    assert conn.cursor().execute("SELECT id FROM users").rowcount == -1


def test_prepare_then_execute_none(conn: Connection) -> None:
    cursor = conn.cursor()
    cursor.prepare("SELECT name FROM users WHERE id = $1")
    cursor.execute(None, [2])
    assert cursor.fetchall() == [("bob",)]
    assert cursor.statement == "SELECT name FROM users WHERE id = $1"


def test_execute_none_without_prepare_raises(conn: Connection) -> None:
    with pytest.raises(ProgrammingError):
        conn.cursor().execute(None)


def test_bindnames_and_bindvars(conn: Connection) -> None:
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM users WHERE id = $1 AND name <> $2", [1, "x"])
    assert cursor.bindnames() == ("1", "2")
    assert cursor.bindvars == [1, "x"]


def test_bindnames_requires_a_statement(conn: Connection) -> None:
    with pytest.raises(ProgrammingError):
        conn.cursor().bindnames()


def test_closed_cursor_raises_like_python_oracledb(conn: Connection) -> None:
    cursor = conn.cursor().execute("SELECT id FROM users ORDER BY id")
    cursor.close()
    operations = [
        lambda: cursor.execute("SELECT 1"),
        lambda: cursor.executemany("SELECT 1", [()]),
        lambda: cursor.prepare("SELECT 1"),
        cursor.fetchone,
        cursor.fetchall,
        lambda: cursor.fetchmany(1),
        lambda: cursor.description,
        lambda: cursor.bindvars,
        cursor.bindnames,
        lambda: cursor.arraysize,
        cursor.close,
    ]
    for operation in operations:
        with pytest.raises(ConnectionClosedError, match="Cursor is closed"):
            operation()
    with pytest.raises(InterfaceError):
        cursor.arraysize = 5
    assert cursor.rowcount == -1
    assert cursor.statement is None


def test_cursor_of_closed_connection_raises(conn: Connection) -> None:
    cursor = conn.cursor()
    conn.close()
    with pytest.raises(ConnectionClosedError, match="Connection is closed"):
        cursor.execute("SELECT 1")


def test_fetchmany_negative_size_raises_and_keeps_rows(conn: Connection) -> None:
    cursor = conn.cursor().execute("SELECT id FROM users ORDER BY id")
    with pytest.raises(InterfaceError, match="0 or more"):
        cursor.fetchmany(-1)
    assert cursor.fetchmany(0) == []
    assert cursor.fetchall() == [(1,), (2,)]
