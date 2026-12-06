"""DB2 LUW: the polyquack parser (`dialects.DB2`) and its DuckDB rewrites."""

from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import polyquack
from polyquack import Connection, TranslationError, connect


@pytest.fixture
def db2(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "db2.duckdb", dialect="db2", autocommit=True) as connection:
        connection.execute("CREATE TABLE t (id INTEGER NOT NULL, d DATE, n INTEGER)")
        connection.execute("INSERT INTO t VALUES (1, '2026-01-31', 7), (2, NULL, 2)")
        yield connection


def test_special_registers(db2: Connection) -> None:
    rows = db2.execute(
        "SELECT CURRENT DATE, typeof(CURRENT TIMESTAMP), typeof(CURRENT TIME), "
        "typeof(CURRENT_TIMESTAMP) FROM SYSIBM.SYSDUMMY1"
    )
    # DB2's CURRENT TIMESTAMP and CURRENT TIME are local, without a time zone.
    assert rows[0][1:] == ("TIMESTAMP", "TIME", "TIMESTAMP")
    assert isinstance(rows[0][0], date)


def test_unknown_special_register_raises(db2: Connection) -> None:
    # Without the check, sqlglot reads it as column CURRENT with alias SERVER.
    with pytest.raises(TranslationError, match="special register"):
        db2.execute("SELECT CURRENT SERVER FROM SYSIBM.SYSDUMMY1")


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("d + 1 MONTH", date(2026, 2, 28)),
        ("d + n DAYS", date(2026, 2, 7)),
        ("d - 1 MONTH + 2 DAYS", date(2026, 1, 2)),
        ("3 DAYS + d", date(2026, 2, 3)),
        ("d + (n - 5) YEARS", date(2028, 1, 31)),
    ],
)
def test_labeled_durations_keep_dates(db2: Connection, expression: str, expected: date) -> None:
    sql = f"SELECT {expression} FROM t WHERE id = 1"  # noqa: S608 - test parameters
    assert db2.execute(sql) == [(expected,)]


def test_duration_word_without_arithmetic_is_an_alias(db2: Connection) -> None:
    assert db2.execute("SELECT n days FROM t WHERE id = 1") == [(7,)]


def test_avg_of_integers_is_an_integer(db2: Connection) -> None:
    assert db2.execute("SELECT AVG(n) FROM t") == [(4,)]  # (7 + 2) / 2, truncated


def test_integer_division_truncates(db2: Connection) -> None:
    assert db2.execute("SELECT n / 2, 7 / 2, -7 / 2 FROM t WHERE id = 1") == [(3, 3, -3)]


def test_values_statement(db2: Connection) -> None:
    assert db2.execute("VALUES 1, 2") == [(1,), (2,)]
    assert db2.execute("VALUES (1, 'a'), (2, 'b')") == [(1, "a"), (2, "b")]


def test_trailing_statement_options_are_ignored(db2: Connection) -> None:
    sql = (
        "SELECT id FROM t ORDER BY id FETCH FIRST 1 ROW ONLY FOR READ ONLY "
        "OPTIMIZE FOR 1 ROW WITH RS USE AND KEEP SHARE LOCKS"
    )
    assert db2.execute(sql) == [(1,)]
    assert db2.execute("SELECT id FROM t WHERE id = 2 WITH UR") == [(2,)]


def test_nulls_sort_high(db2: Connection) -> None:
    assert db2.execute("SELECT id FROM t ORDER BY d") == [(1,), (2,)]
    assert db2.execute("SELECT id FROM t ORDER BY d DESC") == [(2,), (1,)]


def test_types_keep_their_range(db2: Connection) -> None:
    db2.execute(
        "CREATE TABLE ty (a DECIMAL, b FLOAT, c FLOAT(10), e DECFLOAT, f CHAR(2) FOR BIT DATA, "
        "g VARCHAR(4) FOR BIT DATA, h GRAPHIC(3), i VARGRAPHIC(3), j VARCHAR(3) FOR SBCS DATA)"
    )
    rows = db2.execute(
        "SELECT data_type FROM duckdb_columns() WHERE table_name = 'TY' ORDER BY column_index"
    )
    assert [row[0] for row in rows] == [
        "DECIMAL(5,0)",
        "DOUBLE",
        "FLOAT",
        "DECIMAL(38,10)",
        "BLOB",
        "BLOB",
        "VARCHAR",
        "VARCHAR",
        "VARCHAR",
    ]


def test_final_table_of_insert(db2: Connection) -> None:
    sql = "SELECT f.id, n FROM FINAL TABLE (INSERT INTO t (id, n) VALUES (3, 30)) AS f"
    assert db2.execute(sql) == [(3, 30)]
    assert db2.execute("SELECT n FROM t WHERE id = 3") == [(30,)]


