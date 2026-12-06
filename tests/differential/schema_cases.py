"""
Differential cases for application schemas: table definitions, foreign keys, the
system views, and the SQL forms of older code (CONNECT BY, (+), WITH TIES, date strings).

The child table `tc` refers to the shared table `t` (1 alice, 2 bob, 3 NULL).
"""

from tests.differential.cases import Case

ALL = ("postgres", "mysql", "oracle", "tsql", "db2")
_NOT_NULL = {"db2": " NOT NULL"}  # DB2 needs it on a primary key column


def _child(action: str) -> dict[str, tuple[str, ...]]:
    """
    Create `tc`, whose rows refer to `t` with ON DELETE `action`, and fill it.

    A table constraint, since MySQL ignores a column's REFERENCES. NO ACTION is left out:
    it is the default, and Oracle does not accept it written.
    """
    on_delete = "" if action == "NO ACTION" else f" ON DELETE {action}"
    return {
        engine: (
            f"CREATE TABLE tc (id INT{_NOT_NULL.get(engine, '')} PRIMARY KEY, tid INT, "
            f"FOREIGN KEY (tid) REFERENCES t (id){on_delete})",
            "INSERT INTO tc (id, tid) VALUES (10, 1)",
            "INSERT INTO tc (id, tid) VALUES (20, 2)",
            "INSERT INTO tc (id, tid) VALUES (30, 1)",
        )
        for engine in ALL
    }


def _then(before: dict[str, tuple[str, ...]], *statements: str) -> dict[str, tuple[str, ...]]:
    return {engine: (*sql, *statements) for engine, sql in before.items()}


FOREIGN_KEY_CASES: tuple[Case, ...] = (
    Case(
        name="mysql_column_references_are_ignored",
        queries={"mysql": "SELECT id, tid FROM tc ORDER BY id"},
        before={
            "mysql": (
                "CREATE TABLE tc (id INT PRIMARY KEY, tid INT REFERENCES t (id) ON DELETE CASCADE)",
                "INSERT INTO tc VALUES (10, 1), (20, 99)",
                "DELETE FROM t WHERE id = 1",
            )
        },
    ),
    Case(
        name="foreign_key_on_delete_cascade",
        queries=dict.fromkeys(ALL, "SELECT id, tid FROM tc ORDER BY id"),
        before=_then(_child("CASCADE"), "DELETE FROM t WHERE id = 1"),
    ),
    Case(
        name="foreign_key_on_delete_set_null",
        queries=dict.fromkeys(ALL, "SELECT id, tid FROM tc ORDER BY id"),
        before=_then(_child("SET NULL"), "DELETE FROM t WHERE id = 1"),
    ),
    Case(
        # polyquack runs `before` in one transaction: DuckDB's own foreign keys fail here.
        name="foreign_key_children_then_parent",
        queries=dict.fromkeys(ALL, "SELECT id FROM t ORDER BY id"),
        before=_then(
            _child("NO ACTION"), "DELETE FROM tc WHERE tid = 1", "DELETE FROM t WHERE id = 1"
        ),
    ),
)

TABLE_DEFINITION_CASES: tuple[Case, ...] = (
    Case(
        name="table_with_storage_options",
        queries=dict.fromkeys(("mysql", "oracle", "tsql"), "SELECT id, name FROM tc"),
        before={
            "mysql": (
                "CREATE TABLE `tc` (`id` INT UNSIGNED NOT NULL AUTO_INCREMENT, "
                "`name` VARCHAR(10) NOT NULL DEFAULT 'x', `kind` ENUM('a','b') DEFAULT 'a', "
                "PRIMARY KEY (`id`), KEY `ix_name` (`name`)) "
                "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
                "INSERT INTO tc (name) VALUES ('n')",
            ),
            "oracle": (
                "CREATE TABLE tc (id NUMBER(10) CONSTRAINT pk_tc PRIMARY KEY, "
                "name VARCHAR2(10 CHAR) NOT NULL) TABLESPACE users",
                "CREATE INDEX ix_tc ON tc (name) TABLESPACE users",
                "INSERT INTO tc (id, name) VALUES (1, 'n')",
            ),
            "tsql": (
                "CREATE TABLE [dbo].[tc] ([id] INT IDENTITY(1,1) NOT NULL "
                "CONSTRAINT [pk_tc] PRIMARY KEY CLUSTERED, [name] NVARCHAR(MAX) NOT NULL)",
                "CREATE NONCLUSTERED INDEX ix_tc ON dbo.tc (id DESC) INCLUDE (name)",
                "INSERT INTO dbo.tc (name) VALUES (N'n')",
            ),
        },
    ),
)

