"""Differential cases by area: dates, strings, NULL handling, pagination, GROUP BY, INSERT.

Each query is written the way an application for that database would write it. All run
against the shared table `t` from `cases.SETUP`: (1, 'alice'), (2, 'bob'), (3, NULL).
"""

from tests.differential.cases import Case

# Known differences, by issue number in ISSUES.md.
REASON: dict[int, str] = {}

INSERT_SELECT = "INSERT INTO t (id, name) SELECT id + 10, UPPER(name) FROM t WHERE id < 3"

DATE_CASES: tuple[Case, ...] = (
    Case(
        name="date_plus_day",
        queries={
            "postgres": "SELECT DATE '2026-03-15' + 1",
            "mysql": "SELECT DATE_ADD(DATE '2026-03-15', INTERVAL 1 DAY)",
            "oracle": "SELECT DATE '2026-03-15' + 1 FROM dual",
            "tsql": "SELECT DATEADD(day, 1, CAST('2026-03-15' AS DATE))",
        },
    ),
    Case(
        name="date_diff_days",
        queries={
            "postgres": "SELECT DATE '2026-03-15' - DATE '2026-03-01'",
            "mysql": "SELECT DATEDIFF('2026-03-15', '2026-03-01')",
            "oracle": "SELECT DATE '2026-03-15' - DATE '2026-03-01' FROM dual",
            "tsql": "SELECT DATEDIFF(day, '2026-03-01', '2026-03-15')",
        },
    ),
    Case(
        name="add_month_at_month_end",
        queries={
            "postgres": "SELECT DATE '2026-01-31' + INTERVAL '1 month'",
            "mysql": "SELECT DATE_ADD(DATE '2026-01-31', INTERVAL 1 MONTH)",
            "oracle": "SELECT ADD_MONTHS(DATE '2026-01-31', 1) FROM dual",
            "tsql": "SELECT DATEADD(month, 1, CAST('2026-01-31' AS DATE))",
        },
    ),
    Case(
        name="format_date",
        queries={
            "postgres": "SELECT TO_CHAR(DATE '2026-03-05', 'YYYY-MM-DD')",
            "mysql": "SELECT DATE_FORMAT(DATE '2026-03-05', '%Y-%m-%d')",
            "oracle": "SELECT TO_CHAR(DATE '2026-03-05', 'YYYY-MM-DD') FROM dual",
            "tsql": "SELECT CONVERT(VARCHAR(10), CAST('2026-03-05' AS DATE), 23)",
        },
    ),
    Case(
        name="parse_date",
        queries={
            "postgres": "SELECT TO_DATE('05/03/2026', 'DD/MM/YYYY')",
            "mysql": "SELECT STR_TO_DATE('05/03/2026', '%d/%m/%Y')",
            "oracle": "SELECT TO_DATE('05/03/2026', 'DD/MM/YYYY') FROM dual",
            "tsql": "SELECT CONVERT(DATE, '05/03/2026', 103)",
        },
    ),
    Case(
        name="truncate_to_month",
        queries={
            "postgres": "SELECT DATE_TRUNC('month', TIMESTAMP '2026-03-15 10:20:30')",
            "oracle": "SELECT TRUNC(TIMESTAMP '2026-03-15 10:20:30', 'MM') FROM dual",
            "tsql": "SELECT DATEFROMPARTS(2026, MONTH(CAST('2026-03-15' AS DATE)), 1)",
        },
    ),
    Case(
        name="date_parts",
        queries={
            "postgres": (
                "SELECT EXTRACT(MONTH FROM TIMESTAMP '2026-03-15 10:20:30'), "
                "EXTRACT(HOUR FROM TIMESTAMP '2026-03-15 10:20:30')"
            ),
            "mysql": (
                "SELECT MONTH(TIMESTAMP '2026-03-15 10:20:30'), "
                "HOUR(TIMESTAMP '2026-03-15 10:20:30')"
            ),
            "oracle": (
                "SELECT EXTRACT(MONTH FROM TIMESTAMP '2026-03-15 10:20:30'), "
                "EXTRACT(HOUR FROM TIMESTAMP '2026-03-15 10:20:30') FROM dual"
            ),
            "tsql": (
                "SELECT DATEPART(month, CAST('2026-03-15 10:20:30' AS DATETIME2)), "
                "DATEPART(hour, CAST('2026-03-15 10:20:30' AS DATETIME2))"
            ),
        },
    ),
    Case(
        name="timestamp_plus_minutes",
        queries={
            "postgres": "SELECT TIMESTAMP '2026-03-15 10:20:30' + INTERVAL '90 minutes'",
            "mysql": "SELECT TIMESTAMP '2026-03-15 10:20:30' + INTERVAL 90 MINUTE",
            "oracle": "SELECT TIMESTAMP '2026-03-15 10:20:30' + INTERVAL '90' MINUTE FROM dual",
            "tsql": "SELECT DATEADD(minute, 90, CAST('2026-03-15 10:20:30' AS DATETIME2))",
        },
    ),
    Case(
        name="last_day_of_month",
        queries={
            "postgres": (
                "SELECT CAST(DATE_TRUNC('month', DATE '2026-02-10') "
                "+ INTERVAL '1 month - 1 day' AS DATE)"
            ),
            "mysql": "SELECT LAST_DAY(DATE '2026-02-10')",
            "oracle": "SELECT LAST_DAY(DATE '2026-02-10') FROM dual",
            "tsql": "SELECT EOMONTH(CAST('2026-02-10' AS DATE))",
        },
    ),
)

