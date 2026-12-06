"""Boolean results per dialect, matching what each database's Python driver returns."""

from pathlib import Path

import pytest

from polyquack import connect


@pytest.mark.parametrize(
    ("dialect", "sql", "expected"),
    [
        ("postgres", "SELECT 1 = 1, 2 < 1", (True, False)),
        ("oracle", "SELECT 1 = 1, 2 < 1 FROM dual", (True, False)),
        ("oracle", "SELECT TRUE FROM dual", (True,)),
        ("tsql", "SELECT CAST(1 AS BIT), CAST(0 AS BIT)", (True, False)),
        ("mysql", "SELECT 1 = 1, 2 < 1", (1, 0)),
        ("mysql", "SELECT TRUE", (1,)),
    ],
)
def test_boolean_result_types(
    tmp_path: Path, dialect: str, sql: str, expected: tuple[object, ...]
) -> None:
    with connect(tmp_path / "b.duckdb", dialect=dialect) as conn:
        row = conn.execute(sql)[0]
    assert row == expected
    assert [type(value) for value in row] == [type(value) for value in expected]


def test_tsql_bit_column_is_a_flag(tmp_path: Path) -> None:
    with connect(tmp_path / "b.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE t (id INT, f BIT)")
        conn.execute("INSERT INTO t VALUES (1, 1), (2, 0), (3, NULL)")
        assert conn.execute("SELECT f FROM t ORDER BY id") == [(True,), (False,), (None,)]
        assert conn.execute("SELECT id FROM t WHERE f = 1") == [(1,)]
        assert conn.execute("SELECT id FROM t WHERE f = 0") == [(2,)]


def test_oracle_boolean_column(tmp_path: Path) -> None:
    with connect(tmp_path / "b.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE t (f BOOLEAN)")
        conn.execute("INSERT INTO t VALUES (TRUE)")
        assert conn.execute("SELECT f FROM t") == [(True,)]
