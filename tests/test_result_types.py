"""Result value types per dialect, matching what each database's Python driver returns."""

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest

from polyquack import Connection, IntegrityError, connect


@pytest.fixture
def oracle(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        conn.execute(
            "CREATE TABLE n (a NUMBER, b NUMBER(10), c NUMBER(5,2), g INTEGER, "
            "f BINARY_DOUBLE, e FLOAT, x NUMBER(*,2))"
        )
        conn.execute("INSERT INTO n VALUES (1.23456789, 3, 2, 7, 3, 4, 2.5)")
        yield conn


@pytest.fixture
def mysql(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "m.duckdb", dialect="mysql") as conn:
        conn.execute("CREATE TABLE m (b1 BIT(1), b9 BIT(9), b64 BIT(64))")
        conn.execute("INSERT INTO m VALUES (1, 256, 1)")
        yield conn


def _typed(row: tuple[object, ...]) -> list[tuple[str, object]]:
    return [(type(value).__name__, value) for value in row]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # Declared types: NUMBER(p) -> int, NUMBER(p,s) -> float, FLOAT/BINARY_DOUBLE -> float.
        ("SELECT b, g, c, f, e FROM n", (3, 7, 2.0, 3.0, 4.0)),
        # NUMBER without precision: int when whole, else float; no rounding to 3 decimals.
        ("SELECT a, x FROM n", (1.23456789, 2.5)),
        # Computed values: int when whole, else float.
        ("SELECT 1, 1.5, 2.0, 7/7, 10/4, c * 2, c + 0.5 FROM n", (1, 1.5, 2, 1, 2.5, 4, 2.5)),
        ("SELECT COUNT(*), SUM(b), AVG(b), ROUND(2.5), TRUNC(2.7) FROM n", (1, 3, 3, 3, 2)),
        # CAST keeps the target type; MIN/MAX keep BINARY_DOUBLE but not NUMBER(p,s).
        ("SELECT CAST(2 AS NUMBER(5,2)), CAST(c AS NUMBER) FROM n", (2.0, 2)),
        ("SELECT MAX(c), MIN(f) FROM n", (2, 3.0)),
        # BINARY_DOUBLE makes computed values floats; FLOAT (a NUMBER subtype) does not.
        ("SELECT f + 1, e + 1, COALESCE(f, 0), NVL(c, 0) FROM n", (4.0, 5, 3.0, 2)),
        ("SELECT SUM(f), AVG(e), COUNT(f) FROM n", (3.0, 4, 1)),
        # Traced through a subquery and a CTE.
        ("SELECT c FROM (SELECT c FROM n)", (2.0,)),
        ("WITH w AS (SELECT c AS k FROM n) SELECT k FROM w", (2.0,)),
    ],
)
def test_oracle_number_types(oracle: Connection, sql: str, expected: tuple[object, ...]) -> None:
    assert _typed(oracle.execute(sql)[0]) == _typed(expected)


def test_oracle_number_keeps_large_and_precise_values(oracle: Connection) -> None:
    oracle.execute("CREATE TABLE big (v NUMBER)")
    oracle.execute("INSERT INTO big VALUES (1234567890123456789012345678)")
    oracle.execute("INSERT INTO big VALUES (0.0123456789)")
    assert oracle.execute("SELECT v FROM big ORDER BY v") == [
        (0.0123456789,),
        (1234567890123456789012345678,),
    ]


def test_postgres_keeps_decimal(tmp_path: Path) -> None:
    with connect(tmp_path / "p.duckdb", dialect="postgres") as conn:
        conn.execute("CREATE TABLE n (c NUMERIC(5,2))")
        conn.execute("INSERT INTO n VALUES (2)")
        assert _typed(conn.execute("SELECT c FROM n")[0]) == [("Decimal", Decimal("2.00"))]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT b1, b9, b64 FROM m", (b"\x01", b"\x01\x00", b"\x00" * 7 + b"\x01")),
        ("SELECT b1 + 0, b9 + 0 FROM m", (1, 256)),
        ("SELECT b9 FROM (SELECT b9 FROM m) s", (b"\x01\x00",)),
        ("SELECT MAX(b9) FROM m", (b"\x01\x00",)),
        ("SELECT b1 FROM m UNION ALL SELECT b1 FROM m", (b"\x01",)),
        ("SELECT b'101'", (b"\x05",)),
        ("SELECT COUNT(*) FROM m WHERE b1 = 1", (1,)),
    ],
)
def test_mysql_bit_types(mysql: Connection, sql: str, expected: tuple[object, ...]) -> None:
    assert _typed(mysql.execute(sql)[0]) == _typed(expected)


def test_mysql_bit_rejects_values_wider_than_declared(mysql: Connection) -> None:
    with pytest.raises(IntegrityError):
        mysql.execute("INSERT INTO m VALUES (2, 0, 0)")


def test_mysql_bit_added_by_alter_table(mysql: Connection) -> None:
    mysql.execute("ALTER TABLE m ADD COLUMN b12 BIT(12)")
    mysql.execute("UPDATE m SET b12 = 5")
    assert mysql.execute("SELECT b12 FROM m") == [(b"\x00\x05",)]


def test_mysql_bit_width_survives_rollback_of_other_work(mysql: Connection) -> None:
    mysql.commit()
    mysql.execute("INSERT INTO m VALUES (0, 0, 0)")
    mysql.rollback()
    assert mysql.execute("SELECT b9 FROM m") == [(b"\x01\x00",)]
