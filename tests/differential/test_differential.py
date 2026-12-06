"""Run each case on polyquack and on the real engine, then compare the results."""

import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polyquack import connect
from tests.differential.cases import CASES as BASE_CASES
from tests.differential.cases import ENGINES, SETUP, Case
from tests.differential.coverage_cases import COVERAGE_CASES

CASES: tuple[Case, ...] = BASE_CASES + COVERAGE_CASES

pytestmark = pytest.mark.differential

CASE_BY_NAME: dict[str, Case] = {case.name: case for case in CASES}

DROP_TABLE: dict[str, str] = {
    "postgres": "DROP TABLE IF EXISTS t",
    "mysql": "DROP TABLE IF EXISTS t",
    "oracle": "BEGIN EXECUTE IMMEDIATE 'DROP TABLE t'; EXCEPTION WHEN OTHERS THEN NULL; END;",
    "tsql": "IF OBJECT_ID('t', 'U') IS NOT NULL DROP TABLE t",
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


def _run_native(
    conn: Any, engine: str, query: str, before: tuple[str, ...]
) -> list[tuple[object, ...]]:
    cursor = conn.cursor()
    cursor.execute(DROP_TABLE[engine])
    for statement in SETUP + before:
        cursor.execute(statement)
    cursor.execute(query)
    rows: list[tuple[object, ...]] = [tuple(row) for row in cursor.fetchall()]
    cursor.close()
    return rows


def _run_devsql(
    db_file: Path, engine: str, query: str, before: tuple[str, ...]
) -> list[tuple[object, ...]]:
    with connect(db_file, dialect=engine) as conn:
        for statement in SETUP + before:
            conn.execute(statement)
        conn.commit()
        return [tuple(row) for row in conn.execute(query)]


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
    expected = compare(_run_native(native_conn, engine, query, before))
    actual = compare(_run_devsql(tmp_path / "devsql.db", engine, query, before))
    assert actual == expected


def test_every_engine_has_a_setup_path() -> None:
    """Keeps the engine list and the DROP table map in step (runs without Docker)."""
    assert set(DROP_TABLE) == set(ENGINES)
