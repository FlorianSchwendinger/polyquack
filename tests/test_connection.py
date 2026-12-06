"""Smoke tests: translation and execution against a DuckDB file."""

from pathlib import Path

import pytest

from polyquack import connect
from polyquack.errors import TranslationError
from polyquack.translate import translate


def test_postgres_limit_runs(tmp_path: Path) -> None:
    with connect(tmp_path / "a.duckdb", dialect="postgres") as conn:
        conn.execute("CREATE TABLE t (id INT)")
        conn.execute("INSERT INTO t VALUES (1), (2), (3)")
        assert conn.execute("SELECT id FROM t ORDER BY id LIMIT 2") == [(1,), (2,)]


def test_tsql_top_translates_to_limit() -> None:
    assert [s.sql for s in translate("SELECT TOP 5 id FROM t", "tsql")] == [
        "SELECT id FROM t LIMIT 5"
    ]


def test_bad_sql_raises_translation_error(tmp_path: Path) -> None:
    with (
        connect(tmp_path / "b.duckdb", dialect="postgres") as conn,
        pytest.raises(TranslationError),
    ):
        conn.execute("SELECT FROM WHERE")


def test_rollback_discards_pending_work(tmp_path: Path) -> None:
    path = tmp_path / "c.duckdb"
    with connect(path, dialect="postgres") as conn:
        conn.execute("CREATE TABLE t (id INT)")
        conn.commit()
        conn.execute("INSERT INTO t VALUES (1)")
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM t") == [(0,)]


def test_oracle_numbered_binds_run(tmp_path: Path) -> None:
    with connect(tmp_path / "d.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE xyz (a INT, b VARCHAR, c INT)")
        conn.execute("insert into xyz (a, b, c) values (:1, :2, :3)", [1, "x", 10])
        assert conn.execute("SELECT a, b, c FROM xyz") == [(1, "x", 10)]


def test_mysql_percent_s_runs(tmp_path: Path) -> None:
    with connect(tmp_path / "e.duckdb", dialect="mysql") as conn:
        conn.execute("CREATE TABLE t (id INT)")
        conn.execute("INSERT INTO t (id) VALUES (%s)", [5])
        assert conn.execute("SELECT id FROM t WHERE id = %s", [5]) == [(5,)]


def test_explain_returns_statements_without_running(tmp_path: Path) -> None:
    with connect(tmp_path / "x.duckdb", dialect="tsql") as conn:
        assert conn.explain("SELECT TOP 2 id FROM t") == ["SELECT id FROM t LIMIT 2"]
        assert conn.explain("CREATE TABLE never_made (id INT)") == [
            "CREATE TABLE never_made (id INT)"
        ]
        assert conn.execute("SHOW TABLES") == []


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("INSERT INTO r VALUES (3, 'c') RETURNING id", [(3,)]),
        ("UPDATE r SET name = 'z' WHERE id = 1 RETURNING id, name", [(1, "z")]),
        ("DELETE FROM r WHERE id = 2 RETURNING name", [("b",)]),
        ("VALUES (1, 'x')", [(1, "x")]),
        ("SHOW TABLES", [("r",)]),
    ],
)
def test_statements_that_return_rows(
    tmp_path: Path, sql: str, expected: list[tuple[object, ...]]
) -> None:
    with connect(tmp_path / "r.duckdb", dialect="postgres") as conn:
        conn.execute("CREATE TABLE r (id INT, name VARCHAR)")
        conn.execute("INSERT INTO r VALUES (1, 'a'), (2, 'b')")
        assert conn.execute(sql) == expected


def test_returning_rowcount_and_status_statements(tmp_path: Path) -> None:
    with connect(tmp_path / "r.duckdb", dialect="postgres") as conn:
        cursor = conn.cursor()
        assert cursor.execute("CREATE TABLE r (id INT)").description is None
        cursor.execute("INSERT INTO r VALUES (1), (2) RETURNING id")
        assert cursor.fetchall() == [(1,), (2,)]
        assert cursor.rowcount == 2
        assert cursor.description is not None
        cursor.execute("UPDATE r SET id = id + 1")
        assert cursor.rowcount == 2
        assert cursor.description is None
        cursor.execute("SELECT id AS Count FROM r ORDER BY id")
        assert cursor.fetchall() == [(2,), (3,)]
