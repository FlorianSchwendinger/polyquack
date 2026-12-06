"""
The system views that applications and ORMs read, over DuckDB's catalog.

A reference to one (T-SQL `sys.tables`, Oracle `USER_TAB_COLUMNS`, DB2 `SYSCAT.TABLES`,
...) becomes a subquery over `duckdb_tables()`, `duckdb_columns()` and the like, with the
view's column names. Only the columns applications commonly read are provided. MySQL's
`SHOW TABLES` and `information_schema`, and PostgreSQL's `information_schema` and
`pg_catalog`, are DuckDB's own.
"""

from functools import cache
from typing import Final

import sqlglot
from sqlglot import exp

# The user's own comment of a table whose comment polyquack also uses (`tables.TableInfo`).
_TABLE_COMMENT: Final = (
    "CASE WHEN t.comment LIKE 'polyquack:%' "
    "THEN json_extract_string(substr(t.comment, 11), '$.comment') ELSE t.comment END"
)
_USER_TABLES: Final = "FROM duckdb_tables() t WHERE NOT t.internal AND NOT t.temporary"
_USER_COLUMNS: Final = "FROM duckdb_columns() c WHERE NOT c.internal"

# Oracle's name for a column's type: polyquack keeps the declared type of DATE and FLOAT
# columns in their comment (`translate._declared_type_columns`).
_ORACLE_TYPE: Final = (
    "CASE WHEN c.comment = 'polyquack:DATE' THEN 'DATE' "
    "WHEN c.comment = 'polyquack:FLOAT' THEN 'FLOAT' "
    "WHEN c.data_type LIKE 'DECIMAL%' THEN 'NUMBER' "
    "WHEN c.data_type = 'VARCHAR' THEN 'VARCHAR2' "
    "WHEN c.data_type = 'DOUBLE' THEN 'BINARY_DOUBLE' "
    "WHEN c.data_type = 'TIMESTAMP' THEN 'TIMESTAMP(6)' "
    "ELSE c.data_type END"
)
_ORACLE_COLUMNS: Final = (
    "c.table_name AS TABLE_NAME, c.column_name AS COLUMN_NAME, "
    f"{_ORACLE_TYPE} AS DATA_TYPE, "
    "c.character_maximum_length AS DATA_LENGTH, c.numeric_precision AS DATA_PRECISION, "
    "c.numeric_scale AS DATA_SCALE, CASE WHEN c.is_nullable THEN 'Y' ELSE 'N' END AS NULLABLE, "
    "c.column_index AS COLUMN_ID"
)