STRING_CASES: tuple[Case, ...] = (
    Case(
        name="upper_lower",
        queries={
            "postgres": "SELECT UPPER(name), LOWER('ABC') FROM t WHERE id = 1",
            "mysql": "SELECT UPPER(name), LOWER('ABC') FROM t WHERE id = 1",
            "oracle": "SELECT UPPER(name), LOWER('ABC') FROM t WHERE id = 1",
            "tsql": "SELECT UPPER(name), LOWER('ABC') FROM t WHERE id = 1",
        },
    ),
    Case(
        name="substring",
        queries={
            "postgres": "SELECT SUBSTRING(name FROM 2 FOR 3) FROM t WHERE id = 1",
            "mysql": "SELECT SUBSTRING(name, 2, 3) FROM t WHERE id = 1",
            "oracle": "SELECT SUBSTR(name, 2, 3) FROM t WHERE id = 1",
            "tsql": "SELECT SUBSTRING(name, 2, 3) FROM t WHERE id = 1",
        },
    ),
    Case(
        name="substring_negative_start",
        queries={
            "mysql": "SELECT SUBSTRING('alice', -3)",
            "oracle": "SELECT SUBSTR('alice', -3) FROM dual",
        },
    ),
    Case(
        name="character_length",
        queries={
            "postgres": "SELECT LENGTH(name), LENGTH('héllo') FROM t WHERE id = 1",
            "mysql": "SELECT CHAR_LENGTH(name), CHAR_LENGTH('héllo') FROM t WHERE id = 1",
            "oracle": "SELECT LENGTH(name), LENGTH('héllo') FROM t WHERE id = 1",
            "tsql": "SELECT LEN(name), LEN(N'héllo') FROM t WHERE id = 1",
        },
    ),
    Case(
        name="mysql_length_is_bytes",
        queries={"mysql": "SELECT LENGTH('héllo')"},
    ),
    Case(
        name="length_trailing_spaces",
        queries={
            "postgres": "SELECT LENGTH('ab  ')",
            "mysql": "SELECT CHAR_LENGTH('ab  ')",
            "oracle": "SELECT LENGTH('ab  ') FROM dual",
            "tsql": "SELECT LEN('ab  ')",
        },
    ),
    Case(
        name="find_position",
        queries={
            "postgres": "SELECT POSITION('li' IN name) FROM t WHERE id = 1",
            "mysql": "SELECT LOCATE('li', name) FROM t WHERE id = 1",
            "oracle": "SELECT INSTR(name, 'li') FROM t WHERE id = 1",
            "tsql": "SELECT CHARINDEX('li', name) FROM t WHERE id = 1",
        },
    ),
    Case(
        name="replace_and_trim",
        queries={
            "postgres": (
                "SELECT REPLACE(name, 'l', 'L'), TRIM('  x  '), LTRIM('  x'), RTRIM('x  ') "
                "FROM t WHERE id = 1"
            ),
            "mysql": (
                "SELECT REPLACE(name, 'l', 'L'), TRIM('  x  '), LTRIM('  x'), RTRIM('x  ') "
                "FROM t WHERE id = 1"
            ),
            "oracle": (
                "SELECT REPLACE(name, 'l', 'L'), TRIM('  x  '), LTRIM('  x'), RTRIM('x  ') "
                "FROM t WHERE id = 1"
            ),
            "tsql": (
                "SELECT REPLACE(name, 'l', 'L'), TRIM('  x  '), LTRIM('  x'), RTRIM('x  ') "
                "FROM t WHERE id = 1"
            ),
        },
    ),
    Case(
        name="pad",
        queries={
            "postgres": "SELECT LPAD('7', 3, '0'), RPAD('ab', 4, '*')",
            "mysql": "SELECT LPAD('7', 3, '0'), RPAD('ab', 4, '*')",
            "oracle": "SELECT LPAD('7', 3, '0'), RPAD('ab', 4, '*') FROM dual",
            "tsql": "SELECT RIGHT('000' + '7', 3), LEFT('ab' + '****', 4)",
        },
    ),
    Case(
        name="left_right",
        queries={
            "postgres": "SELECT LEFT(name, 2), RIGHT(name, 2) FROM t WHERE id = 1",
            "mysql": "SELECT LEFT(name, 2), RIGHT(name, 2) FROM t WHERE id = 1",
            "oracle": "SELECT SUBSTR(name, 1, 2), SUBSTR(name, -2) FROM t WHERE id = 1",
            "tsql": "SELECT LEFT(name, 2), RIGHT(name, 2) FROM t WHERE id = 1",
        },
    ),
    Case(
        name="concat_function_with_null",
        queries={
            "postgres": "SELECT CONCAT('a', NULL, 'b')",
            "mysql": "SELECT CONCAT('a', NULL, 'b')",
            "oracle": "SELECT CONCAT('a', NULL) FROM dual",
            "tsql": "SELECT CONCAT('a', NULL, 'b')",
        },
    ),
    Case(
        name="string_aggregate",
        queries={
            "postgres": "SELECT STRING_AGG(name, ',' ORDER BY name) FROM t",
            "mysql": "SELECT GROUP_CONCAT(name ORDER BY name SEPARATOR ',') FROM t",
            "oracle": "SELECT LISTAGG(name, ',') WITHIN GROUP (ORDER BY name) FROM t",
            "tsql": "SELECT STRING_AGG(name, ',') WITHIN GROUP (ORDER BY name) FROM t",
        },
    ),
    Case(
        name="like_wildcards",
        queries={
            "postgres": "SELECT name FROM t WHERE name LIKE '_o%' ORDER BY name",
            "mysql": "SELECT name FROM t WHERE name LIKE '_o%' ORDER BY name",
            "oracle": "SELECT name FROM t WHERE name LIKE '_o%' ORDER BY name",
            "tsql": "SELECT name FROM t WHERE name LIKE '_o%' ORDER BY name",
        },
    ),
)