def test_final_table_of_update_and_old_table_of_delete(db2: Connection) -> None:
    assert db2.execute("SELECT n FROM FINAL TABLE (UPDATE t SET n = n + 1 WHERE id = 2)") == [(3,)]
    assert db2.execute("SELECT id FROM OLD TABLE (DELETE FROM t WHERE id = 2)") == [(2,)]
    assert db2.execute("SELECT id FROM t") == [(1,)]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM OLD TABLE (UPDATE t SET n = 1)",  # RETURNING has only new values
        "SELECT * FROM FINAL TABLE (DELETE FROM t)",  # not valid DB2 either
        "SELECT COUNT(*) FROM FINAL TABLE (INSERT INTO t (id) VALUES (9))",
        "SELECT id FROM FINAL TABLE (INSERT INTO t (id) VALUES (9)) WHERE id > 1",
        "SELECT x.id FROM t x JOIN FINAL TABLE (INSERT INTO t (id) VALUES (9)) f ON x.id = f.id",
    ],
)
def test_unsupported_data_change_tables_raise(db2: Connection, sql: str) -> None:
    with pytest.raises(TranslationError):
        db2.execute(sql)
    assert db2.execute("SELECT COUNT(*) FROM t") == [(2,)]


def test_binds(db2: Connection) -> None:
    assert db2.execute("SELECT n FROM t WHERE id = ?", [2]) == [(2,)]
    assert db2.execute("SELECT n FROM t WHERE id = :id", {"id": 1}) == [(7,)]


def test_decimal_default_is_five_digits(db2: Connection) -> None:
    db2.execute("CREATE TABLE money (amount DECIMAL)")
    db2.execute("INSERT INTO money VALUES (12345)")
    assert db2.execute("SELECT amount FROM money") == [(Decimal("12345"),)]


# Step 2: semantics. Expected values were measured on Db2 Community Edition 12.


def test_casts_truncate(db2: Connection) -> None:
    rows = db2.execute(
        "SELECT CAST(2.7 AS INT), CAST(-2.7 AS INT), INTEGER(2.7), CAST(1.5 AS DECIMAL), "
        "CAST(-1.25 AS DECIMAL(3,1)) FROM SYSIBM.SYSDUMMY1"
    )
    assert rows == [(2, -2, 2, Decimal("1"), Decimal("-1.2"))]


def test_char_columns_are_padded_and_compared_without_trailing_blanks(db2: Connection) -> None:
    db2.execute("CREATE TABLE codes (c CHAR(4), v VARCHAR(4))")
    db2.execute("INSERT INTO codes VALUES ('ab', 'ab')")
    db2.execute("INSERT INTO codes (v, c) SELECT 'cd', 'cd' FROM SYSIBM.SYSDUMMY1")
    db2.execute("UPDATE codes SET c = 'ef' WHERE v = 'cd'")
    assert db2.execute("SELECT c, LENGTH(c), v FROM codes ORDER BY v") == [
        ("ab  ", 4, "ab"),
        ("ef  ", 4, "cd"),
    ]
    assert db2.execute("SELECT v FROM codes WHERE c = 'ab'") == [("ab",)]
    assert db2.execute("SELECT v FROM codes WHERE c = ?", ["ef "]) == [("cd",)]
    assert db2.execute("SELECT COUNT(*) FROM codes WHERE c IN (SELECT c FROM codes)") == [(2,)]


def test_too_long_char_value_raises(db2: Connection) -> None:
    db2.execute("CREATE TABLE codes (c CHAR(2))")
    db2.execute("INSERT INTO codes VALUES ('ab   ')")  # trailing blanks may be cut
    with pytest.raises(polyquack.Error, match="too long"):
        db2.execute("INSERT INTO codes VALUES ('abc')")


def test_char_function(db2: Connection) -> None:
    rows = db2.execute(
        "SELECT CHAR(12), CHAR(d), CHAR(TIMESTAMP '2026-01-31 10:20:30.5'), "
        "CHAR(CAST(12.5 AS DECIMAL(7,2))) FROM t WHERE id = 1"
    )
    assert rows == [("12         ", "2026-01-31", "2026-01-31-10.20.30.500000", "12.50    ")]
    with pytest.raises(TranslationError, match="CHAR"):
        db2.execute("SELECT CHAR(CAST(1 AS DOUBLE)) FROM t")


def test_date_and_timestamp_durations(db2: Connection) -> None:
    rows = db2.execute(
        "SELECT DATE '2026-03-01' - DATE '2026-01-31', d - DATE '2025-12-25', "
        "TIMESTAMP '2026-01-31 10:20:30.5' - TIMESTAMP '2026-01-30 09:00:00' FROM t WHERE id = 1"
    )
    assert rows == [(Decimal("101"), Decimal("106"), Decimal("1012030.5"))]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("DAYS(DATE '2026-01-31')", 739647),
        ("MICROSECOND(TIMESTAMP '2026-01-31 10:20:30.123456')", 123456),
        ("TRANSLATE('abc', 'xy', 'ab')", "xyc"),
        ("TRANSLATE('aB')", "AB"),
        ("POSSTR('abcb', 'b')", 2),
        ("VALUE(NULL, 'x')", "x"),
        ("STRIP('  a  ')", "a"),
        ("GREATEST(1, NULL)", None),
        ("ADD_MONTHS(d, 1)", date(2026, 2, 28)),
        ("VARCHAR_FORMAT(d, 'DD.MM.YYYY')", "31.01.2026"),
        ("DECIMAL(2.567, 5, 2)", Decimal("2.56")),
    ],
)
def test_functions(db2: Connection, expression: str, expected: object) -> None:
    sql = f"SELECT {expression} FROM t WHERE id = 1"  # noqa: S608 - test parameters
    assert db2.execute(sql) == [(expected,)]
