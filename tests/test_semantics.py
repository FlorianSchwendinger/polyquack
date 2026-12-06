"""Dialect rewrites that DuckDB needs; everything else is left to sqlglot."""

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from polyquack import TranslationError, connect


def test_oracle_from_dual(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        assert conn.execute("SELECT 'a' || 'b' FROM dual") == [("ab",)]


def test_tsql_plus_on_literal_concatenates(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        assert conn.execute("SELECT 'a' + 'b'") == [("ab",)]


def test_tsql_plus_on_text_column_concatenates(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE people (name VARCHAR(20), id INT)")
        conn.execute("INSERT INTO people (name, id) VALUES ('ann', 4)")
        assert conn.execute("SELECT name + '!' FROM people") == [("ann!",)]
        assert conn.execute("SELECT id + id FROM people") == [(8,)]


def test_tsql_datalength_text(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        assert conn.execute("SELECT DATALENGTH('abc')") == [(3,)]


def test_postgres_integer_division_truncates(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="postgres") as conn:
        conn.execute("CREATE TABLE n (id INT, x DOUBLE)")
        conn.execute("INSERT INTO n VALUES (7, 7.0)")
        assert conn.execute("SELECT 7 / 2") == [(3,)]
        assert conn.execute("SELECT -7 / 2") == [(-3,)]
        assert conn.execute("SELECT id / 2 FROM n") == [(3,)]
        assert conn.execute("SELECT x / 2 FROM n") == [(3.5,)]


def test_oracle_empty_string_is_null(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        assert conn.execute("SELECT CASE WHEN '' IS NULL THEN 'n' ELSE 'v' END FROM dual") == [
            ("n",)
        ]


def test_oracle_concat_ignores_null(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        assert conn.execute("SELECT 'a' || NULL FROM dual") == [("a",)]
        assert conn.execute("SELECT NULL || NULL FROM dual") == [(None,)]


def test_oracle_concat_treats_null_as_empty(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        assert conn.execute("SELECT CONCAT('a', NULL), CONCAT(NULL, NULL) FROM dual") == [
            ("a", None)
        ]


def test_oracle_greatest_least_return_null_for_any_null(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        sql = "SELECT GREATEST(1, NULL, 3), LEAST(2, NULL), GREATEST(1, 3) FROM dual"
        assert conn.execute(sql) == [(None, None, 3)]


def test_tsql_len_ignores_trailing_spaces(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        assert conn.execute("SELECT LEN('ab  '), LEN('  ab'), LEN(''), LEN(NULL)") == [
            (2, 4, 0, None)
        ]


def test_tsql_avg_of_integers_is_truncated(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE n (i INT, f FLOAT)")
        conn.execute("INSERT INTO n VALUES (1, 1), (2, 2), (-4, 0)")
        assert conn.execute("SELECT AVG(i) FROM n WHERE i > 0") == [(1,)]
        assert conn.execute("SELECT AVG(i) FROM n WHERE i < 2") == [(-1,)]
        assert conn.execute("SELECT AVG(f) FROM n WHERE i > 0") == [(1.5,)]


def test_oracle_rownum(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE rt (id NUMBER(5))")
        conn.execute("INSERT INTO rt VALUES (3)")
        conn.execute("INSERT INTO rt VALUES (1)")
        conn.execute("INSERT INTO rt VALUES (2)")
        # Results measured on Oracle 23 Free with the same table.
        assert conn.execute("SELECT ROWNUM, id FROM rt") == [(1, 3), (2, 1), (3, 2)]
        assert conn.execute("SELECT id FROM rt WHERE ROWNUM <= 2 ORDER BY id") == [(1,), (3,)]
        top = "SELECT id FROM (SELECT id FROM rt ORDER BY id DESC) WHERE ROWNUM < 3"
        assert conn.execute(top) == [(3,), (2,)]
        assert conn.execute("SELECT id FROM rt WHERE ROWNUM = 1") == [(3,)]
        assert conn.execute("SELECT id FROM rt WHERE ROWNUM > 1") == []
        assert conn.execute("SELECT id FROM rt WHERE ROWNUM = 2") == []
        assert conn.execute("SELECT id FROM rt WHERE id < 3 AND ROWNUM <= :n", [1]) == [(1,)]


def test_oracle_rownum_unsupported_forms_raise(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE rt (id NUMBER(5))")
        conn.execute("INSERT INTO rt VALUES (1), (2), (3)")
        assert conn.execute("SELECT COUNT(*) FROM rt WHERE ROWNUM <= 2") == [(2,)]
        assert conn.execute("SELECT COUNT(*) FROM rt r WHERE r.id > 1 AND ROWNUM = 1") == [(1,)]
        with pytest.raises(TranslationError, match="single table"):
            conn.execute("SELECT COUNT(*) FROM rt a JOIN rt b ON a.id = b.id WHERE ROWNUM <= 2")
        with pytest.raises(TranslationError, match="ROWNUM condition"):
            conn.execute("SELECT id FROM rt WHERE ROWNUM <= 2 OR id = 1")


def test_oracle_to_char(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE ev (d DATE, n NUMBER, s VARCHAR2(5))")
        conn.execute(
            "INSERT INTO ev VALUES (TO_DATE('2026-03-05 14:07:09', 'YYYY-MM-DD HH24:MI:SS'), "
            "1234.5, 'x')"
        )
        sql = (
            "SELECT TO_CHAR(d, 'YYYY-MM-DD HH24:MI:SS'), TO_CHAR(d, 'fmDay, Month DD'), "
            "TO_CHAR(d), TO_CHAR(n, '9,999.99'), TO_CHAR(n), TO_CHAR(0.5), TO_CHAR(s), "
            "TO_CHAR(NULL) FROM ev"
        )
        assert conn.execute(sql) == [
            (
                "2026-03-05 14:07:09",
                "Thursday, March 5",
                "05-MAR-26",
                " 1,234.50",
                "1234.5",
                ".5",
                "x",
                None,
            )
        ]
        with pytest.raises(TranslationError, match="not supported"):
            conn.execute("SELECT TO_CHAR(d, 'YYYY-ZZ') FROM ev")


def test_postgres_interval_with_spaced_sign(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="postgres") as conn:
        sql = "SELECT CAST(DATE '2026-02-10' + INTERVAL '1 month - 1 day' AS DATE)"
        assert conn.execute(sql) == [(date(2026, 3, 9),)]


def test_postgres_extract_is_numeric_and_date_part_float(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="postgres") as conn:
        row = conn.execute(
            "SELECT EXTRACT(YEAR FROM DATE '2026-03-04'), "
            "EXTRACT(SECOND FROM TIMESTAMP '2026-03-15 10:20:30.25'), "
            "DATE_PART('second', TIMESTAMP '2026-03-15 10:20:30.25')"
        )[0]
        assert row == (Decimal("2026"), Decimal("30.25"), 30.25)
        assert [type(value) for value in row] == [Decimal, Decimal, float]


def test_mysql_date_add_keeps_date_and_timestamp_is_naive(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="mysql") as conn:
        row = conn.execute(
            "SELECT DATE_ADD(DATE '2026-03-15', INTERVAL 1 DAY), "
            "DATE '2026-01-31' + INTERVAL 1 MONTH, "
            "DATE_ADD(DATE '2026-03-15', INTERVAL 2 HOUR), TIMESTAMP '2026-03-15 10:20:30'"
        )[0]
        assert row == (
            date(2026, 3, 16),
            date(2026, 2, 28),
            datetime(2026, 3, 15, 2, 0),
            datetime(2026, 3, 15, 10, 20, 30),
        )
        assert type(row[0]) is date
        assert row[3].tzinfo is None


def test_tsql_dateadd_keeps_date(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        row = conn.execute("SELECT DATEADD(month, 1, CAST('2026-01-31' AS DATE))")[0]
        assert row == (date(2026, 2, 28),)
        assert type(row[0]) is date


def test_mysql_limit_rollup_length(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="mysql") as conn:
        conn.execute("CREATE TABLE t (id INT, name VARCHAR(10))")
        conn.execute("INSERT INTO t VALUES (1, 'héllo'), (2, 'b'), (3, 'b')")
        assert conn.execute("SELECT id FROM t ORDER BY id LIMIT 18446744073709551615 OFFSET 1") == [
            (2,),
            (3,),
        ]
        assert conn.execute("SELECT id FROM t ORDER BY id LIMIT 2, 18446744073709551615") == [(3,)]
        rollup = (
            "SELECT name, COUNT(*) FROM t GROUP BY name WITH ROLLUP ORDER BY GROUPING(name), name"
        )
        assert conn.execute(rollup) == [("b", 2), ("héllo", 1), (None, 3)]
        lengths = "SELECT LENGTH(name), CHAR_LENGTH(name) FROM t WHERE id = 1"
        assert conn.execute(lengths) == [(6, 5)]


def test_mysql_decimal_results(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="mysql") as conn:
        conn.execute("CREATE TABLE n (i INT, p DECIMAL(5,2), f DOUBLE)")
        conn.execute("INSERT INTO n VALUES (1, 1.50, 1), (2, 2.25, 2)")
        row = conn.execute("SELECT 7 / 2, SUM(i), AVG(i), SUM(p), SUM(f), 7.0 / 2 FROM n")[0]
        half, three = Decimal("3.5"), Decimal(3)
        expected = (half, three, Decimal("1.5"), Decimal("3.75"), 3.0, half)
        assert row == expected
        assert [type(value) for value in row] == [type(value) for value in expected]
        assert str(row[0]) == "3.5000"


def test_tsql_datalength_counts_utf8_bytes(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        sql = r"SELECT DATALENGTH('héllo'), DATALENGTH('a\x41b'), DATALENGTH(NULL)"
        assert conn.execute(sql) == [(6, 6, None)]


def test_tsql_output_clause(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE t (id INT, name VARCHAR(10))")
        assert conn.execute("INSERT INTO t (id, name) OUTPUT inserted.id VALUES (1, 'a')") == [(1,)]
        assert conn.execute("UPDATE t SET name = 'z' OUTPUT inserted.name WHERE id = 1") == [("z",)]
        delete = "DELETE FROM t OUTPUT deleted.id, deleted.name WHERE id = 1"
        assert conn.execute(delete) == [(1, "z")]
        with pytest.raises(TranslationError, match="deleted"):
            conn.execute("UPDATE t SET name = 'y' OUTPUT deleted.name WHERE id = 1")


def test_catalog_is_refreshed_after_ddl_in_the_same_call(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="postgres") as conn:
        sql = "CREATE TABLE d (a INT, b INT); INSERT INTO d VALUES (7, 2); SELECT a / b FROM d"
        assert conn.execute(sql) == [(3,)]
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        sql = "CREATE TABLE n (c NUMBER(5,2)); INSERT INTO n VALUES (:v); SELECT c FROM n"
        assert conn.execute(sql, {"v": 2}) == [(2.0,)]


def test_postgres_avg_of_integers_is_exact_numeric(tmp_path: Path) -> None:
    with connect(tmp_path / "s.duckdb", dialect="postgres") as conn:
        conn.execute("CREATE TABLE n (i INT)")
        conn.execute("INSERT INTO n VALUES (1), (2), (-4)")
        assert conn.execute("SELECT AVG(i) FROM n WHERE i > 0") == [(Decimal("1.5"),)]
        third = conn.execute("SELECT AVG(i) FROM n WHERE i IN (1, 1, -4) OR i = 2")[0][0]
        assert third == Decimal("-0.33333333333333333333")
        assert conn.execute("SELECT AVG(i) FROM n WHERE i > 9") == [(None,)]


def test_tsql_casts_to_integers_truncate(tmp_path: Path) -> None:
    # Checked on Babelfish: SQL Server truncates to an integer, but rounds to a decimal.
    with connect(tmp_path / "s.duckdb", dialect="tsql") as conn:
        rows = conn.execute(
            "SELECT CAST(2.7 AS INT), CAST(-2.7 AS INT), CONVERT(INT, 2.7E0), "
            "CAST(1.25 AS DECIMAL(3,1))"
        )
    assert rows == [(2, -2, 2, Decimal("1.3"))]