NULL_CASES: tuple[Case, ...] = (
    Case(
        name="nullif_coalesce",
        queries={
            "postgres": "SELECT NULLIF(1, 1), COALESCE(NULL, NULL, 3)",
            "mysql": "SELECT NULLIF(1, 1), COALESCE(NULL, NULL, 3)",
            "oracle": "SELECT NULLIF(1, 1), COALESCE(NULL, NULL, 3) FROM dual",
            "tsql": "SELECT NULLIF(1, 1), COALESCE(NULL, NULL, 3)",
        },
    ),
    Case(
        name="null_replacement_functions",
        queries={
            "postgres": (
                "SELECT COALESCE(name, '-'), CASE WHEN name IS NULL THEN 'n' ELSE 'y' END "
                "FROM t ORDER BY id"
            ),
            "mysql": "SELECT IFNULL(name, '-'), IF(name IS NULL, 'n', 'y') FROM t ORDER BY id",
            "oracle": "SELECT NVL(name, '-'), NVL2(name, 'y', 'n') FROM t ORDER BY id",
            "tsql": "SELECT ISNULL(name, '-'), IIF(name IS NULL, 'n', 'y') FROM t ORDER BY id",
        },
    ),
    Case(
        name="greatest_least_with_null",
        queries={
            "postgres": "SELECT GREATEST(1, NULL, 3), LEAST(2, NULL)",
            "mysql": "SELECT GREATEST(1, NULL, 3), LEAST(2, NULL)",
            "oracle": "SELECT GREATEST(1, NULL, 3), LEAST(2, NULL) FROM dual",
        },
    ),
    Case(
        name="aggregates_over_null",
        queries={
            "postgres": "SELECT COUNT(*), COUNT(name), MAX(name), MIN(name) FROM t",
            "mysql": "SELECT COUNT(*), COUNT(name), MAX(name), MIN(name) FROM t",
            "oracle": "SELECT COUNT(*), COUNT(name), MAX(name), MIN(name) FROM t",
            "tsql": "SELECT COUNT(*), COUNT(name), MAX(name), MIN(name) FROM t",
        },
    ),
    Case(
        name="aggregates_over_no_rows",
        queries={
            "postgres": "SELECT COUNT(*), SUM(id), MAX(name) FROM t WHERE 1 = 0",
            "mysql": "SELECT COUNT(*), SUM(id), MAX(name) FROM t WHERE 1 = 0",
            "oracle": "SELECT COUNT(*), SUM(id), MAX(name) FROM t WHERE 1 = 0",
            "tsql": "SELECT COUNT(*), SUM(id), MAX(name) FROM t WHERE 1 = 0",
        },
    ),
    Case(
        name="functions_on_null",
        queries={
            "postgres": "SELECT UPPER(name), LENGTH(name), name || 'x' FROM t WHERE id = 3",
            "mysql": "SELECT UPPER(name), CHAR_LENGTH(name), CONCAT(name, 'x') FROM t WHERE id = 3",
            "oracle": "SELECT UPPER(name), LENGTH(name), name || 'x' FROM t WHERE id = 3",
            "tsql": "SELECT UPPER(name), LEN(name), name + 'x' FROM t WHERE id = 3",
        },
    ),
    Case(
        name="decode_matches_null",
        queries={
            "oracle": ("SELECT DECODE(name, NULL, 'none', 'bob', 'B', 'other') FROM t ORDER BY id"),
        },
    ),
    Case(
        name="not_in_with_null",
        queries={
            engine: (
                "SELECT COUNT(*) FROM t WHERE id NOT IN "
                "(SELECT CASE WHEN id = 3 THEN NULL ELSE id END FROM t WHERE id > 1)"
            )
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
    ),
)

PAGINATION_CASES: tuple[Case, ...] = (
    Case(
        name="top_n",
        queries={"tsql": "SELECT TOP 2 id FROM t ORDER BY id DESC"},
    ),
    Case(
        name="rownum",
        queries={
            "oracle": "SELECT id FROM (SELECT id FROM t ORDER BY id DESC) WHERE ROWNUM <= 2",
        },
    ),
    Case(
        name="row_number",
        queries={
            engine: "SELECT id, ROW_NUMBER() OVER (ORDER BY id DESC) FROM t ORDER BY id"
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
    ),
    Case(
        name="offset_only",
        queries={
            "postgres": "SELECT id FROM t ORDER BY id OFFSET 2",
            "mysql": "SELECT id FROM t ORDER BY id LIMIT 18446744073709551615 OFFSET 2",
            "oracle": "SELECT id FROM t ORDER BY id OFFSET 2 ROWS",
            "tsql": "SELECT id FROM t ORDER BY id OFFSET 2 ROWS",
        },
    ),
    Case(
        name="fetch_first",
        queries={
            "postgres": "SELECT id FROM t ORDER BY id FETCH FIRST 2 ROWS ONLY",
            "mysql": "SELECT id FROM t ORDER BY id LIMIT 2",
            "oracle": "SELECT id FROM t ORDER BY id FETCH FIRST 2 ROWS ONLY",
            "tsql": "SELECT id FROM t ORDER BY id OFFSET 0 ROWS FETCH NEXT 2 ROWS ONLY",
        },
    ),
)

GROUP_BY_CASES: tuple[Case, ...] = (
    Case(
        name="group_by_null_key",
        queries={
            engine: "SELECT name, COUNT(*) FROM t GROUP BY name ORDER BY name"
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
    ),
    Case(
        name="count_distinct",
        queries={
            "postgres": "SELECT COUNT(DISTINCT name), COUNT(DISTINCT id % 2) FROM t",
            "mysql": "SELECT COUNT(DISTINCT name), COUNT(DISTINCT id % 2) FROM t",
            "oracle": "SELECT COUNT(DISTINCT name), COUNT(DISTINCT MOD(id, 2)) FROM t",
            "tsql": "SELECT COUNT(DISTINCT name), COUNT(DISTINCT id % 2) FROM t",
        },
    ),
    Case(
        name="group_by_expression",
        queries={
            "postgres": "SELECT id % 2, COUNT(*) FROM t GROUP BY id % 2 ORDER BY 1",
            "mysql": "SELECT id % 2, COUNT(*) FROM t GROUP BY id % 2 ORDER BY 1",
            "oracle": "SELECT MOD(id, 2), COUNT(*) FROM t GROUP BY MOD(id, 2) ORDER BY 1",
            "tsql": "SELECT id % 2, COUNT(*) FROM t GROUP BY id % 2 ORDER BY 1",
        },
    ),
    Case(
        name="having_without_group_by",
        queries={
            engine: "SELECT COUNT(*) FROM t HAVING COUNT(*) > 5"
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
    ),
    Case(
        name="rollup",
        queries={
            "postgres": (
                "SELECT name, COUNT(*), GROUPING(name) FROM t GROUP BY ROLLUP(name) "
                "ORDER BY GROUPING(name), name"
            ),
            "mysql": (
                "SELECT name, COUNT(*), GROUPING(name) FROM t GROUP BY name WITH ROLLUP "
                "ORDER BY GROUPING(name), name"
            ),
            "oracle": (
                "SELECT name, COUNT(*), GROUPING(name) FROM t GROUP BY ROLLUP(name) "
                "ORDER BY GROUPING(name), name"
            ),
            "tsql": (
                "SELECT name, COUNT(*), GROUPING(name) FROM t GROUP BY ROLLUP(name) "
                "ORDER BY GROUPING(name), name"
            ),
        },
    ),
    Case(
        name="average_of_integers",
        queries={
            engine: "SELECT AVG(id) FROM t WHERE id < 3"
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
    ),
)

INSERT_CASES: tuple[Case, ...] = (
    Case(
        name="insert_select",
        queries={
            engine: "SELECT id, name FROM t ORDER BY id"
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
        before={engine: (INSERT_SELECT,) for engine in ("postgres", "mysql", "oracle", "tsql")},
    ),
    Case(
        name="insert_select_with_null",
        queries={
            engine: "SELECT COUNT(*), COUNT(name) FROM t"
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
        before={
            engine: ("INSERT INTO t (id, name) SELECT id + 20, NULL FROM t WHERE id < 3",)
            for engine in ("postgres", "mysql", "oracle", "tsql")
        },
    ),
)

ORACLE_CASES: tuple[Case, ...] = (
    Case(
        name="oracle_rownum_select_list",
        queries={"oracle": "SELECT ROWNUM, id FROM t"},
    ),
    Case(
        name="oracle_rownum_filters",
        queries={
            "oracle": (
                "SELECT (SELECT COUNT(*) FROM t WHERE ROWNUM = 1), "
                "(SELECT COUNT(*) FROM (SELECT id FROM t WHERE ROWNUM = 2)), "
                "(SELECT COUNT(*) FROM (SELECT id FROM t WHERE ROWNUM > 1)), "
                "(SELECT COUNT(*) FROM (SELECT id FROM t WHERE id > 1 AND ROWNUM <= 5)) FROM dual"
            ),
        },
    ),
    Case(
        name="oracle_rownum_top_n",
        queries={
            "oracle": (
                "SELECT ROWNUM AS rn, id FROM (SELECT id FROM t ORDER BY id DESC) "
                "WHERE ROWNUM <= 2 ORDER BY rn"
            ),
        },
    ),
    Case(
        name="oracle_to_char_dates",
        queries={
            "oracle": (
                "SELECT TO_CHAR(TIMESTAMP '2026-03-05 14:07:09', 'YYYY-MM-DD HH24:MI:SS'), "
                "TO_CHAR(DATE '2026-03-05', 'DD-MON-YYYY'), TO_CHAR(DATE '2026-03-05', 'Mon dd'), "
                "TO_CHAR(TIMESTAMP '2026-03-05 14:07:09', 'HH:MI AM'), "
                "TO_CHAR(DATE '2026-03-05', 'Day'), TO_CHAR(DATE '2026-03-05', 'fmDay, Month DD'), "
                "TO_CHAR(DATE '2026-12-31', 'DDD Q WW IW D J') FROM dual"
            ),
        },
    ),
    Case(
        name="oracle_to_char_numbers",
        queries={
            "oracle": (
                "SELECT TO_CHAR(1234.5, '9,999.99'), TO_CHAR(5, '000'), TO_CHAR(5, 'FM999'), "
                "TO_CHAR(-5, '999'), TO_CHAR(12.345, 'FM990.00'), TO_CHAR(0.5, '9.99'), "
                "TO_CHAR(-12.3, 'S99.9'), TO_CHAR(-12.3, '99.9MI'), TO_CHAR(-12.3, '99.9PR'), "
                "TO_CHAR(12.3, 'FM999.99'), TO_CHAR(12345, '999'), TO_CHAR(7, '$99') FROM dual"
            ),
        },
    ),
    Case(
        name="oracle_to_char_defaults",
        queries={
            "oracle": (
                "SELECT TO_CHAR(123.5), TO_CHAR(0.5), TO_CHAR(-0.25), TO_CHAR(id), "
                "TO_CHAR(DATE '2026-03-05'), TO_CHAR(name) FROM t WHERE id = 1"
            ),
        },
    ),
)

FIX_CASES: tuple[Case, ...] = (
    Case(
        name="tsql_output_insert",
        queries={
            "tsql": "INSERT INTO t (id, name) OUTPUT inserted.id, inserted.name VALUES (9, 'z')"
        },
    ),
    Case(
        name="tsql_output_delete",
        queries={"tsql": "DELETE FROM t OUTPUT deleted.id, deleted.name WHERE id = 2"},
    ),
    Case(
        name="tsql_datalength",
        queries={
            "tsql": (
                r"SELECT DATALENGTH('abc'), DATALENGTH('a\x41b'), DATALENGTH(name) "
                "FROM t WHERE id = 1"
            )
        },
    ),
    Case(
        name="postgres_extract_seconds",
        queries={
            "postgres": (
                "SELECT EXTRACT(SECOND FROM TIMESTAMP '2026-03-15 10:20:30.25'), "
                "DATE_PART('second', TIMESTAMP '2026-03-15 10:20:30.25'), "
                "EXTRACT(EPOCH FROM TIMESTAMP '2026-03-15 10:20:30.25')"
            ),
        },
        exact_types=True,
    ),
    Case(
        name="mysql_decimal_results",
        queries={"mysql": "SELECT 7 / 2, 7.0 / 2, SUM(id), AVG(id), 1 / 3 FROM t"},
        exact_types=True,
    ),
    Case(
        # SQL Server truncates to an integer but rounds to a decimal; the others round.
        name="casts_round_or_truncate",
        queries={
            "postgres": (
                "SELECT CAST(2.7 AS INT), CAST(-2.7 AS INT), CAST(2.7E0 AS INT), "
                "CAST(-2.5E0 AS INT), CAST(1.25 AS DECIMAL(3,1)), CAST(-1.35 AS DECIMAL(3,1))"
            ),
            "mysql": (
                "SELECT CAST(2.7 AS SIGNED), CAST(-2.7 AS SIGNED), CAST(2.7E0 AS SIGNED), "
                "CAST(-2.5E0 AS SIGNED), CAST(1.25 AS DECIMAL(3,1)), CAST(-1.35 AS DECIMAL(3,1))"
            ),
            "oracle": (
                "SELECT CAST(2.7 AS INT), CAST(-2.7 AS INT), CAST(2.7E0 AS INT), "
                "CAST(-2.5E0 AS INT), CAST(1.25 AS DECIMAL(3,1)), CAST(-1.35 AS DECIMAL(3,1)) "
                "FROM dual"
            ),
            "tsql": (
                "SELECT CAST(2.7 AS INT), CAST(-2.7 AS INT), CAST(2.7E0 AS INT), "
                "CAST(-2.5E0 AS INT), CAST(1.25 AS DECIMAL(3,1)), CAST(-1.35 AS DECIMAL(3,1))"
            ),
        },
        known={
            "postgres": "PostgreSQL reads 2.5E0 as NUMERIC (rounds -2.5 to -3); DuckDB as "
            "DOUBLE (rounds half to even: -2)",
        },
    ),
    Case(
        name="postgres_returning",
        queries={"postgres": "INSERT INTO t (id, name) VALUES (9, 'z') RETURNING id, name"},
    ),
)

COVERAGE_CASES: tuple[Case, ...] = (
    DATE_CASES
    + STRING_CASES
    + NULL_CASES
    + PAGINATION_CASES
    + GROUP_BY_CASES
    + INSERT_CASES
    + ORACLE_CASES
    + FIX_CASES
)
