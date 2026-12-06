"""
Differential cases for DB2 LUW, checked against Db2 Community Edition with ibm_db.

All DB2 code lives in `polyquack.db2`, and its cases here, so both can go together.
Cases run against `t` from `cases.SETUP_BY_ENGINE` and, with `TY`, a table of DB2 types.
"""

from tests.differential.cases import Case

DUMMY = "FROM SYSIBM.SYSDUMMY1"

# A table of DB2 types; `test_differential.DROP_TABLE` drops it before each case.
TY: tuple[str, ...] = (
    "CREATE TABLE ty (c CHAR(5), v VARCHAR(5), d DATE, ts TIMESTAMP, dec DECIMAL(7,2), "
    "sm SMALLINT, dbl DOUBLE, b CHAR(2) FOR BIT DATA)",
    "INSERT INTO ty VALUES ('ab', 'ab', '2026-01-31', '2026-01-31 10:20:30.123456', 12.5, "
    "3, 1.5, BX'0102')",
    "INSERT INTO ty (c, v) VALUES ('x  ', 'y  ')",
)


def _case(name: str, query: str, *, ty: bool = False, known: str | None = None) -> Case:
    return Case(
        name=f"db2_{name}",
        queries={"db2": query},
        exact_types=True,
        before={"db2": TY} if ty else {},
        known={"db2": known} if known else {},
    )


DB2_CASES: tuple[Case, ...] = (
    # Parser (step 1)
    _case("special_registers", f"SELECT CURRENT DATE = DATE(CURRENT TIMESTAMP) {DUMMY}"),
    _case("values_rows", "VALUES 1, 2"),
    _case("values_tuples", "VALUES (1, 'a'), (2, 'b')"),
    _case(
        "labeled_durations",
        "SELECT DATE '2026-01-31' + 1 MONTH, DATE '2026-03-31' - 1 MONTH, "
        f"DATE '2026-01-31' + 3 DAYS, 3 DAYS + DATE '2026-01-31' {DUMMY}",
    ),
    _case(
        "timestamp_durations",
        f"SELECT TIMESTAMP '2026-01-31 10:00:00' + 2 HOURS + 30 MINUTES {DUMMY}",
    ),
    _case("nulls_sort_high", "SELECT id FROM t ORDER BY name DESC"),
    _case("statement_options", "SELECT id FROM t ORDER BY id FETCH FIRST 2 ROWS ONLY WITH UR"),
    _case("offset_fetch", "SELECT id FROM t ORDER BY id DESC OFFSET 1 ROWS FETCH NEXT 1 ROWS ONLY"),
    _case(
        "final_table_insert",
        "SELECT id, n FROM FINAL TABLE (INSERT INTO t (id, name) VALUES (9, 'z')) AS f(id, n)",
    ),
    _case("old_table_delete", "SELECT id FROM OLD TABLE (DELETE FROM t WHERE id = 3)"),
    # Numbers
    _case("integer_division", f"SELECT 7 / 2, -7 / 2, 10 / -3, MOD(-7, 3) {DUMMY}"),
    _case(
        "casts_truncate",
        "SELECT CAST(2.7 AS INT), CAST(-2.7 AS INT), CAST(1.5 AS DECIMAL), "
        f"CAST(12345.678 AS DECIMAL(7,2)), CAST(-1.25 AS DECIMAL(3,1)), CAST(2.7E0 AS INT) {DUMMY}",
    ),
    _case(
        "cast_functions",
        "SELECT INTEGER(2.7), INT('12'), BIGINT('12'), SMALLINT(5), DECIMAL(2.567, 5, 2), "
        f"DOUBLE(1), VARCHAR(12) {DUMMY}",
    ),
    _case("avg_of_integers", "SELECT AVG(id), SUM(id), COUNT(*) FROM t"),
    _case("avg_of_decimals", "SELECT AVG(dec), AVG(sm), MAX(dec) FROM ty", ty=True),
    _case(
        "decimal_division",
        f"SELECT 7.0 / 2 {DUMMY}",
        known="DB2 decimal / integer is a DECIMAL; DuckDB's is a DOUBLE (polyquack: float)",
    ),
    # Text
    _case("char_columns_are_padded", "SELECT c, LENGTH(c), c || '|', v || '|' FROM ty", ty=True),
    _case("comparison_ignores_trailing_blanks", f"SELECT 'a' = 'a  ' {DUMMY}"),
    _case("where_ignores_trailing_blanks", "SELECT COUNT(*) FROM t WHERE name = 'bob  '"),
    _case("char_column_in_list", "SELECT v FROM ty WHERE c IN ('x', 'ab ') ORDER BY v", ty=True),
    _case(
        "char_function",
        "SELECT CHAR(12), CHAR('ab'), CHAR(d), CHAR(ts), CHAR(dec), CHAR(sm) FROM ty "
        "WHERE d IS NOT NULL",
        ty=True,
    ),
    _case(
        "string_functions",
        "SELECT VALUE(name, 'x'), POSSTR('abcb', 'b'), LOCATE('b', 'abcb', 3), "
        "STRIP('  a  '), TRANSLATE('abc', 'xy', 'ab'), TRANSLATE('aB') FROM t ORDER BY id",
    ),
    _case("greatest_with_null", f"SELECT GREATEST(1, 2, NULL), LEAST(1, 2) {DUMMY}"),
    # Dates
    _case(
        "date_functions",
        "SELECT DATE('2026-01-31'), TIMESTAMP('2026-01-31 10:00:00'), DAYS(d), "
        "MICROSECOND(ts), ADD_MONTHS(d, 1) FROM ty WHERE d IS NOT NULL",
        ty=True,
    ),
    _case(
        "date_durations",
        "SELECT DATE '2026-03-01' - DATE '2026-01-31', DATE '2026-03-31' - DATE '2026-02-28', "
        "DATE '2025-12-25' - DATE '2026-01-31', DATE '2024-03-01' - DATE '2023-02-28' "
        f"{DUMMY}",
    ),
    _case(
        "timestamp_durations_as_numbers",
        "SELECT TIMESTAMP '2026-03-01 00:00:00' - TIMESTAMP '2026-02-28 23:59:59.5', "
        f"TIMESTAMP '2026-01-01 00:00:00' - TIMESTAMP '2026-01-02 01:02:03' {DUMMY}",
    ),
    _case(
        "varchar_format",
        "SELECT VARCHAR_FORMAT(ts, 'YYYY-MM-DD HH24:MI:SS'), VARCHAR_FORMAT(d, 'DD.MM.YYYY'), "
        "TO_CHAR(ts, 'YYYY-MM-DD'), VARCHAR_FORMAT(dec, '9999.99') FROM ty WHERE d IS NOT NULL",
        ty=True,
    ),
    _case(
        "timestamp_format",
        "SELECT TIMESTAMP_FORMAT('2026-01-31 10:20', 'YYYY-MM-DD HH24:MI'), "
        f"TO_DATE('31.01.2026', 'DD.MM.YYYY') {DUMMY}",
    ),
    # Types
    _case("for_bit_data", "SELECT b, HEX(b) FROM ty WHERE b IS NOT NULL", ty=True),
)
