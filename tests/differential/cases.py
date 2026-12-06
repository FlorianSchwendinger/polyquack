"""Queries run on devsql and on each real engine, and the differences we know about."""

from dataclasses import dataclass, field

ENGINES: tuple[str, ...] = ("postgres", "mysql", "oracle", "tsql", "db2")

# Common setup written in ANSI-style SQL that all three engines accept.
SETUP: tuple[str, ...] = (
    "CREATE TABLE t (id INT PRIMARY KEY, name VARCHAR(50))",
    "INSERT INTO t (id, name) VALUES (1, 'alice')",
    "INSERT INTO t (id, name) VALUES (2, 'bob')",
    "INSERT INTO t (id, name) VALUES (3, NULL)",
)

# Engines that need their own SETUP: DB2 rejects a primary key on a nullable column.
SETUP_BY_ENGINE: dict[str, tuple[str, ...]] = {
    "db2": ("CREATE TABLE t (id INT NOT NULL PRIMARY KEY, name VARCHAR(50))", *SETUP[1:]),
}


@dataclass(frozen=True, slots=True)
class Case:
    """One query with the SQL for each engine and any known mismatches.

    Attributes:
        name: Short identifier used in test ids.
        queries: SQL per engine. Engines missing here are not tested for this case.
        known: Engine name to reason, for mismatches that are known and tracked.
        exact_types: Compare Python value types too (int, float, Decimal, bytes, ...),
            not only values. Set POLYQUACK_DIFF_EXACT=1 to do this for every case.
        before: Statements per engine to run after SETUP and before the query (for
            example an INSERT ... SELECT whose effect the query reads back).
    """

    name: str
    queries: dict[str, str]
    known: dict[str, str] = field(default_factory=dict)
    exact_types: bool = False
    before: dict[str, tuple[str, ...]] = field(default_factory=dict)