CATALOG_CASES: tuple[Case, ...] = (
    Case(
        name="system_views_tables",
        queries={
            "tsql": "SELECT name FROM sys.tables WHERE name = 't'",
            "oracle": "SELECT table_name FROM user_tables WHERE table_name = 'T'",
            "db2": "SELECT tabname FROM syscat.tables WHERE tabname = 'T'",
        },
    ),
    Case(
        name="system_views_columns",
        queries={
            "tsql": (
                "SELECT c.name FROM sys.columns c JOIN sys.tables t ON c.object_id = t.object_id "
                "WHERE t.name = 't' ORDER BY c.column_id"
            ),
            "oracle": (
                "SELECT column_name, nullable FROM user_tab_columns WHERE table_name = 'T' "
                "ORDER BY column_id"
            ),
            "db2": (
                "SELECT colname, colno, nulls FROM syscat.columns WHERE tabname = 'T' "
                "ORDER BY colno"
            ),
        },
    ),
    Case(
        name="tsql_object_id",
        queries={
            "tsql": (
                "SELECT CASE WHEN OBJECT_ID('dbo.t', 'U') IS NOT NULL THEN 1 ELSE 0 END, "
                "CASE WHEN OBJECT_ID('nope') IS NULL THEN 1 ELSE 0 END"
            )
        },
        before={
            "tsql": (
                "IF OBJECT_ID('tc', 'U') IS NOT NULL DROP TABLE tc",
                "IF OBJECT_ID('tc') IS NULL CREATE TABLE tc (x INT)",
            )
        },
    ),
)

TREE: dict[str, tuple[str, ...]] = {
    "oracle": (
        "CREATE TABLE tc (id NUMBER, parent_id NUMBER, name VARCHAR2(10))",
        "INSERT INTO tc VALUES (1, NULL, 'root')",
        "INSERT INTO tc VALUES (2, 1, 'b')",
        "INSERT INTO tc VALUES (3, 1, 'a')",
        "INSERT INTO tc VALUES (4, 3, 'x')",
        "INSERT INTO tc VALUES (5, NULL, 'r2')",
    )
}

QUERY_FORM_CASES: tuple[Case, ...] = (
    Case(
        name="recursive_cte_without_keyword",
        queries={
            "tsql": (
                "WITH r (n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r"
            ),
            "oracle": (
                "WITH r (n) AS (SELECT 1 FROM dual UNION ALL SELECT n + 1 FROM r WHERE n < 3) "
                "SELECT n FROM r"
            ),
            "db2": (
                "WITH r (n) AS (SELECT 1 FROM SYSIBM.SYSDUMMY1 UNION ALL "
                "SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r"
            ),
        },
    ),
    Case(
        name="oracle_outer_join_marker",
        queries={
            "oracle": ("SELECT t.id, tc.id FROM t, tc WHERE t.id = tc.tid(+) ORDER BY t.id, tc.id")
        },
        before={
            "oracle": (
                "CREATE TABLE tc (id NUMBER, tid NUMBER)",
                "INSERT INTO tc VALUES (10, 1)",
            )
        },
    ),
    Case(
        name="oracle_connect_by",
        queries={
            "oracle": (
                "SELECT LEVEL, id, SYS_CONNECT_BY_PATH(name, '/') AS path, "
                "CONNECT_BY_ROOT name AS root FROM tc START WITH parent_id IS NULL "
                "CONNECT BY PRIOR id = parent_id ORDER SIBLINGS BY name"
            )
        },
        before=TREE,
    ),
    Case(
        name="oracle_connect_by_where_and_order",
        queries={
            "oracle": (
                "SELECT id, LEVEL FROM tc WHERE LEVEL > 1 START WITH id = 1 "
                "CONNECT BY PRIOR id = parent_id ORDER BY id"
            )
        },
        before=TREE,
    ),
    Case(
        name="oracle_row_generator",
        queries={"oracle": "SELECT LEVEL, LEVEL * 2 AS n FROM dual CONNECT BY LEVEL <= 3"},
    ),
    Case(
        # Babelfish does not support TOP ... WITH TIES, so T-SQL is not checked here.
        name="with_ties",
        queries={
            "oracle": (
                "SELECT id FROM t ORDER BY CASE WHEN id < 3 THEN 0 ELSE 1 END "
                "FETCH FIRST 1 ROWS WITH TIES"
            ),
            "postgres": (
                "SELECT id FROM t ORDER BY CASE WHEN id < 3 THEN 0 ELSE 1 END "
                "FETCH FIRST 1 ROWS WITH TIES"
            ),
        },
    ),
    Case(
        name="date_strings",
        queries={
            "oracle": "SELECT id, d FROM tc WHERE d > '01-JAN-2000' ORDER BY id",
            "tsql": "SELECT id, d FROM tc WHERE d >= '20260131' ORDER BY id",
        },
        before={
            "oracle": (
                "CREATE TABLE tc (id NUMBER, d DATE)",
                "INSERT INTO tc VALUES (1, '31-JAN-26')",
                "INSERT INTO tc VALUES (2, '15-MAR-75')",
            ),
            "tsql": (
                "CREATE TABLE tc (id INT, d DATETIME)",
                "INSERT INTO tc VALUES (1, '20260131'), (2, '20260131 10:20:30'), (3, '20250101')",
            ),
        },
    ),
    Case(
        name="tsql_datepart",
        queries={
            "tsql": (
                "SELECT DATEPART(weekday, '2026-01-31'), DATEPART(year, '2026-01-31'), "
                "CAST('20260131' AS DATETIME)"
            )
        },
    ),
)

SCHEMA_CASES: tuple[Case, ...] = (
    FOREIGN_KEY_CASES + TABLE_DEFINITION_CASES + CATALOG_CASES + QUERY_FORM_CASES
)