VIEWS: Final[dict[str, dict[tuple[str, str], str]]] = {
    "tsql": {
        ("sys", "tables"): (
            "SELECT t.table_name AS name, t.table_oid AS object_id, t.schema_oid AS schema_id, "
            f"'U' AS type, 'USER_TABLE' AS type_desc {_USER_TABLES}"
        ),
        ("sys", "views"): (
            "SELECT v.view_name AS name, v.view_oid AS object_id, v.schema_oid AS schema_id, "
            "'V' AS type, 'VIEW' AS type_desc FROM duckdb_views() v "
            "WHERE NOT v.internal AND NOT v.temporary"
        ),
        ("sys", "objects"): (
            "SELECT t.table_name AS name, t.table_oid AS object_id, t.schema_oid AS schema_id, "
            f"'U' AS type, 'USER_TABLE' AS type_desc {_USER_TABLES} "
            "UNION ALL SELECT v.view_name, v.view_oid, v.schema_oid, 'V', 'VIEW' "
            "FROM duckdb_views() v WHERE NOT v.internal AND NOT v.temporary "
            "UNION ALL SELECT s.sequence_name, s.sequence_oid, s.schema_oid, 'SO', "
            "'SEQUENCE_OBJECT' FROM duckdb_sequences() s WHERE NOT s.temporary"
        ),
        ("sys", "columns"): (
            "SELECT c.table_oid AS object_id, c.column_name AS name, "
            "c.column_index AS column_id, c.is_nullable AS is_nullable, "
            f"c.character_maximum_length AS max_length {_USER_COLUMNS}"
        ),
        ("sys", "schemas"): (
            "SELECT CASE s.schema_name WHEN 'main' THEN 'dbo' ELSE s.schema_name END AS name, "
            "s.oid AS schema_id FROM duckdb_schemas() s WHERE NOT s.internal"
        ),
    },
    "oracle": {
        ("", "user_tables"): (
            "SELECT t.table_name AS TABLE_NAME, CAST(NULL AS VARCHAR) AS TABLESPACE_NAME, "
            f"t.estimated_size AS NUM_ROWS {_USER_TABLES}"
        ),
        ("", "all_tables"): (
            "SELECT upper(t.schema_name) AS OWNER, t.table_name AS TABLE_NAME, "
            f"t.estimated_size AS NUM_ROWS {_USER_TABLES}"
        ),
        ("", "user_tab_columns"): f"SELECT {_ORACLE_COLUMNS} {_USER_COLUMNS}",
        ("", "all_tab_columns"): (
            f"SELECT upper(c.schema_name) AS OWNER, {_ORACLE_COLUMNS} {_USER_COLUMNS}"
        ),
        ("", "user_views"): (
            "SELECT v.view_name AS VIEW_NAME, v.sql AS TEXT FROM duckdb_views() v "
            "WHERE NOT v.internal AND NOT v.temporary"
        ),
        ("", "user_sequences"): (
            "SELECT s.sequence_name AS SEQUENCE_NAME, s.min_value AS MIN_VALUE, "
            "s.max_value AS MAX_VALUE, s.increment_by AS INCREMENT_BY, "
            "coalesce(s.last_value + s.increment_by, s.start_value) AS LAST_NUMBER "
            "FROM duckdb_sequences() s WHERE NOT s.temporary"
        ),
        ("", "user_objects"): (
            f"SELECT t.table_name AS OBJECT_NAME, 'TABLE' AS OBJECT_TYPE {_USER_TABLES} "
            "UNION ALL SELECT v.view_name, 'VIEW' FROM duckdb_views() v "
            "WHERE NOT v.internal AND NOT v.temporary "
            "UNION ALL SELECT s.sequence_name, 'SEQUENCE' FROM duckdb_sequences() s "
            "WHERE NOT s.temporary "
            "UNION ALL SELECT i.index_name, 'INDEX' FROM duckdb_indexes() i"
        ),
        ("", "user_indexes"): (
            "SELECT i.index_name AS INDEX_NAME, i.table_name AS TABLE_NAME, "
            "CASE WHEN i.is_unique THEN 'UNIQUE' ELSE 'NONUNIQUE' END AS UNIQUENESS "
            "FROM duckdb_indexes() i"
        ),
        ("", "user_tab_comments"): (
            "SELECT t.table_name AS TABLE_NAME, 'TABLE' AS TABLE_TYPE, "
            f"{_TABLE_COMMENT} AS COMMENTS {_USER_TABLES}"
        ),
    },
    "db2": {
        ("syscat", "tables"): (
            "SELECT upper(t.schema_name) AS TABSCHEMA, t.table_name AS TABNAME, 'T' AS TYPE, "
            f"{_TABLE_COMMENT} AS REMARKS {_USER_TABLES} "
            "UNION ALL SELECT upper(v.schema_name), v.view_name, 'V', v.comment "
            "FROM duckdb_views() v WHERE NOT v.internal AND NOT v.temporary"
        ),
        ("syscat", "columns"): (
            "SELECT upper(c.schema_name) AS TABSCHEMA, c.table_name AS TABNAME, "
            "c.column_name AS COLNAME, c.column_index - 1 AS COLNO, "
            "c.data_type AS TYPENAME, c.character_maximum_length AS LENGTH, "
            "c.numeric_scale AS SCALE, CASE WHEN c.is_nullable THEN 'Y' ELSE 'N' END AS NULLS "
            f"{_USER_COLUMNS}"
        ),
        ("sysibm", "systables"): (
            "SELECT t.table_name AS NAME, upper(t.schema_name) AS CREATOR, 'T' AS TYPE "
            f"{_USER_TABLES}"
        ),
    },
}


@cache
def _view(dialect: str, key: tuple[str, str]) -> exp.Expr:
    return sqlglot.parse_one(VIEWS[dialect][key], read="duckdb")


def replace_catalog_views(expression: exp.Expr, dialect: str) -> None:
    """Replace references to the dialect's system views with queries over DuckDB's catalog."""
    views = VIEWS.get(dialect)
    if not views:
        return
    for table in list(expression.find_all(exp.Table)):
        key = (table.db.lower(), table.name.lower())
        if key not in views or not isinstance(table.parent, (exp.From, exp.Join)):
            continue
        alias = table.alias or table.name
        subquery = exp.Subquery(
            this=_view(dialect, key).copy(),
            alias=exp.TableAlias(this=exp.to_identifier(alias)),
        )
        table.replace(subquery)


def object_id(name: exp.Expr, kind: exp.Expr | None) -> exp.Expr:
    """
    T-SQL OBJECT_ID(name [, type]): the id of a table or view, or NULL.

    Brackets and a schema or database prefix (`[dbo].[t]`, `tempdb..#t`) are ignored.
    """
    bare = (
        "lower(regexp_extract(replace(replace(CAST(:name AS VARCHAR), '[', ''), ']', ''), "
        "'([^.]+)$', 1))"
    )
    want = "upper(CAST(:kind AS VARCHAR))" if kind is not None else "NULL"
    sql = (
        "(SELECT o.object_id FROM ("
        "SELECT table_oid AS object_id, lower(table_name) AS name, 'U' AS type "
        "FROM duckdb_tables() WHERE NOT internal "
        "UNION ALL SELECT view_oid, lower(view_name), 'V' FROM duckdb_views() WHERE NOT internal"
        f") o WHERE o.name = {bare} AND ({want} IS NULL OR o.type = {want}) LIMIT 1)"
    )
    tree = sqlglot.parse_one(sql, read="duckdb")
    for placeholder in list(tree.find_all(exp.Placeholder)):
        value = name if placeholder.name == "name" else kind
        if value is not None:
            placeholder.replace(value.copy())
    return tree