CASES: tuple[Case, ...] = (
    Case(
        name="ordered_select",
        queries={
            "postgres": "SELECT id, name FROM t WHERE id < 3 ORDER BY id",
            "mysql": "SELECT id, name FROM t WHERE id < 3 ORDER BY id",
            "oracle": "SELECT id, name FROM t WHERE id < 3 ORDER BY id",
            "tsql": "SELECT id, name FROM t WHERE id < 3 ORDER BY id",
        },
    ),
    Case(
        name="count",
        queries={
            "postgres": "SELECT COUNT(*) FROM t",
            "mysql": "SELECT COUNT(*) FROM t",
            "oracle": "SELECT COUNT(*) FROM t",
            "tsql": "SELECT COUNT(*) FROM t",
        },
    ),
    Case(
        name="coalesce",
        queries={
            "postgres": "SELECT COALESCE(name, 'none') FROM t ORDER BY id",
            "mysql": "SELECT COALESCE(name, 'none') FROM t ORDER BY id",
            "oracle": "SELECT COALESCE(name, 'none') FROM t ORDER BY id",
            "tsql": "SELECT COALESCE(name, 'none') FROM t ORDER BY id",
        },
    ),
    Case(
        name="limit_offset",
        queries={
            "postgres": "SELECT id FROM t ORDER BY id LIMIT 1 OFFSET 1",
            "mysql": "SELECT id FROM t ORDER BY id LIMIT 1 OFFSET 1",
            "oracle": "SELECT id FROM t ORDER BY id OFFSET 1 ROWS FETCH NEXT 1 ROWS ONLY",
            "tsql": "SELECT id FROM t ORDER BY id OFFSET 1 ROWS FETCH NEXT 1 ROWS ONLY",
        },
    ),
    Case(
        name="string_concat",
        queries={
            "postgres": "SELECT 'a' || name FROM t WHERE id = 1",
            "mysql": "SELECT CONCAT('a', name) FROM t WHERE id = 1",
            "oracle": "SELECT 'a' || name FROM t WHERE id = 1",
            "tsql": "SELECT 'a' + name FROM t WHERE id = 1",
        },
    ),
    Case(
        name="integer_division",
        queries={
            "postgres": "SELECT 7 / 2",
            "mysql": "SELECT 7 / 2",
            "oracle": "SELECT 7 / 2 FROM dual",
            "tsql": "SELECT 7 / 2",
        },
        known={},
    ),
    Case(
        name="null_ordering",
        queries={
            "postgres": "SELECT name FROM t ORDER BY name",
            "mysql": "SELECT name FROM t ORDER BY name",
            "oracle": "SELECT name FROM t ORDER BY name",
            "tsql": "SELECT name FROM t ORDER BY name",
        },
        known={},
    ),
    Case(
        name="empty_string_is_null",
        queries={
            "postgres": "SELECT CASE WHEN '' IS NULL THEN 'null' ELSE 'value' END",
            "mysql": "SELECT CASE WHEN '' IS NULL THEN 'null' ELSE 'value' END",
            "oracle": "SELECT CASE WHEN '' IS NULL THEN 'null' ELSE 'value' END FROM dual",
            "tsql": "SELECT CASE WHEN '' IS NULL THEN 'null' ELSE 'value' END",
        },
    ),
    Case(
        name="extract_year",
        queries={
            "postgres": "SELECT EXTRACT(YEAR FROM DATE '2026-03-04')",
            "mysql": "SELECT EXTRACT(YEAR FROM DATE '2026-03-04')",
            "oracle": "SELECT EXTRACT(YEAR FROM DATE '2026-03-04') FROM dual",
        },
    ),
    Case(
        name="count_column_ignores_null",
        queries={
            "postgres": "SELECT COUNT(name), COUNT(*) FROM t",
            "mysql": "SELECT COUNT(name), COUNT(*) FROM t",
            "oracle": "SELECT COUNT(name), COUNT(*) FROM t",
            "tsql": "SELECT COUNT(name), COUNT(*) FROM t",
        },
    ),
    Case(
        name="null_propagation",
        queries={
            "postgres": "SELECT 'a' || NULL, NULL + 1",
            "mysql": "SELECT 'a' || NULL, NULL + 1",
            "oracle": "SELECT 'a' || NULL, NULL + 1 FROM dual",
            "tsql": "SELECT 'a' + NULL, NULL + 1",
        },
        known={
            "mysql": "MySQL || is logical OR, not concatenation",
        },
    ),
    Case(
        name="self_join",
        queries={
            "postgres": "SELECT a.id, b.id FROM t a JOIN t b ON a.id = b.id - 1 ORDER BY a.id",
            "mysql": "SELECT a.id, b.id FROM t a JOIN t b ON a.id = b.id - 1 ORDER BY a.id",
            "oracle": "SELECT a.id, b.id FROM t a JOIN t b ON a.id = b.id - 1 ORDER BY a.id",
            "tsql": "SELECT a.id, b.id FROM t a JOIN t b ON a.id = b.id - 1 ORDER BY a.id",
        },
    ),
    Case(
        name="case_when_null",
        queries={
            "postgres": (
                "SELECT id, CASE WHEN name IS NULL THEN 'anon' ELSE name END FROM t ORDER BY id"
            ),
            "mysql": (
                "SELECT id, CASE WHEN name IS NULL THEN 'anon' ELSE name END FROM t ORDER BY id"
            ),
            "oracle": (
                "SELECT id, CASE WHEN name IS NULL THEN 'anon' ELSE name END FROM t ORDER BY id"
            ),
            "tsql": (
                "SELECT id, CASE WHEN name IS NULL THEN 'anon' ELSE name END FROM t ORDER BY id"
            ),
        },
    ),
    Case(
        name="in_subquery",
        queries={
            "postgres": (
                "SELECT name FROM t WHERE id IN (SELECT id FROM t WHERE id > 1) ORDER BY id"
            ),
            "mysql": "SELECT name FROM t WHERE id IN (SELECT id FROM t WHERE id > 1) ORDER BY id",
            "oracle": "SELECT name FROM t WHERE id IN (SELECT id FROM t WHERE id > 1) ORDER BY id",
            "tsql": "SELECT name FROM t WHERE id IN (SELECT id FROM t WHERE id > 1) ORDER BY id",
        },
    ),
    Case(
        # Case-sensitive in PostgreSQL and Oracle; not in MySQL and SQL Server (collation).
        name="like_case",
        queries={
            "postgres": "SELECT name FROM t WHERE name LIKE 'A%'",
            "mysql": "SELECT name FROM t WHERE name LIKE 'A%'",
            "oracle": "SELECT name FROM t WHERE name LIKE 'A%'",
            "tsql": "SELECT name FROM t WHERE name LIKE 'A%'",
        },
    ),
    Case(
        name="group_by_having",
        queries={
            "postgres": "SELECT id, COUNT(*) FROM t GROUP BY id HAVING COUNT(*) > 0 ORDER BY id",
            "mysql": "SELECT id, COUNT(*) FROM t GROUP BY id HAVING COUNT(*) > 0 ORDER BY id",
            "oracle": "SELECT id, COUNT(*) FROM t GROUP BY id HAVING COUNT(*) > 0 ORDER BY id",
            "tsql": "SELECT id, COUNT(*) FROM t GROUP BY id HAVING COUNT(*) > 0 ORDER BY id",
        },
    ),
    Case(
        name="sum_max",
        queries={
            "postgres": "SELECT SUM(id), MAX(id) FROM t",
            "mysql": "SELECT SUM(id), MAX(id) FROM t",
            "oracle": "SELECT SUM(id), MAX(id) FROM t",
            "tsql": "SELECT SUM(id), MAX(id) FROM t",
        },
    ),
    Case(
        name="cast_to_varchar",
        queries={
            "postgres": "SELECT CAST(id AS VARCHAR(10)) FROM t WHERE id = 1",
            "oracle": "SELECT CAST(id AS VARCHAR(10)) FROM t WHERE id = 1",
            "tsql": "SELECT CAST(id AS VARCHAR(10)) FROM t WHERE id = 1",
        },
    ),
    Case(
        name="null_ordering_desc",
        queries={
            "postgres": "SELECT name FROM t ORDER BY name DESC",
            "mysql": "SELECT name FROM t ORDER BY name DESC",
            "oracle": "SELECT name FROM t ORDER BY name DESC",
            "tsql": "SELECT name FROM t ORDER BY name DESC",
        },
    ),
    Case(
        name="comparison_result_type",
        queries={
            "postgres": "SELECT 1 = 1, 2 < 1",
            "mysql": "SELECT 1 = 1, 2 < 1",
            "oracle": "SELECT 1 = 1, 2 < 1 FROM dual",
        },
        exact_types=True,
    ),
    Case(
        name="boolean_literal",
        queries={
            "postgres": "SELECT TRUE, FALSE",
            "mysql": "SELECT TRUE, FALSE",
            "oracle": "SELECT TRUE, FALSE FROM dual",
        },
        exact_types=True,
    ),
    Case(
        name="bit_cast",
        queries={
            "tsql": "SELECT CAST(1 AS BIT), CAST(0 AS BIT), CAST(NULL AS BIT)",
        },
        exact_types=True,
    ),
    Case(
        name="oracle_number_types",
        queries={
            "oracle": (
                "SELECT id, 1.5, 2.0, 7/7, 10/4, CAST(2 AS NUMBER(5,2)), "
                "CAST(3 AS BINARY_DOUBLE) FROM t WHERE id = 1"
            ),
        },
        exact_types=True,
    ),
    Case(
        name="oracle_binary_double",
        queries={
            "oracle": (
                "SELECT CAST(id AS BINARY_DOUBLE) + 1, COALESCE(CAST(id AS BINARY_DOUBLE), 0), "
                "CAST(id AS FLOAT) FROM t WHERE id = 1"
            ),
        },
        exact_types=True,
    ),
    Case(
        name="oracle_aggregate_types",
        queries={"oracle": "SELECT COUNT(*), SUM(id), AVG(id), MAX(id), MIN(id) FROM t"},
        exact_types=True,
    ),
    Case(
        name="mysql_bit_literal",
        queries={"mysql": "SELECT b'101', b'1', b'100000000'"},
        exact_types=True,
    ),
)
