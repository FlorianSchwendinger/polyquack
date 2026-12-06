"""Date and time semantics per dialect."""

import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from polyquack import Connection, connect


@pytest.fixture
def oracle(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE ev (id NUMBER(5), d DATE, t TIMESTAMP)")
        conn.execute(
            "INSERT INTO ev VALUES (1, TO_DATE('2026-01-31 10:20:30', 'YYYY-MM-DD HH24:MI:SS'), "
            "TIMESTAMP '2026-03-15 10:20:30')"
        )
        yield conn


def test_oracle_date_column_keeps_time_of_day(oracle: Connection) -> None:
    assert oracle.execute("SELECT d FROM ev") == [(datetime(2026, 1, 31, 10, 20, 30),)]


def test_oracle_date_literals_and_to_date_are_datetimes(oracle: Connection) -> None:
    assert oracle.execute(
        "SELECT DATE '2026-03-15', TO_DATE('05/03/2026', 'DD/MM/YYYY'), "
        "CAST('2026-01-01' AS DATE) FROM dual"
    ) == [(datetime(2026, 3, 15), datetime(2026, 3, 5), datetime(2026, 1, 1))]


def test_oracle_timestamp_literal_without_fraction(oracle: Connection) -> None:
    assert oracle.execute(
        "SELECT TIMESTAMP '2026-03-15 10:20:30', TIMESTAMP '2026-03-15 10:20:30.25' FROM dual"
    ) == [(datetime(2026, 3, 15, 10, 20, 30), datetime(2026, 3, 15, 10, 20, 30, 250000))]


def test_oracle_date_arithmetic_counts_days(oracle: Connection) -> None:
    row = oracle.execute(
        "SELECT d + 1, 1 + d, d - 0.5, DATE '2026-03-15' - DATE '2026-03-01', "
        "d - DATE '2026-01-31' FROM ev"
    )[0]
    assert row == (
        datetime(2026, 2, 1, 10, 20, 30),
        datetime(2026, 2, 1, 10, 20, 30),
        datetime(2026, 1, 30, 22, 20, 30),
        14,
        (10 * 3600 + 20 * 60 + 30) / 86400,
    )


def test_oracle_timestamp_minus_timestamp_is_an_interval(oracle: Connection) -> None:
    assert oracle.execute("SELECT t - TIMESTAMP '2026-03-15 10:00:00' FROM ev") == [
        (timedelta(minutes=20, seconds=30),)
    ]


def test_oracle_date_functions_keep_time_of_day(oracle: Connection) -> None:
    row = oracle.execute("SELECT TRUNC(d), LAST_DAY(d), ADD_MONTHS(d, 1), TRUNC(2.7) FROM ev")[0]
    assert row == (
        datetime(2026, 1, 31),
        datetime(2026, 1, 31, 10, 20, 30),
        datetime(2026, 2, 28, 10, 20, 30),
        2,
    )


def test_oracle_add_months_from_month_end_goes_to_month_end(oracle: Connection) -> None:
    assert oracle.execute(
        "SELECT ADD_MONTHS(DATE '2026-02-28', 1), ADD_MONTHS(DATE '2026-02-27', 1) FROM dual"
    ) == [(datetime(2026, 3, 31), datetime(2026, 3, 27))]


def test_oracle_date_comparison_and_binds(oracle: Connection) -> None:
    assert oracle.execute(
        "SELECT id FROM ev WHERE d > :since", {"since": datetime(2026, 1, 31, 10, 0)}
    ) == [(1,)]
    assert oracle.execute("SELECT id FROM ev WHERE d >= DATE '2026-01-31'") == [(1,)]


def test_oracle_current_time_functions_are_local_and_naive(oracle: Connection) -> None:
    before = datetime.now().replace(microsecond=0)
    row = oracle.execute(
        "SELECT SYSDATE, CURRENT_DATE, SYSTIMESTAMP, CURRENT_TIMESTAMP, LOCALTIMESTAMP FROM dual"
    )[0]
    after = datetime.now()
    for value in row:
        assert isinstance(value, datetime)
        assert value.tzinfo is None
        assert before <= value <= after
    assert row[0].microsecond == 0
    assert row[1].microsecond == 0
    assert oracle.execute("SELECT SYSDATE - SYSDATE, TRUNC(SYSDATE) FROM dual")[0][0] == 0


@pytest.mark.parametrize(
    ("dialect", "sql"),
    [
        ("oracle", "SELECT SYSTIMESTAMP FROM dual"),
        ("tsql", "SELECT SYSDATETIME()"),
        ("mysql", "SELECT NOW(6)"),
        ("db2", "SELECT CURRENT TIMESTAMP FROM SYSIBM.SYSDUMMY1"),
    ],
)
def test_current_time_is_per_statement(tmp_path: Path, dialect: str, sql: str) -> None:
    # One transaction (no autocommit): the real databases give each statement its time.
    with connect(tmp_path / "now.duckdb", dialect=dialect) as conn:
        first = conn.execute(sql)[0][0]
        time.sleep(0.01)
        second = conn.execute(sql)[0][0]
    assert first.tzinfo is None
    assert second > first


def test_postgres_current_time_is_per_transaction(tmp_path: Path) -> None:
    # PostgreSQL's now() is the start of the transaction, as DuckDB's is.
    with connect(tmp_path / "now.duckdb", dialect="postgres") as conn:
        first = conn.execute("SELECT now()")[0][0]
        time.sleep(0.01)
        assert conn.execute("SELECT now()")[0][0] == first


def test_current_time_is_the_same_in_every_row(tmp_path: Path) -> None:
    with connect(tmp_path / "now.duckdb", dialect="tsql") as conn:
        rows = conn.execute("SELECT COUNT(DISTINCT SYSDATETIME()) FROM range(100000)")
    assert rows == [(1,)]


def test_utc_time_functions(tmp_path: Path) -> None:
    with connect(tmp_path / "now.duckdb", dialect="tsql") as conn:
        local, utc = conn.execute("SELECT SYSDATETIME(), GETUTCDATE()")[0]
    offset = datetime.now().astimezone().utcoffset()
    assert offset is not None
    assert local - utc == offset


def test_ddl_defaults_keep_duckdb_functions(tmp_path: Path) -> None:
    # A DEFAULT that called a polyquack function would need polyquack to open the file.
    with connect(tmp_path / "now.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE ev (id INT, created DATETIME DEFAULT GETDATE())")
        conn.commit()
    with duckdb.connect(str(tmp_path / "now.duckdb")) as raw:
        raw.execute("INSERT INTO ev (id) VALUES (1)")
        assert raw.execute("SELECT COUNT(created) FROM ev").fetchall() == [(1,)]
