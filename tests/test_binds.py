"""Bind values: named and positional, as sequences and mappings, per dialect."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from polyquack import Connection, ProgrammingError, connect


@pytest.fixture
def oracle(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        yield conn


@pytest.fixture
def tsql(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "t.duckdb", dialect="tsql") as conn:
        yield conn


@pytest.mark.parametrize(
    ("dialect", "sql", "params"),
    [
        ("oracle", "SELECT :id + 1, :name FROM dual", {"id": 1, "name": "x"}),
        ("oracle", "SELECT :id + 1, :name FROM dual", [1, "x"]),
        ("oracle", "SELECT :1 + 1, :2 FROM dual", [1, "x"]),
        ("oracle", "SELECT :1 + 1, :2 FROM dual", {"1": 1, "2": "x"}),
        ("tsql", "SELECT @id + 1, @name", {"id": 1, "name": "x"}),
        ("tsql", "SELECT @id + 1, @name", [1, "x"]),
        ("tsql", "SELECT @id + 1, @name", {"@id": 1, "@name": "x"}),
        ("tsql", "SELECT ? + 1, ?", [1, "x"]),
        ("postgres", "SELECT $1 + 1, $2", [1, "x"]),
        ("mysql", "SELECT %s + 1, %s", (1, "x")),
    ],
)
def test_bind_styles(tmp_path: Path, dialect: str, sql: str, params: Any) -> None:
    with connect(tmp_path / "b.duckdb", dialect=dialect) as conn:
        assert conn.execute(sql, params) == [(2, "x")]


def test_named_keys_ignore_case_and_prefix(oracle: Connection) -> None:
    assert oracle.execute("SELECT :Id FROM dual", {":ID": 7}) == [(7,)]


def test_repeated_name_takes_one_value_by_name(oracle: Connection) -> None:
    assert oracle.execute("SELECT :a + :b + :a FROM dual", {"a": 1, "b": 10}) == [(12,)]


def test_oracle_list_binds_each_occurrence_left_to_right(oracle: Connection) -> None:
    # python-oracledb: "Bind by position works from left to right and pays no attention
    # to the name of the bind variable"; a repeated name needs its value repeated.
    assert oracle.execute("SELECT :a, :b, :a FROM dual", [1, 2, 3]) == [(1, 2, 3)]
    assert oracle.execute("SELECT :2, :1 FROM dual", ["a", "b"]) == [("a", "b")]
    with pytest.raises(ProgrammingError, match="3 bind placeholder"):
        oracle.execute("SELECT :a, :b, :a FROM dual", [1, 2])
    assert oracle.aborted is False


def test_oracle_list_order_follows_source_text(oracle: Connection) -> None:
    # sqlglot's tree puts FETCH and the CTE elsewhere; values follow the text.
    oracle.execute("CREATE TABLE t (a NUMBER(5))")
    oracle.execute("INSERT INTO t VALUES (1)")
    oracle.execute("INSERT INTO t VALUES (2)")
    oracle.execute("INSERT INTO t VALUES (3)")
    sql = (
        "WITH w AS (SELECT a FROM t WHERE a >= :lo) "
        "SELECT a, :tag FROM w WHERE a <= :hi ORDER BY a FETCH FIRST :n ROWS ONLY"
    )
    assert oracle.execute(sql, [2, "x", 3, 1]) == [(2, "x")]
    assert oracle.execute(sql, {"lo": 2, "tag": "x", "hi": 3, "n": 1}) == [(2, "x")]


def test_oracle_insert_numbered_binds_out_of_order(oracle: Connection) -> None:
    oracle.execute("CREATE TABLE t (a NUMBER(5), b VARCHAR2(5))")
    oracle.execute("INSERT INTO t (a, b) VALUES (:2, :1)", [7, "x"])
    assert oracle.execute("SELECT a, b FROM t") == [(7, "x")]


def test_postgres_numbered_binds_out_of_order(tmp_path: Path) -> None:
    with connect(tmp_path / "p.duckdb", dialect="postgres") as conn:
        assert conn.execute("SELECT $2, $1", ["a", "b"]) == [("b", "a")]


def test_named_binds_in_insert_and_select(oracle: Connection) -> None:
    oracle.execute("CREATE TABLE t (id INT, name VARCHAR2(10))")
    oracle.execute("INSERT INTO t (id, name) VALUES (:id, :name)", {"id": 1, "name": "a"})
    assert oracle.execute("SELECT name FROM t WHERE id = :id", {"id": 1}) == [("a",)]


def test_each_statement_gets_its_own_binds(oracle: Connection) -> None:
    oracle.execute("CREATE TABLE t (id INT, name VARCHAR2(10))")
    oracle.execute(
        "INSERT INTO t (id) VALUES (:id); UPDATE t SET name = :name WHERE id = :id",
        {"id": 1, "name": "a"},
    )
    assert oracle.execute("SELECT id, name FROM t") == [(1, "a")]


def test_cursor_executemany_with_mappings(tsql: Connection) -> None:
    tsql.execute("CREATE TABLE t (id INT, name VARCHAR(10))")
    cursor = tsql.cursor()
    cursor.executemany("INSERT INTO t VALUES (@id, @name)", [{"id": 1, "name": "a"}, [2, "b"]])
    assert cursor.rowcount == 2
    assert cursor.execute("SELECT name FROM t WHERE id = @id", {"id": 2}).fetchall() == [("b",)]
    assert cursor.bindnames() == ("id",)
    assert cursor.bindvars == {"id": 2}


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"id": 1}, "No value given for bind"),
        ({"id": 1, "name": "x", "other": 2}, "not used by the SQL"),
        ({"id": 1, "ID": 2, "name": "x"}, "given twice"),
        ([1], "2 bind"),
        ([1, "x", 3], "3 value"),
        (None, "0 value"),
        ("ab", "not a string"),
    ],
)
def test_bad_bind_values_raise_without_aborting(
    oracle: Connection, params: Any, message: str
) -> None:
    with pytest.raises(ProgrammingError, match=message):
        oracle.execute("SELECT :id, :name FROM dual", params)
    assert oracle.aborted is False


def test_bad_binds_run_nothing(oracle: Connection) -> None:
    oracle.execute("CREATE TABLE t (id INT)")
    with pytest.raises(ProgrammingError):
        oracle.execute("INSERT INTO t VALUES (1); INSERT INTO t VALUES (:id)")
    assert oracle.execute("SELECT count(*) FROM t") == [(0,)]


def test_statement_without_binds_ignores_sequence_values(oracle: Connection) -> None:
    oracle.execute("CREATE TABLE t (id INT); INSERT INTO t VALUES (:1)", [5])
    assert oracle.execute("SELECT id FROM t") == [(5,)]


def test_oracle_numbered_and_named_binds_mixed(oracle: Connection) -> None:
    sql = "SELECT :1, :name, :1 FROM dual"
    assert oracle.execute(sql, {"1": "a", "name": "b"}) == [("a", "b", "a")]
    assert oracle.execute(sql, ["a", "b", "c"]) == [("a", "b", "c")]
    assert oracle.aborted is False
