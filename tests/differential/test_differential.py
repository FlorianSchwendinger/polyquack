"""Run each case on polyquack and on the real engine, then compare the results."""

import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polyquack import connect
from tests.differential.app_cases import APP_CASES
from tests.differential.cases import CASES as BASE_CASES
from tests.differential.cases import ENGINES, SETUP, SETUP_BY_ENGINE, Case
from tests.differential.coverage_cases import COVERAGE_CASES
from tests.differential.db2_cases import DB2_CASES
from tests.differential.schema_cases import SCHEMA_CASES

CASES: tuple[Case, ...] = BASE_CASES + COVERAGE_CASES + APP_CASES + SCHEMA_CASES + DB2_CASES

pytestmark = pytest.mark.differential

CASE_BY_NAME: dict[str, Case] = {case.name: case for case in CASES}

# Run on the real engine before each case: drop what earlier cases left (tables tc and t,
# DB2's table ty, the sequence s). polyquack starts from a new file each time.
DROP_TABLE: dict[str, str] = {
    "postgres": "DROP TABLE IF EXISTS tc; DROP TABLE IF EXISTS t; DROP SEQUENCE IF EXISTS s",
    "mysql": "DROP TABLE IF EXISTS tc, t",
    "oracle": (
        "BEGIN "
        "BEGIN EXECUTE IMMEDIATE 'DROP TABLE tc'; EXCEPTION WHEN OTHERS THEN NULL; END; "
        "BEGIN EXECUTE IMMEDIATE 'DROP TABLE t'; EXCEPTION WHEN OTHERS THEN NULL; END; "
        "BEGIN EXECUTE IMMEDIATE 'DROP SEQUENCE s'; EXCEPTION WHEN OTHERS THEN NULL; END; "
        "END;"
    ),
    "tsql": (
        "IF OBJECT_ID('tc', 'U') IS NOT NULL DROP TABLE tc; "
        "IF OBJECT_ID('t', 'U') IS NOT NULL DROP TABLE t; DROP SEQUENCE IF EXISTS s"
    ),
    "db2": (
        "BEGIN DECLARE CONTINUE HANDLER FOR SQLSTATE '42704' BEGIN END; "
        "EXECUTE IMMEDIATE 'DROP TABLE tc'; EXECUTE IMMEDIATE 'DROP TABLE t'; "
        "EXECUTE IMMEDIATE 'DROP TABLE ty'; EXECUTE IMMEDIATE 'DROP SEQUENCE s'; END"
    ),
}


def _params() -> list[Any]:
    params: list[Any] = []
    for case in CASES:
        for engine in case.queries:
            marks = []
            if engine in case.known:
                # Strict: if the engine starts to match, this xfail fails and must be removed.
                marks.append(pytest.mark.xfail(strict=True, reason=case.known[engine]))
            params.append(pytest.param(engine, case.name, marks=marks, id=f"{engine}-{case.name}"))
    return params


def _normalize(value: object) -> object:
    """Make values from different drivers comparable, keeping booleans distinct from integers."""
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else round(float(value), 6)
    if isinstance(value, float):
        return int(value) if value.is_integer() else round(value, 6)
    return value


def _normalize_rows(rows: list[tuple[object, ...]]) -> list[tuple[object, ...]]:
    return [tuple(_normalize(value) for value in row) for row in rows]


def _typed_rows(rows: list[tuple[object, ...]]) -> list[tuple[object, ...]]:
    """Pair each value with its type name, so that 2, 2.0 and Decimal('2') differ."""
    return [tuple((type(value).__name__, value) for value in row) for row in rows]


Result = tuple[list[tuple[object, ...]], list[str]]


def _run_native(conn: Any, engine: str, query: str, before: tuple[str, ...]) -> Result:
    cursor = conn.cursor()
    cursor.execute(DROP_TABLE[engine])
    for statement in SETUP_BY_ENGINE.get(engine, SETUP) + before:
        cursor.execute(statement)
    cursor.execute(query)
    rows: list[tuple[object, ...]] = [tuple(row) for row in cursor.fetchall()]
    names = [str(column[0]) for column in cursor.description or ()]
    cursor.close()
    return rows, names


def _run_devsql(db_file: Path, engine: str, query: str, before: tuple[str, ...]) -> Result:
    with connect(db_file, dialect=engine) as conn:
        for statement in SETUP_BY_ENGINE.get(engine, SETUP) + before:
            conn.execute(statement)
        conn.commit()
        cursor = conn.cursor()
        cursor.execute(query)
        rows = [tuple(row) for row in cursor.fetchall()]
        names = [column[0] for column in cursor.description or ()]
        return rows, names


@pytest.mark.parametrize(("engine", "case_name"), _params())
def test_matches_real_engine(
    engine: str,
    case_name: str,
    native_conn: Any,
    tmp_path: Path,
) -> None:
    case = CASE_BY_NAME[case_name]
    query = case.queries[engine]
    compare = (
        _typed_rows
        if case.exact_types or os.environ.get("POLYQUACK_DIFF_EXACT") == "1"
        else _normalize_rows
    )
    before = case.before.get(engine, ())
    expected, expected_names = _run_native(native_conn, engine, query, before)
    actual, actual_names = _run_devsql(tmp_path / "devsql.db", engine, query, before)
    assert compare(actual) == compare(expected)
    assert _names_match(engine, actual_names, expected_names), (actual_names, expected_names)


def _names_match(engine: str, actual: list[str], expected: list[str]) -> bool:
    """
    Compare column names; for T-SQL an empty name also matches.

    SQL Server leaves an unaliased expression's name empty, and polyquack follows it.
    Babelfish names it after its function, as PostgreSQL does (`count`, `coalesce`).
    """
    if len(actual) != len(expected):
        return False
    return all(
        a == e or (engine == "tsql" and a == "") for a, e in zip(actual, expected, strict=True)
    )


def test_every_engine_has_a_setup_path() -> None:
    """Keeps the engine list and the DROP table map in step (runs without Docker)."""
    assert set(DROP_TABLE) == set(ENGINES)
