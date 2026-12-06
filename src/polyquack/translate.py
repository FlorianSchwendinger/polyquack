"""Translate SQL from a source dialect into DuckDB with sqlglot."""

import functools
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

import sqlglot
from sqlglot import exp, transforms
from sqlglot.dialects.dialect import Dialects
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope

from polyquack import catalog_views, db2, names, oracle_format, oracle_hierarchy, tables
from polyquack.dialects import BIND_POSITION, MySQLPlaceholders, OracleBinds, TSQLOutput
from polyquack.errors import TranslationError, UnsupportedDialectError

TARGET_DIALECT: Final = "duckdb"

# DuckDB column comments that record a declared type DuckDB cannot express:
# "polyquack:BIT(n)" for MySQL BIT(n), "polyquack:FLOAT" for Oracle FLOAT, and
# "polyquack:CHAR(n)" for DB2 CHAR(n).
COMMENT_PREFIX: Final = "polyquack:"

# Oracle NUMBER without precision. DuckDB has no decimal floating point type, so it is
# stored with 28 integer digits and 10 decimals.
ORACLE_NUMBER: Final = "DECIMAL(38,10)"

# sqlglot's dialects, plus DB2 LUW, which polyquack defines itself (`polyquack.db2`).
_SUPPORTED: Final[frozenset[str]] = frozenset(d.value for d in Dialects if d.value) | {"db2"}


class Control(StrEnum):
    """Transaction-control statements that the connection handles itself."""

    BEGIN = "begin"
    COMMIT = "commit"
    ROLLBACK = "rollback"


@dataclass(frozen=True, slots=True)
class TranslatedStatement:
    """
    One DuckDB statement, or a transaction action in place of SQL.

    Attributes:
        sql: DuckDB statement text; empty for control actions.
        control: Transaction action to apply instead of running `sql`, or None.
        binds: Distinct bind names in order of first appearance, as `bind_names` reports
            them: the name for named binds, the number for numbered and positional ones.
        output_types: For queries in dialects whose drivers convert by declared type
            (Oracle, MySQL): per result column, the declared DuckDB type of the table column
            or CAST it comes from, `BIT(n)` for MySQL bit columns, or None for computed
            values. None as a whole when the columns could not be traced.
        positional_sql: Oracle only: `sql` with each bind placeholder occurrence numbered
            `$1`, `$2`, ... left to right in the source text, for a list of values. None
            when the statement has no binds, or for other dialects.
        occurrences: Number of bind placeholder occurrences numbered in `positional_sql`.
        occurrence_names: The bind name of each occurrence, left to right, so that a
            mapping of values can fill `positional_sql` too.
        returns_rows: True for queries and DML with RETURNING, False for DML without it
            (which reports a row count), None for anything else (SHOW, DESCRIBE, PRAGMA,
            DDL, ...): `Connection` then decides from DuckDB's result columns.
        is_dml: Whether the statement is INSERT, UPDATE, DELETE or MERGE.
        is_ddl: Whether the statement changes the catalog (CREATE, ALTER, DROP, COMMENT).
        insert_table: The table an INSERT writes to (for the identity value it generates).
        column_names: The result's column names as the dialect's driver reports them, with
            `names.STAR` for a `*`; None to keep DuckDB's names.

    """

    sql: str
    control: Control | None = None
    binds: tuple[str, ...] = ()
    output_types: tuple[str | None, ...] | None = None
    positional_sql: str | None = None
    occurrences: int = 0
    occurrence_names: tuple[str, ...] = ()
    returns_rows: bool | None = None
    is_dml: bool = False
    is_ddl: bool = False
    insert_table: str | None = None
    column_names: tuple[str, ...] | None = None


def validate_dialect(dialect: str) -> str:
    """
    Return the normalized dialect name, or raise if sqlglot does not know it.

    Raises:
        UnsupportedDialectError: If the dialect is unknown.

    """
    normalized = dialect.strip().lower()
    if normalized not in _SUPPORTED:
        raise UnsupportedDialectError(
            f"Unknown dialect {dialect!r}; supported: {', '.join(sorted(_SUPPORTED))}"
        )
    return normalized


# Dialects whose parsers accept driver bind forms beyond stock sqlglot.
_READ_DIALECTS: dict[str, type[sqlglot.Dialect]] = {
    "oracle": OracleBinds,
    "mysql": MySQLPlaceholders,
    "tsql": TSQLOutput,
    "db2": db2.DB2,
}


def translate(
    sql: str,
    dialect: str,
    schema: Mapping[str, Mapping[str, str]] | None = None,
    catalog: tables.Catalog | None = None,
) -> list[TranslatedStatement]:
    """
    Return the DuckDB statements for `sql` written in `dialect`.

    Args:
        sql: One or more statements.
        dialect: Source dialect name.
        schema: Optional table -> column -> declared type mapping. It types T-SQL `+` and
            integer `/` operands, and traces Oracle and MySQL result columns.
        catalog: Foreign keys and other table settings (`tables`), primary keys and column
            order, for the statements that carry the settings out.

    Raises:
        TranslationError: If sqlglot cannot parse or translate the SQL.

    """
    read = _READ_DIALECTS.get(dialect, dialect)
    try:
        expressions = sqlglot.parse(sql, read=read)
    except SqlglotError as exc:
        raise TranslationError(f"Cannot parse {dialect} SQL: {exc}") from exc
    statements: list[TranslatedStatement] = []
    sources = names.statement_sources(sql, read)
    if len(sources) != len(expressions):
        sources = [[] for _ in expressions]  # cannot line up: names from the AST alone
    for expression, source in zip(expressions, sources, strict=True):
        if expression is None:
            continue
        control = _control_action(expression)
        if control is not None:
            statements.append(TranslatedStatement(sql="", control=control))
            continue
        if dialect == "tsql":
            expression = _tsql_if(expression)
        column_names = names.column_names(expression, source, sql, dialect)
        if dialect in _FOLDING_DIALECTS and isinstance(expression, (exp.Create, exp.Alter)):
            # Store names as the database folds them, so that `*` reports them so too.
            expression = normalize_identifiers(expression, dialect=read)
        if dialect == "oracle":
            # Oracle `a.x = b.y(+)` outer joins as LEFT JOIN.
            expression = transforms.eliminate_join_marks(expression)
            for select in list(expression.find_all(exp.Select)):
                oracle_hierarchy.connect_by(select)
        _recursive_ctes(expression)
        if dialect == "db2":
            expression = db2.data_change(expression)
        _apply_dialect_semantics(expression, dialect, read, schema)
        catalog_views.replace_catalog_views(expression, dialect)
        _sequence_calls(expression, dialect)
        after = _identity_columns(expression)
        expression, table_after = tables.table_ddl(expression, catalog or tables.Catalog(), dialect)
        after += table_after + _declared_type_columns(expression, dialect)
        before = tables.before_statements(expression, catalog or tables.Catalog())
        output_types = None
        if dialect in ("oracle", "mysql"):
            output_types = _output_types(expression, read, schema)
        statements.extend(_finished(statement, dialect) for statement in before)
        statements.append(
            _finished(
                expression,
                dialect,
                output_types=output_types,
                insert_table=_insert_table(expression),
                column_names=column_names,
            )
        )
        # Column and table comments, indexes and identity sequences change the catalog.
        statements.extend(TranslatedStatement(sql=text, is_ddl=True) for text in after)
    return statements


def _finished(
    expression: exp.Expr,
    dialect: str,
    *,
    output_types: tuple[str | None, ...] | None = None,
    insert_table: str | None = None,
    column_names: tuple[str, ...] | None = None,
) -> TranslatedStatement:
    """
    Generate the DuckDB SQL of a rewritten statement.

    Raises:
        TranslationError: If sqlglot cannot write it for DuckDB.

    """
    if dialect in STATEMENT_TIME_DIALECTS:
        _statement_time(expression, dialect)
    positional: exp.Expr | None = None
    occurrence_names: tuple[str, ...] = ()
    if dialect == "oracle":
        positional, occurrence_names = _by_occurrence(expression)
    try:
        text = expression.sql(TARGET_DIALECT, unsupported_level=ErrorLevel.RAISE)
        positional_sql = (
            positional.sql(TARGET_DIALECT, unsupported_level=ErrorLevel.RAISE)
            if positional is not None
            else None
        )
    except SqlglotError as exc:
        raise TranslationError(f"Cannot translate {dialect} SQL to DuckDB: {exc}") from exc
    return TranslatedStatement(
        sql=text,
        binds=_bind_names_in(expression),
        output_types=output_types,
        positional_sql=positional_sql,
        occurrences=len(occurrence_names),
        occurrence_names=occurrence_names,
        returns_rows=_returns_rows(expression),
        is_dml=isinstance(expression, _DML),
        is_ddl=isinstance(expression, (exp.Create, exp.Alter, exp.Drop, exp.Comment)),
        insert_table=insert_table,
        column_names=column_names,
    )


def _by_occurrence(expression: exp.Expr) -> tuple[exp.Expr | None, tuple[str, ...]]:
    """
    Return a copy with every bind occurrence numbered left to right, and their names.

    python-oracledb binds a list of values "from left to right" and "pays no attention
    to the name of the bind variable": `VALUES (:2, :1)` takes the first value for `:2`,
    and a repeated name takes one value per occurrence. The order comes from each bind's
    position in the source text, which the Oracle parser records; a node copied by a
    rewrite keeps its position, so it takes the same value. Returns (None, ()) when the
    statement has no binds or a position is missing.
    """
    copy = expression.copy()
    nodes = list(copy.find_all(exp.Parameter, exp.Placeholder))
    found = [node.meta.get(BIND_POSITION) for node in nodes]
    positions = [position for position in found if isinstance(position, int)]
    if not nodes or len(positions) != len(nodes):
        return None, ()
    rank = {position: index for index, position in enumerate(sorted(set(positions)), 1)}
    name_at = {position: node.name for node, position in zip(nodes, positions, strict=True)}
    for node, position in zip(nodes, positions, strict=True):
        node.replace(exp.Parameter(this=exp.Literal.number(rank[position])))
    return copy, tuple(name_at[position] for position in sorted(rank))


def _control_action(expression: exp.Expr) -> Control | None:
    """Classify transaction-control statements. A ROLLBACK TO SAVEPOINT is ordinary SQL."""
    if isinstance(expression, exp.Transaction):
        return Control.BEGIN
    if isinstance(expression, exp.Commit):
        return Control.COMMIT
    if isinstance(expression, exp.Rollback) and expression.args.get("savepoint") is None:
        return Control.ROLLBACK
    return None


def _apply_dialect_semantics(
    expression: exp.Expr,
    dialect: str,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Rewrite the few constructs that DuckDB does not express the same way.

    - Oracle `FROM dual` and DB2 `FROM SYSIBM.SYSDUMMY1` are dropped (no such table).
    - Oracle `''` is NULL, and `||` ignores NULL operands (NULL only when both are NULL).
    - Oracle NUMBER, INTEGER and FLOAT keep their range (see `_oracle_types`).
    - Oracle DATE keeps its time of day, and date arithmetic counts days (`_oracle_dates`).
    - Oracle ROWNUM becomes ROW_NUMBER() OVER () (`_oracle_rownum`).
    - T-SQL BIT becomes BOOLEAN (DuckDB BIT is a bit string, not a flag).
    - T-SQL DATALENGTH maps to octet_length of the BLOB cast (same UTF-8 bytes for text).
    - T-SQL `+` with a string literal or text column becomes `||`; numeric `+` is unchanged.
    - PostgreSQL, T-SQL and DB2 integer `/` integer become a truncated BIGINT.
    - T-SQL and DB2 casts to integers truncate (DB2: to decimals too; `_truncating_casts`).
    - DB2 special registers and types: see `polyquack.db2`.
    - T-SQL LIKE is case-insensitive under its default collation, so it becomes ILIKE.
    - T-SQL LEN ignores trailing spaces; T-SQL and DB2 AVG of integers is an integer.
    - Oracle CONCAT treats NULL as ''; GREATEST/LEAST return NULL for any NULL argument.
    """
    _with_ties(expression)
    if dialect in _DATE_LITERALS:
        _date_literals(expression, read, schema, _DATE_LITERALS[dialect])
    if dialect == "oracle":
        _drop_dummy_table(expression, "dual", "")
        # Oracle treats '' as NULL, and || ignores NULL operands (NULL only if both are NULL).
        for literal in list(expression.find_all(exp.Literal)):
            if literal.is_string and literal.this == "":
                literal.replace(exp.Null())
        for pipe in list(expression.find_all(exp.DPipe)):
            empty = exp.Literal.string("")
            joined = exp.DPipe(
                this=exp.Coalesce(this=pipe.this, expressions=[empty.copy()]),
                expression=exp.Coalesce(this=pipe.expression, expressions=[empty.copy()]),
            )
            pipe.replace(exp.Nullif(this=joined, expression=empty.copy()))
        # CONCAT treats NULL as '' too; sqlglot turns it into || after this rewrite.
        for concat in list(expression.find_all(exp.Concat)):
            parts = [
                exp.Coalesce(this=part, expressions=[exp.Literal.string("")])
                for part in concat.expressions
            ]
            joined_parts: exp.Expr = parts[0]
            for part in parts[1:]:
                joined_parts = exp.DPipe(this=joined_parts, expression=part)
            concat.replace(exp.Nullif(this=joined_parts, expression=exp.Literal.string("")))
        # Oracle GREATEST/LEAST return NULL when any argument is NULL (sqlglot marks
        # them as ignoring NULLs, as PostgreSQL does).
        for extreme in expression.find_all(exp.Greatest, exp.Least):
            extreme.set("ignore_nulls", False)
        _oracle_rownum(expression)
        _oracle_to_char(expression, read, schema)
        _oracle_dates(expression, read, schema)
        _oracle_types(expression)
    if dialect == "tsql":
        _tsql_names(expression)
        for extract in list(expression.find_all(exp.Extract)):
            if _is_string_literal(extract.expression):  # DATEPART(year, '2026-01-31')
                extract.set("expression", exp.Cast(this=extract.expression, to=_TIMESTAMP.copy()))
            if extract.name.upper() == "DAYOFWEEK":  # Sunday is 1 (DATEFIRST 7); DuckDB's 0
                extract.replace(exp.Add(this=extract.copy(), expression=exp.Literal.number(1)))
        for object_id in list(expression.find_all(exp.ObjectId)):
            kind = object_id.args.get("expression")
            object_id.replace(catalog_views.object_id(object_id.this, kind))
        # CONVERT(type, value) without a style is a CAST: an error for bad input, where
        # sqlglot's TRY_CAST would give NULL.
        for convert in list(expression.find_all(exp.Convert)):
            if convert.args.get("style") is None and isinstance(convert.this, exp.DataType):
                convert.replace(exp.Cast(this=convert.expression, to=convert.this))
    if dialect in DEFAULT_COLLATION:
        _collations(expression)
    if dialect == "mysql":
        _mysql_upserts(expression)
    if dialect == "oracle" and isinstance(expression, exp.Merge):
        using = expression.args.get("using")
        if isinstance(using, exp.Table) and using.name.lower() == "dual" and not using.db:
            one_row = exp.select(exp.alias_(exp.Literal.number(1), "dummy"))
            expression.set("using", exp.Subquery(this=one_row, alias=exp.TableAlias(this="dual")))
    if dialect in ("tsql", "db2"):
        _truncating_casts(expression, read, schema, decimals=dialect == "db2")
        _blank_padded_comparisons(expression, read, schema)
    if dialect == "db2":
        _drop_dummy_table(expression, "sysdummy1", "sysibm")
        db2.rewrite(
            expression, lambda classes: _typed_pairs(expression, classes, read, schema), schema
        )
        _oracle_to_char(expression, read, schema)
    if dialect in ("postgres", "tsql", "db2"):
        # PostgreSQL, T-SQL and DB2 integer / integer truncate toward zero; DuckDB returns a
        # fraction.
        integer_divs = _operator_flags(expression, exp.Div, read, schema, _both_are_integers)
        divs = list(expression.find_all(exp.Div, bfs=False))
        for div, is_integer in zip(divs, integer_divs, strict=True):
            if is_integer:
                truncated = exp.Anonymous(
                    this="TRUNC",
                    expressions=[exp.Div(this=div.this, expression=div.expression)],
                )
                div.replace(exp.Cast(this=truncated, to=exp.DataType.build("BIGINT")))
    if dialect == "postgres":
        _postgres_extract(expression)
        _postgres_numeric_avg(expression, read, schema)
        # DuckDB reads '1 month -1 day' but not PostgreSQL's '1 month - 1 day'.
        for interval in expression.find_all(exp.Interval):
            text = interval.this
            if interval.args.get("unit") is None and isinstance(text, exp.Literal):
                text.set("this", re.sub(r"([+-])\s+(?=\d)", r"\1", str(text.this)))
    if dialect == "mysql":
        _mysql_semantics(expression)
        _mysql_unix_time(expression)  # after `_mysql_semantics`, which maps TIMESTAMPTZ
        _mysql_decimal_results(expression, read, schema)
    if dialect in ("mysql", "tsql", "db2"):
        _date_arithmetic_keeps_date(expression, read, schema)
    if dialect in ("tsql", "db2"):
        # AVG of integers is an integer, truncated (DB2: of decimals a decimal).
        for avg, typed in _typed_pairs(expression, (exp.Avg,), read, schema):
            if _is_integer_typed(typed.this):
                truncated = exp.Anonymous(this="TRUNC", expressions=[avg.copy()])
                avg.replace(exp.Cast(this=truncated, to=exp.DataType.build("BIGINT")))
            elif dialect == "db2" and (_decimal_scale(typed.this) or 0) > 0:
                # DB2 AVG of a decimal is a decimal (ibm_db gives Decimal).
                avg.replace(exp.Cast(this=avg.copy(), to=exp.DataType.build("DECIMAL(38,16)")))
    if dialect == "tsql":
        # T-SQL BIT is a 0/1 flag that drivers return as bool; DuckDB BIT is a bit string.
        for data_type in list(expression.find_all(exp.DataType)):
            if data_type.this == exp.DataType.Type.BIT:
                data_type.replace(exp.DataType.build("BOOLEAN"))
        # shortcut: T-SQL's default collation is case-insensitive, so LIKE becomes ILIKE;
        # upgrade if a case-sensitive collation must be honoured.
        for like in list(expression.find_all(exp.Like)):
            like.replace(exp.ILike(this=like.this, expression=like.expression))
        for length in expression.find_all(exp.Length):
            length.set("this", exp.Trim(this=length.this, position="TRAILING"))
        for node in list(expression.find_all(exp.Anonymous)):
            if node.name.upper() == "DATALENGTH" and len(node.expressions) == 1:
                node.replace(_byte_length(node.expressions[0]))
        _tsql_output(expression)
        text_adds = _operator_flags(expression, exp.Add, read, schema, _either_is_text)
        adds = list(expression.find_all(exp.Add, bfs=False))
        for add, is_text in zip(adds, text_adds, strict=True):
            if is_text or _is_string_literal(add.this) or _is_string_literal(add.expression):
                add.replace(exp.DPipe(this=add.this, expression=add.expression))


# DuckDB functions, registered by `Connection`, that return the local and the UTC time at
# which the current statement started (as naive TIMESTAMPs).
STATEMENT_NOW: Final = "polyquack_now"
STATEMENT_UTC_NOW: Final = "polyquack_utc_now"

# Dialects whose current-time functions give the time of each statement. DuckDB's give
# the start of the transaction, as PostgreSQL's now() does, so PostgreSQL keeps them.
STATEMENT_TIME_DIALECTS: Final = frozenset({"oracle", "tsql", "mysql", "db2"})

# Current-time functions sqlglot leaves as plain calls, by dialect: local or UTC.
_ANONYMOUS_NOW: Final = {
    "mysql": {"NOW": STATEMENT_NOW, "SYSDATE": STATEMENT_NOW},
    "tsql": {"GETUTCDATE": STATEMENT_UTC_NOW, "SYSUTCDATETIME": STATEMENT_UTC_NOW},
}


def _statement_time(expression: exp.Expr, dialect: str) -> None:
    """
    Give the current-time functions the time of the statement, not of the transaction.

    polyquack always holds a DuckDB transaction open, and DuckDB's CURRENT_TIMESTAMP,
    LOCALTIMESTAMP and CURRENT_DATE are the start of the transaction. Oracle SYSDATE,
    T-SQL GETDATE(), MySQL NOW() and DB2 CURRENT TIMESTAMP are the start of the
    statement, local and without a time zone. DDL is left alone: a column DEFAULT that
    called a polyquack function would make the file unusable without polyquack.
    """
    if isinstance(expression, (exp.Create, exp.Alter)):
        return
    local = exp.Anonymous(this=STATEMENT_NOW)
    utc = exp.Anonymous(this=STATEMENT_UTC_NOW)
    anonymous = _ANONYMOUS_NOW.get(dialect, {})
    timestamps = (exp.CurrentTimestamp, exp.Localtimestamp, exp.Systimestamp)
    for node in list(expression.find_all(exp.Expr)):
        replacement: exp.Expr | None = None
        if isinstance(node, timestamps):
            replacement = local.copy()
        elif isinstance(node, exp.UtcTimestamp):
            replacement = utc.copy()
        elif isinstance(node, exp.CurrentDate):
            replacement = exp.Cast(this=local.copy(), to=exp.DataType.build("DATE"))
        elif isinstance(node, exp.UtcDate):
            replacement = exp.Cast(this=utc.copy(), to=exp.DataType.build("DATE"))
        elif isinstance(node, (exp.CurrentTime, exp.Localtime)):
            replacement = exp.Cast(this=local.copy(), to=exp.DataType.build("TIME"))
        elif isinstance(node, exp.Anonymous) and node.name.upper() in anonymous:
            replacement = exp.Anonymous(this=anonymous[node.name.upper()])
        if replacement is not None:
            node.replace(replacement)


def _recursive_ctes(expression: exp.Expr) -> None:
    """
    Mark a WITH clause recursive when a CTE refers to itself.

    T-SQL, Oracle and DB2 write recursive CTEs without the RECURSIVE keyword DuckDB needs.
    """
    for with_ in expression.find_all(exp.With):
        if with_.args.get("recursive"):
            continue
        for cte in with_.expressions:
            name = cte.alias.lower()
            if any(t.name.lower() == name and not t.db for t in cte.this.find_all(exp.Table)):
                with_.set("recursive", True)
                break


# Dialects that fold unquoted names: Oracle and DB2 to upper case, PostgreSQL to lower.
_FOLDING_DIALECTS: Final = frozenset({"oracle", "db2", "postgres"})


# Integer column types for PostgreSQL's SERIAL types.
_SERIALS: Final = {
    exp.DataType.Type.SMALLSERIAL: "SMALLINT",
    exp.DataType.Type.SERIAL: "INT",
    exp.DataType.Type.BIGSERIAL: "BIGINT",
}


def _identity_columns(expression: exp.Expr) -> list[str]:
    """
    Turn identity and auto-increment columns into a DuckDB sequence and a DEFAULT.

    T-SQL IDENTITY(start, increment), MySQL AUTO_INCREMENT (and the table's
    AUTO_INCREMENT=n), PostgreSQL SERIAL, and GENERATED ... AS IDENTITY (PostgreSQL,
    Oracle, DB2). The sequence is named `<table>_<column>_seq`, as PostgreSQL names a
    SERIAL's. Returns the statements to run after CREATE TABLE: the sequence is created
    afresh (a dropped table leaves its sequence behind) and attached as the column's
    DEFAULT, so that CREATE TABLE still fails first if the table exists.

    GENERATED ALWAYS accepts explicit values here, where the databases reject them.
    """
    if not isinstance(expression, exp.Create) or not isinstance(expression.this, exp.Schema):
        return []
    table = expression.this.this
    if not isinstance(table, exp.Table):
        return []
    properties = expression.args.get("properties")
    table_start: exp.Expr | None = None
    if isinstance(properties, exp.Properties):
        for prop in list(properties.expressions):
            if isinstance(prop, exp.AutoIncrementProperty):
                table_start = prop.this
                prop.pop()
    exists = bool(expression.args.get("exists"))
    statements: list[str] = []
    for column in expression.this.expressions:
        if not isinstance(column, exp.ColumnDef):
            continue
        identity: tuple[exp.Expr | None, exp.Expr | None] | None = None
        for constraint in list(column.constraints):
            kind = constraint.kind
            if isinstance(kind, exp.GeneratedAsIdentityColumnConstraint) and not kind.args.get(
                "expression"
            ):
                identity = (kind.args.get("start"), kind.args.get("increment"))
                constraint.pop()
            elif isinstance(kind, exp.AutoIncrementColumnConstraint):
                identity = (table_start, None)
                constraint.pop()
        data_type = column.args.get("kind")
        if isinstance(data_type, exp.DataType) and data_type.this in _SERIALS:
            column.set("kind", exp.DataType.build(_SERIALS[data_type.this]))
            identity = (None, None)
        if identity is None:
            continue
        start, increment = (part.sql(TARGET_DIALECT) if part else "1" for part in identity)
        sequence = exp.to_identifier(f"{table.name}_{column.name}_seq")
        qualified = exp.Table(this=sequence, db=table.args.get("db")).sql(TARGET_DIALECT)
        if not exists:
            statements.append(f"DROP SEQUENCE IF EXISTS {qualified}")
        statements.append(
            f"CREATE SEQUENCE {'IF NOT EXISTS ' if exists else ''}{qualified} "
            f"START {start} INCREMENT {increment}"
        )
        default = exp.Anonymous(this="nextval", expressions=[exp.Literal.string(qualified)])
        statements.append(
            f"ALTER TABLE {table.sql(TARGET_DIALECT)} ALTER COLUMN "
            f"{column.this.sql(TARGET_DIALECT)} SET DEFAULT {default.sql(TARGET_DIALECT)}"
        )
    return statements


def _insert_table(expression: exp.Expr) -> str | None:
    if not isinstance(expression, exp.Insert):
        return None
    target = expression.this
    table = target.this if isinstance(target, exp.Schema) else target
    return table.name if isinstance(table, exp.Table) else None


# Functions that return the last identity value this connection generated, by dialect,
# and the type the driver returns it as (SQL Server and DB2: a NUMERIC, so a Decimal).
_LAST_IDENTITY: Final = {
    "tsql": ({"SCOPE_IDENTITY", "@@IDENTITY"}, "DECIMAL(38,0)"),
    "mysql": ({"LAST_INSERT_ID"}, "BIGINT"),
    "db2": ({"IDENTITY_VAL_LOCAL"}, "DECIMAL(31,0)"),
}
LAST_IDENTITY: Final = "polyquack_last_identity"

# DuckDB's default collation per dialect, as `Connection` sets it: SQL Server's and
# MySQL's default collations ignore case (MySQL 8's utf8mb4_0900_ai_ci accents too), in
# =, <, IN, LIKE, DISTINCT, GROUP BY and ORDER BY.
DEFAULT_COLLATION: Final = {"tsql": "nocase", "mysql": "nocase.noaccent"}
IDENTITY_DIALECTS: Final = frozenset(_LAST_IDENTITY)


def _sequence_calls(expression: exp.Expr, dialect: str) -> None:
    """
    Map sequence and identity functions to DuckDB.

    NEXT VALUE FOR s (T-SQL, DB2) and Oracle s.NEXTVAL / s.CURRVAL become nextval('s') /
    currval('s'). SCOPE_IDENTITY(), @@IDENTITY, LAST_INSERT_ID() and IDENTITY_VAL_LOCAL()
    become `LAST_IDENTITY`, which `Connection` registers.
    """
    for next_value in list(expression.find_all(exp.NextValueFor)):
        sequence_name = exp.Literal.string(next_value.this.sql(TARGET_DIALECT))
        next_value.replace(exp.Anonymous(this="nextval", expressions=[sequence_name]))
    if dialect == "oracle":
        for column in list(expression.find_all(exp.Column)):
            function = {"NEXTVAL": "nextval", "CURRVAL": "currval"}.get(column.name.upper())
            if function and column.table and not column.this.quoted:
                sequence = exp.Table(this=column.args["table"], db=column.args.get("db"))
                sequence_name = exp.Literal.string(sequence.sql(TARGET_DIALECT))
                column.replace(exp.Anonymous(this=function, expressions=[sequence_name]))
    names, kind = _LAST_IDENTITY.get(dialect, (set(), ""))
    for node in list(expression.find_all(exp.Anonymous, exp.Parameter)):
        if isinstance(node, exp.Parameter):
            # T-SQL @@IDENTITY parses as a parameter of a parameter.
            inner = node.this
            called = f"@@{inner.name}" if isinstance(inner, exp.Parameter) else ""
        else:
            called = node.name
        if called.upper() in names and not (isinstance(node, exp.Anonymous) and node.expressions):
            last = exp.Anonymous(this=LAST_IDENTITY)
            node.replace(exp.Cast(this=last, to=exp.DataType.build(kind)))


def _duckdb_collation(name: str) -> exp.Expr | None:
    """
    Return DuckDB's collation for a SQL Server or MySQL one, or None if unknown.

    Case-sensitive and binary collations (`Latin1_General_CS_AS`, `utf8mb4_bin`) compare
    exactly; `_CI` ones ignore case, and `_AI` ones accents too.
    """
    lowered = name.lower()
    if lowered.endswith(("_bin", "_bin2")) or "_cs" in lowered or lowered == "binary":
        return exp.to_identifier("binary", quoted=True)  # a keyword in DuckDB
    if "_ci" in lowered:
        return exp.var("nocase.noaccent" if "_ai" in lowered else "nocase")
    return None


def _collations(expression: exp.Expr) -> None:
    """Map COLLATE clauses to DuckDB's collations; unknown names are left to fail."""
    for node in expression.find_all(exp.Collate, exp.CollateColumnConstraint):
        key = "expression" if isinstance(node, exp.Collate) else "this"
        collation = _duckdb_collation(node.args[key].name)
        if collation is not None:
            node.set(key, collation)


_TIMESTAMP: Final = exp.DataType.build("TIMESTAMP")


def _with_ties(expression: exp.Expr) -> None:
    """
    TOP n WITH TIES and FETCH FIRST n ROWS WITH TIES as QUALIFY RANK() ... <= n.

    Raises:
        TranslationError: For WITH TIES with an OFFSET, or without ORDER BY.

    """
    for select in list(expression.find_all(exp.Select)):
        limit = select.args.get("limit")
        if not isinstance(limit, (exp.Limit, exp.Fetch)):
            continue
        options = limit.args.get("limit_options")
        if not (isinstance(options, exp.LimitOptions) and options.args.get("with_ties")):
            continue
        order = select.args.get("order")
        if not isinstance(order, exp.Order) or select.args.get("offset"):
            raise TranslationError("WITH TIES is supported with ORDER BY and without OFFSET")
        count: exp.Expr = limit.args["count"] if isinstance(limit, exp.Fetch) else limit.expression
        rank = exp.Window(this=exp.Anonymous(this="RANK"), order=order.copy())
        condition: exp.Expr = exp.LTE(this=rank, expression=count.copy())
        qualify = select.args.get("qualify")
        if isinstance(qualify, exp.Qualify):
            condition = exp.and_(qualify.this, condition)
        select.set("qualify", exp.Qualify(this=condition))
        select.set("limit", None)


_MONTHS: Final = {
    name: number
    for number, name in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1
    )
}
_ORACLE_DATE: Final = re.compile(r"\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}|\d{2})\s*")
_TSQL_DATE: Final = re.compile(
    r"\s*(\d{4})(\d{2})(\d{2})(?:[ T](\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?))?\s*"
)


def _oracle_date_text(text: str) -> str | None:
    """'31-JAN-26' as Oracle's default NLS_DATE_FORMAT (DD-MON-RR) reads it, in ISO form."""
    match = _ORACLE_DATE.fullmatch(text)
    if match is None or match.group(2).upper() not in _MONTHS:
        return None
    year = int(match.group(3))
    if len(match.group(3)) == 2:
        year += 2000 if year < 50 else 1900  # RR (in a year ending in 00-49, as now)
    return f"{year:04d}-{_MONTHS[match.group(2).upper()]:02d}-{int(match.group(1)):02d}"


def _tsql_date_text(text: str) -> str | None:
    """'20260131' (and '20260131 10:20:30'), SQL Server's unseparated form, in ISO form."""
    match = _TSQL_DATE.fullmatch(text)
    if match is None:
        return None
    date = f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return f"{date} {match.group(4)}" if match.group(4) else date


# Date strings DuckDB does not read, by dialect: the parser that rewrites them in ISO form.
_DATE_LITERALS: Final = {"oracle": _oracle_date_text, "tsql": _tsql_date_text}


def _date_literals(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
    parse: Callable[[str], str | None],
) -> None:
    """
    Rewrite date strings in the dialect's own form where they meet a date or timestamp.

    In casts, comparisons with a date or timestamp, and the values INSERT and UPDATE write
    to date and timestamp columns.
    """

    def fix(node: exp.Expr) -> None:
        if isinstance(node, exp.Literal) and node.is_string:
            iso = parse(str(node.this))
            if iso is not None:
                node.replace(exp.Literal.string(iso))

    for cast in list(expression.find_all(exp.Cast)):
        if cast.args["to"].is_type(*exp.DataType.TEMPORAL_TYPES):
            fix(cast.this)
    classes = (exp.EQ, exp.NEQ, exp.LT, exp.GT, exp.LTE, exp.GTE, exp.Between, exp.In)
    for node, typed in _typed_pairs(expression, classes, read, schema):
        operands = [node.this, *node.expressions]
        typed_operands = [typed.this, *typed.expressions]
        if isinstance(node, exp.Between):
            operands, typed_operands = (
                [node.this, node.args["low"], node.args["high"]],
                [typed.this, typed.args["low"], typed.args["high"]],
            )
        elif not isinstance(node, exp.In):
            operands = [node.this, node.expression]
            typed_operands = [typed.this, typed.expression]
        if any(_is_datetime(t) for t in typed_operands):
            for operand in operands:
                fix(operand)
    _date_literal_writes(expression, schema or {}, fix)


def _date_literal_writes(
    expression: exp.Expr,
    schema: Mapping[str, Mapping[str, str]],
    fix: Callable[[exp.Expr], None],
) -> None:
    """Fix date strings that INSERT VALUES and UPDATE SET write to date columns."""
    if not isinstance(expression, (exp.Insert, exp.Update)):
        return
    target = expression.this
    table = target.this if isinstance(target, exp.Schema) else target
    if not isinstance(table, exp.Table):
        return
    types = next((cols for name, cols in schema.items() if name.lower() == table.name.lower()), {})
    dated = {
        column.lower()
        for column, kind in types.items()
        if kind.upper().startswith(("DATE", "TIMESTAMP", "DATETIME"))
    }
    if not dated:
        return
    if isinstance(expression, exp.Update):
        for assignment in expression.expressions:
            if isinstance(assignment, exp.EQ) and assignment.this.name.lower() in dated:
                fix(assignment.expression)
        return
    names = (
        [column.name for column in target.expressions]
        if isinstance(target, exp.Schema)
        else list(types)
    )
    source = expression.expression
    if isinstance(source, exp.Values):
        for row in source.expressions:
            for name, value in zip(names, list(row.expressions), strict=False):
                if name.lower() in dated:
                    fix(value)


def _mysql_unix_time(expression: exp.Expr) -> None:
    """
    UNIX_TIMESTAMP and FROM_UNIXTIME in the session's time zone, as MySQL has them.

    UNIX_TIMESTAMP(d) reads `d` as local time (DuckDB: as UTC), and FROM_UNIXTIME(n) gives
    a local datetime without a time zone.
    """
    for node in list(expression.find_all(exp.Anonymous)):
        if node.name.upper() != "UNIX_TIMESTAMP" or len(node.expressions) > 1:
            continue
        moment = node.expressions[0] if node.expressions else exp.CurrentTimestamp()
        local = exp.Cast(
            this=exp.Cast(this=moment, to=_TIMESTAMP.copy()), to=exp.DataType.build("TIMESTAMPTZ")
        )
        seconds = exp.Anonymous(this="epoch", expressions=[local])
        node.replace(exp.Cast(this=seconds, to=exp.DataType.build("BIGINT")))
    for from_unix in list(expression.find_all(exp.UnixToTime)):
        from_unix.replace(exp.Cast(this=from_unix.copy(), to=_TIMESTAMP.copy()))


def _tsql_if(expression: exp.Expr) -> exp.Expr:
    """
    Turn the IF of table scripts into DROP ... IF EXISTS or CREATE ... IF NOT EXISTS.

    `IF OBJECT_ID('t') IS NOT NULL DROP TABLE t` and `IF EXISTS (...) DROP ...` drop if
    the object exists; `IF OBJECT_ID('t') IS NULL CREATE ...` and `IF NOT EXISTS (...)
    CREATE ...` create if it does not. The condition is taken to test that object.

    Raises:
        TranslationError: For any other IF (T-SQL control flow is not supported).

    """
    if not isinstance(expression, exp.IfBlock):
        return expression
    body = expression.args.get("true")
    statements = body.expressions if isinstance(body, exp.Block) else [body]
    condition = expression.this
    negated = isinstance(condition, exp.Not)
    test = condition.this if negated else condition
    exists: bool | None = None
    if isinstance(test, exp.Exists):
        exists = not negated
    elif isinstance(test, exp.Is) and isinstance(test.this, exp.ObjectId):
        exists = negated  # OBJECT_ID(...) IS NOT NULL: it exists
    if len(statements) == 1 and not expression.args.get("false") and exists is not None:
        statement = statements[0]
        if isinstance(statement, exp.Drop) and exists:
            statement.set("exists", True)
            return statement
        if isinstance(statement, exp.Create) and not exists:
            statement.set("exists", True)
            return statement
    raise TranslationError(
        "T-SQL IF is supported only around one DROP (IF OBJECT_ID(...) IS NOT NULL, "
        "IF EXISTS (...)) or one CREATE (IF OBJECT_ID(...) IS NULL, IF NOT EXISTS (...))"
    )


def _tsql_names(expression: exp.Expr) -> None:
    """
    Map SQL Server's schema and temporary-table names to DuckDB's.

    `dbo` is SQL Server's default schema, so `dbo.t` and `[db].[dbo].[t]` are `t`. A table
    named `#t` (or `##t`) is temporary: CREATE TABLE #t creates a DuckDB TEMP table. The
    CLUSTERED / NONCLUSTERED of keys only changes storage, and VARCHAR(MAX) is VARCHAR.
    """
    for data_type in expression.find_all(exp.DataType):
        if any(param.name.upper() == "MAX" for param in data_type.expressions):
            data_type.set("expressions", [])  # VARCHAR(MAX): DuckDB text has no length
    for table in expression.find_all(exp.Table):
        if table.db.lower() == "dbo":
            table.set("db", None)
            table.set("catalog", None)
    if isinstance(expression, exp.Create) and isinstance(expression.this, exp.Schema):
        table = expression.this.this
        if isinstance(table, exp.Table) and table.name.startswith("#"):
            properties = expression.args.get("properties") or exp.Properties(expressions=[])
            properties.append("expressions", exp.TemporaryProperty())
            expression.set("properties", properties)
    clustering = (exp.ClusteredColumnConstraint, exp.NonClusteredColumnConstraint)
    markers = {kind.__name__ for kind in clustering}
    for constraint in list(expression.find_all(exp.ColumnConstraint)):
        if isinstance(constraint.kind, exp.Var) and constraint.kind.name in markers:
            constraint.pop()  # `id INT PRIMARY KEY CLUSTERED`
    for node in list(expression.find_all(*clustering)):
        columns = [c.this if isinstance(c, exp.Ordered) else c for c in node.this]
        parent = node.parent
        if isinstance(parent, exp.UniqueColumnConstraint):  # UNIQUE CLUSTERED (a, b)
            node.replace(exp.Schema(expressions=columns))
        elif isinstance(parent, exp.Constraint):  # CONSTRAINT k PRIMARY KEY CLUSTERED (a)
            for item in list(parent.expressions):
                if isinstance(item, exp.PrimaryKeyColumnConstraint):
                    item.replace(exp.PrimaryKey(expressions=columns))
            node.pop()


def _mysql_upserts(expression: exp.Expr) -> None:
    """
    MySQL upserts in DuckDB's forms.

    `ON DUPLICATE KEY UPDATE c = VALUES(c)` (or `AS new ... c = new.c`) becomes
    `ON CONFLICT DO UPDATE SET c = excluded.c`; INSERT IGNORE becomes INSERT OR IGNORE;
    REPLACE INTO (parsed by `MySQLPlaceholders`) is INSERT OR REPLACE.
    """
    if not isinstance(expression, exp.Insert):
        return
    if expression.args.get("ignore"):
        expression.set("ignore", None)
        expression.set("alternative", "IGNORE")
    conflict = expression.args.get("conflict")
    if not isinstance(conflict, exp.OnConflict) or not conflict.args.get("duplicate"):
        return
    source = expression.expression
    alias = source.alias if source is not None else ""
    if alias:
        source.set("alias", None)  # `VALUES (...) AS new`
    for node in list(conflict.find_all(exp.Anonymous, exp.Column)):
        if isinstance(node, exp.Anonymous) and node.name.upper() == "VALUES":
            node.replace(exp.column(node.expressions[0].name, table="excluded"))
        elif isinstance(node, exp.Column) and alias and node.table.lower() == alias.lower():
            node.set("table", exp.to_identifier("excluded"))
    conflict.set("duplicate", False)
    conflict.set("action", exp.var("DO UPDATE"))


_COMPARISONS: Final = (exp.EQ, exp.NEQ, exp.LT, exp.GT, exp.LTE, exp.GTE)


def _blank_padded_comparisons(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Compare text ignoring trailing blanks, as SQL Server and DB2 do: 'a' = 'a  '.

    They compare as if the shorter value were padded with blanks (MySQL 8 and PostgreSQL
    do not; Oracle only for CHAR).

    Both sides of a text comparison lose their trailing blanks; a bind value counts as
    text when the other side is text.
    """
    classes = (*_COMPARISONS, exp.In, exp.Between)
    for node, typed in _typed_pairs(expression, classes, read, schema):
        if isinstance(node, exp.In):
            if not node.expressions:
                continue  # IN (subquery): its values cannot be trimmed here
            sides = [node.this, *node.expressions]
            typed_sides = [typed.this, *typed.expressions]
        else:
            keys = (
                ("this", "low", "high") if isinstance(node, exp.Between) else ("this", "expression")
            )
            sides = [node.args[key] for key in keys]
            typed_sides = [typed.args[key] for key in keys]
        text = [_is_text_typed(side) for side in typed_sides]
        if any(text) and all(t or _is_bind(s) for t, s in zip(text, sides, strict=True)):
            for side in sides:
                side.replace(exp.Trim(this=side.copy(), position="TRAILING"))


def _is_bind(node: exp.Expr) -> bool:
    return isinstance(node, (exp.Placeholder, exp.Parameter))


def _truncating_casts(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
    *,
    decimals: bool,
) -> None:
    """
    Truncate casts of fractional numbers to integers and, with `decimals`, to fewer decimals.

    DuckDB rounds. SQL Server and DB2 truncate `CAST(2.7 AS INT)` to 2; DB2 also truncates
    `CAST(1.25 AS DECIMAL(3,1))` to 1.2, where SQL Server rounds to 1.3 as DuckDB does.
    """
    for node, typed in _typed_pairs(expression, (exp.Cast, exp.Convert), read, schema):
        # CAST(value AS type), TRY_CAST, and T-SQL CONVERT(type, value).
        key = "expression" if isinstance(node, exp.Convert) else "this"
        value, typed_value = node.args[key], typed.args[key]
        target = node.this if isinstance(node, exp.Convert) else node.args["to"]
        source = typed_value.type
        if source is None or not source.is_type(*exp.DataType.REAL_TYPES):
            continue
        if _is_integer_typed(typed_value) or not isinstance(target, exp.DataType):
            continue
        if target.is_type(*exp.DataType.INTEGER_TYPES):
            node.set(key, exp.Anonymous(this="TRUNC", expressions=[value]))
        elif decimals and target.is_type(exp.DataType.Type.DECIMAL):
            scale = target.expressions[1].name if len(target.expressions) > 1 else "0"
            digits = exp.Literal.number(scale)
            node.set(key, exp.Anonymous(this="TRUNC", expressions=[value, digits]))


def _drop_dummy_table(expression: exp.Expr, name: str, db: str) -> None:
    """Drop `FROM <db>.<name>`, a one-row table DuckDB does not have (Oracle dual)."""
    for select in expression.find_all(exp.Select):
        from_clause = select.args.get("from_")
        if (
            isinstance(from_clause, exp.From)
            and isinstance(from_clause.this, exp.Table)
            and from_clause.this.name.lower() == name
            and from_clause.this.db.lower() == db
            and not select.args.get("joins")
        ):
            select.set("from_", None)


def _oracle_types(expression: exp.Expr) -> None:
    """
    Map Oracle numeric types to DuckDB types with the same range.

    - NUMBER without precision -> DECIMAL(38,10) (DuckDB's bare DECIMAL is DECIMAL(18,3)).
    - NUMBER(*,s) -> DECIMAL(38,s).
    - INTEGER, INT, SMALLINT are NUMBER(38) in Oracle -> DECIMAL(38,0) (DuckDB INT is 32-bit).
    FLOAT is handled by `_declared_type_columns`.
    """
    integer_types = {exp.DataType.Type.INT, exp.DataType.Type.SMALLINT}
    for data_type in list(expression.find_all(exp.DataType)):
        params = [param.sql() for param in data_type.expressions]
        if data_type.this == exp.DataType.Type.DECIMAL:
            if not params:
                data_type.replace(exp.DataType.build(ORACLE_NUMBER))
            elif params[0] == "*":
                scale = params[1] if len(params) > 1 else "0"
                data_type.replace(exp.DataType.build(f"DECIMAL(38,{scale})"))
        elif data_type.this in integer_types:
            data_type.replace(exp.DataType.build("DECIMAL(38,0)"))


def _declared_type_columns(expression: exp.Expr, dialect: str) -> list[str]:
    """
    Store types DuckDB cannot express, and return statements that record them per column.

    - MySQL BIT(n) -> UBIGINT. DuckDB's BIT is a bit string with no declared width, while
      pymysql returns BIT(n) values as big-endian bytes of ceil(n / 8). In CREATE TABLE a
      CHECK keeps values below 2**n, as MySQL's strict mode does.
    - Oracle FLOAT -> DOUBLE (DuckDB FLOAT is 32-bit). Oracle FLOAT is a NUMBER subtype:
      read directly it is a float, but unlike BINARY_DOUBLE it does not make computed
      values floats, so the column is marked to tell the two apart.
    - DB2 CHAR(n) -> VARCHAR: `db2.rewrite` pads the values written to it to n blanks.
    - Oracle DATE -> TIMESTAMP: an Oracle DATE has a time of day, and python-oracledb
      returns a datetime. The mark keeps DATE arithmetic (`d - d` is a number of days)
      apart from TIMESTAMP arithmetic (an interval). CAST(... AS DATE) becomes TIMESTAMP.

    The declared type is kept in a column comment, which `Connection` reads back.
    """
    if dialect == "mysql":
        kinds = {exp.DataType.Type.BIT}
    elif dialect == "oracle":
        kinds = {exp.DataType.Type.FLOAT, exp.DataType.Type.DATE}
    elif dialect == "db2":
        kinds = {exp.DataType.Type.CHAR}
    else:
        return []
    table: exp.Expr | None = None
    if isinstance(expression, exp.Create) and isinstance(expression.this, exp.Schema):
        table = expression.this.this
    elif isinstance(expression, exp.Alter):
        table = expression.this
    comments: list[str] = []
    for data_type in list(expression.find_all(exp.DataType)):
        if data_type.this not in kinds:
            continue
        column = data_type.parent
        width = 64
        if data_type.this == exp.DataType.Type.CHAR:
            if not isinstance(column, exp.ColumnDef):
                continue  # CAST(... AS CHAR(n)) is padded by `db2.rewrite`
            length = data_type.expressions[0].sql() if data_type.expressions else "1"
            data_type.replace(exp.DataType.build("VARCHAR"))
            declared = f"CHAR({length})"
        elif data_type.this == exp.DataType.Type.FLOAT:
            data_type.replace(exp.DataType.build("DOUBLE"))
            declared = "FLOAT"
        elif data_type.this == exp.DataType.Type.DATE:
            data_type.replace(exp.DataType.build("TIMESTAMP"))
            declared = "DATE"
        else:
            width = int(data_type.expressions[0].sql()) if data_type.expressions else 1
            data_type.replace(exp.DataType(this=exp.DataType.Type.UBIGINT))
            declared = f"BIT({width})"
        if isinstance(column, exp.ColumnDef) and isinstance(table, exp.Table):
            # DuckDB cannot add a column with a CHECK, so ALTER TABLE skips the limit.
            if width < 64 and isinstance(expression, exp.Create):
                check = exp.LT(
                    this=exp.column(column.name), expression=exp.Literal.number(1 << width)
                )
                column.append(
                    "constraints",
                    exp.ColumnConstraint(kind=exp.CheckColumnConstraint(this=check)),
                )
            comments.append(
                f"COMMENT ON COLUMN {table.sql(TARGET_DIALECT)}.{column.this.sql(TARGET_DIALECT)}"
                f" IS '{COMMENT_PREFIX}{declared}'"
            )
    return comments


def _output_types(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> tuple[str | None, ...] | None:
    """
    Trace each result column of a query to the declared type it comes from.

    A plain table column gives its declared type, also through subqueries, CTEs and
    `UNION` (when both sides agree). A CAST gives its target type, `MIN`/`MAX` keep the
    type of their argument except for decimals (Oracle returns those as computed
    numbers), and a MySQL bit literal gives `BITSTRING(n)`. Anything else is computed
    (None). Returns None when the columns cannot be traced (for example an unknown star).
    """
    if not isinstance(expression, exp.Query):
        return None
    declared = {
        table.lower(): {column.lower(): kind for column, kind in columns.items()}
        for table, columns in (schema or {}).items()
    }
    typing_schema = _typing_schema(schema, read)
    try:
        typed = qualify(
            expression.copy(),
            schema=typing_schema,
            dialect=read,
            validate_qualify_columns=False,
        )
        root = build_scope(typed)
    except SqlglotError:
        return None
    if root is None:
        return None
    return _scope_types(root, declared, depth=0)


_MAX_TRACE_DEPTH: Final = 20


def _scope_types(
    scope: Scope, declared: Mapping[str, Mapping[str, str]], depth: int
) -> tuple[str | None, ...] | None:
    if depth > _MAX_TRACE_DEPTH:
        return None
    query = scope.expression
    if isinstance(query, exp.SetOperation):
        if len(scope.set_operation_scopes) != 2:
            return None
        left = _scope_types(scope.set_operation_scopes[0], declared, depth + 1)
        right = _scope_types(scope.set_operation_scopes[1], declared, depth + 1)
        if left is None or right is None or len(left) != len(right):
            return None
        return tuple(a if a == b else None for a, b in zip(left, right, strict=True))
    if not isinstance(query, exp.Select):
        return None
    types: list[str | None] = []
    for projection in query.selects:
        node = projection.unalias()
        if isinstance(node, exp.Star) or (isinstance(node, exp.Column) and node.is_star):
            return None
        types.append(_node_type(node, scope, declared, depth))
    return tuple(types)


def _node_type(
    node: exp.Expr, scope: Scope, declared: Mapping[str, Mapping[str, str]], depth: int
) -> str | None:
    if isinstance(node, exp.Cast):
        return node.to.sql(TARGET_DIALECT).replace(" ", "")
    if isinstance(node, exp.BitString):
        return f"BITSTRING({len(node.this)})"
    if isinstance(node, (exp.Max, exp.Min)):
        inner = _node_type(node.this, scope, declared, depth)
        return None if inner is None or inner.startswith("DECIMAL") else inner
    if not isinstance(node, exp.Column):
        return _computed_type(node, scope, declared, depth)
    source = scope.sources.get(node.table)
    if isinstance(source, exp.Table):
        return declared.get(source.name.lower(), {}).get(node.name.lower())
    if isinstance(source, Scope):
        inner_types = _scope_types(source, declared, depth + 1)
        names = _output_names(source)
        if inner_types is None or names is None or len(names) != len(inner_types):
            return None
        wanted = node.name.lower()
        matches = [kind for name, kind in zip(names, inner_types, strict=True) if name == wanted]
        return matches[0] if len(matches) == 1 else None
    return None


def _computed_type(
    node: exp.Expr, scope: Scope, declared: Mapping[str, Mapping[str, str]], depth: int
) -> str | None:
    """
    Return DOUBLE for a computed value that a binary double takes part in, else None.

    Oracle's numeric precedence makes `f + 1`, `SUM(f)` and `COALESCE(f, 0)` a
    BINARY_DOUBLE. COUNT is a number whatever it counts.
    """
    if isinstance(node, exp.Count):
        return None
    for inner in node.find_all(exp.Column, exp.Cast):
        if _nested_in(inner, node, (exp.Count, exp.Subquery)):
            continue
        if _node_type(inner, scope, declared, depth) == "DOUBLE":
            return "DOUBLE"
    return None


def _nested_in(inner: exp.Expr, outer: exp.Expr, kinds: tuple[type[exp.Expr], ...]) -> bool:
    """Whether a node of `kinds` lies between `inner` and `outer` (both excluded)."""
    parent = inner.parent
    while parent is not None and parent is not outer:
        if isinstance(parent, kinds):
            return True
        parent = parent.parent
    return False


def _output_names(scope: Scope) -> list[str] | None:
    """Lower-cased output column names of a scope (a set operation uses its left side)."""
    while isinstance(scope.expression, exp.SetOperation):
        if not scope.set_operation_scopes:
            return None
        scope = scope.set_operation_scopes[0]
    if not isinstance(scope.expression, exp.Select):
        return None
    return [projection.alias_or_name.lower() for projection in scope.expression.selects]


def _byte_length(value: exp.Expr) -> exp.Expr:
    """Bytes of a value: a BLOB's length, or the UTF-8 length of its text."""
    return _template(
        "CASE TYPEOF(:x) WHEN 'BLOB' THEN OCTET_LENGTH(CAST(:x AS BLOB)) "
        "ELSE OCTET_LENGTH(ENCODE(CAST(:x AS VARCHAR))) END",
        x=value,
    )


def _mysql_semantics(expression: exp.Expr) -> None:
    """
    Rewrite MySQL constructs DuckDB reads differently.

    - TIMESTAMP is naive in pymysql; sqlglot makes it TIMESTAMPTZ (local time zone).
    - LIMIT 18446744073709551615 is MySQL's way to write OFFSET without a limit.
    - GROUP BY ... WITH ROLLUP becomes GROUP BY ROLLUP(...).
    - LENGTH counts bytes (CHAR_LENGTH counts characters).
    """
    for data_type in list(expression.find_all(exp.DataType)):
        if data_type.this == exp.DataType.Type.TIMESTAMPTZ:
            data_type.replace(exp.DataType.build("TIMESTAMP"))
    for limit in list(expression.find_all(exp.Limit)):
        count = limit.expression
        if isinstance(count, exp.Literal) and count.is_int and int(count.this) >= 2**63 - 1:
            limit.pop()
    for group in expression.find_all(exp.Group):
        if group.args.get("rollup") and group.expressions:
            group.set("rollup", None)
            group.set("expressions", [exp.Rollup(expressions=list(group.expressions))])
    for length in list(expression.find_all(exp.Length)):
        if length.args.get("binary"):
            length.replace(_byte_length(length.this))


_DATE_UNITS: Final = frozenset({"DAY", "DAYS", "WEEK", "WEEKS", "MONTH", "MONTHS", "QUARTER",
                                "QUARTERS", "YEAR", "YEARS", "D", "DD", "WK", "WW", "M", "MM",
                                "Q", "QQ", "YY", "YYYY"})  # fmt: skip


def _postgres_extract(expression: exp.Expr) -> None:
    """
    Return PostgreSQL's types and fractions: EXTRACT is numeric, DATE_PART is a float.

    PostgreSQL's SECOND and EPOCH include fractions of a second (DuckDB's SECOND does
    not); psycopg returns numeric as Decimal and double precision as float.
    """
    for node in list(expression.find_all(exp.Extract)):
        field = node.this.name.upper() if isinstance(node.this, exp.Expr) else ""
        value = node.expression
        if field in ("SECOND", "SECONDS"):
            part = _template("(DATE_PART('microseconds', :x) / 1000000)", x=value)
            scale = 6
        elif field == "EPOCH":
            part = _template("EPOCH(:x)", x=value)
            scale = 6
        else:
            part = node.copy()
            scale = 3 if field in ("MILLISECOND", "MILLISECONDS") else 0
        target = "DOUBLE" if node.args.get("date_part") else f"DECIMAL(38,{scale})"
        node.replace(exp.Cast(this=part, to=exp.DataType.build(target)))


def _postgres_numeric_avg(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Return PostgreSQL's numeric AVG of exact numbers (psycopg gives Decimal).

    DuckDB's AVG is a float, and its decimal division too, so the average of integers is
    computed exactly to 20 decimals (rounded half away from zero, as PostgreSQL rounds).
    """
    for node, typed in _typed_pairs(expression, (exp.Avg,), read, schema):
        scale = _decimal_scale(typed.this)
        if scale is None:
            continue
        if scale == 0:
            node.replace(
                _template(
                    "(CAST(SIGN(SUM(:x)) * ((ABS(CAST(SUM(:x) AS HUGEINT)) * 200000000000000000000"
                    " + COUNT(:x)) // NULLIF(2 * COUNT(:x), 0)) AS DECIMAL(38,0))"
                    " * CAST('0.00000000000000000001' AS DECIMAL(21,20)))",
                    x=node.this,
                )
            )
        else:
            node.replace(exp.Cast(this=node.copy(), to=exp.DataType.build("DECIMAL(38,16)")))


def _decimal_scale(node: exp.Expr) -> int | None:
    """Scale of an exact numeric (integer or DECIMAL) type, or None for other types."""
    if isinstance(node, exp.Literal) and not node.is_string:
        text = str(node.this).lower()
        if "e" not in text:  # 7.0 is an exact DECIMAL literal, 7e0 a float
            return len(text.partition(".")[2])
    node_type = node.type
    if node_type is None:
        return None
    if node_type.this in exp.DataType.INTEGER_TYPES:
        return 0
    if node_type.this == exp.DataType.Type.DECIMAL:
        params = node_type.expressions
        return int(params[1].sql()) if len(params) > 1 else 0
    return None


def _mysql_decimal_results(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Return DECIMAL where MySQL does (pymysql gives Decimal).

    `/` of exact numbers has the dividend's scale plus 4 (div_precision_increment); SUM
    of exact numbers keeps their scale; AVG adds 4. Floats stay floats.
    """
    for node, typed in _typed_pairs(expression, (exp.Div, exp.Sum, exp.Avg), read, schema):
        if isinstance(node, exp.Div):
            left, right = _decimal_scale(typed.this), _decimal_scale(typed.expression)
            scale = None if left is None or right is None else left + 4
        else:
            arg = _decimal_scale(typed.this)
            scale = None if arg is None else arg + (4 if isinstance(node, exp.Avg) else 0)
        if scale is not None:
            node.replace(
                exp.Cast(this=node.copy(), to=exp.DataType.build(f"DECIMAL(38,{min(scale, 30)})"))
            )


def _date_arithmetic_keeps_date(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Keep a DATE a DATE when days or longer are added (MySQL DATE_ADD, T-SQL DATEADD).

    DuckDB's DATE + INTERVAL is a TIMESTAMP; MySQL, T-SQL and DB2 return a DATE.
    """
    classes = (exp.DateAdd, exp.DateSub, exp.Add, exp.Sub)
    for node, typed in _typed_pairs(expression, classes, read, schema):
        if isinstance(node, (exp.DateAdd, exp.DateSub)):
            date, unit = typed.this, node.text("unit")
        elif isinstance(node.expression, exp.Interval):
            date, unit = typed.this, node.expression.text("unit")
        elif isinstance(node, exp.Add) and isinstance(node.this, exp.Interval):
            date, unit = typed.expression, node.this.text("unit")  # INTERVAL 3 DAY + d
        else:
            continue
        date_type = date.type
        if (
            date_type is not None
            and date_type.this == exp.DataType.Type.DATE
            and unit.upper() in _DATE_UNITS
        ):
            node.replace(exp.Cast(this=node.copy(), to=exp.DataType.build("DATE")))


def _tsql_output(expression: exp.Expr) -> None:
    """
    Turn T-SQL OUTPUT into RETURNING: `inserted.c` and `deleted.c` become `c`.

    Raises:
        TranslationError: For `deleted.c` in an UPDATE (RETURNING has only new values)
            and for OUTPUT ... INTO.

    """
    returning = expression.args.get("returning")
    if not isinstance(returning, exp.Returning):
        return
    if returning.args.get("into"):  # sqlglot stores False when there is no INTO
        raise TranslationError("T-SQL OUTPUT ... INTO is not supported")
    for column in list(returning.find_all(exp.Column)):
        table = column.table.lower()
        if table == "deleted" and isinstance(expression, exp.Update):
            raise TranslationError(
                "T-SQL OUTPUT deleted.<column> in an UPDATE is not supported "
                "(only the new values can be returned)"
            )
        if table in ("inserted", "deleted"):
            column.replace(exp.Star() if column.is_star else exp.column(column.name))


def _oracle_rownum(expression: exp.Expr) -> None:
    """
    Rewrite Oracle's ROWNUM on each query level.

    ROWNUM counts the rows that pass WHERE, in the order they are read, before ORDER BY:
    DuckDB's ROW_NUMBER() OVER () in the select list, and in QUALIFY for a WHERE filter.
    Oracle only counts a row that passes, so a filter keeps the rows up to the first one
    that fails: `ROWNUM <= n` and `ROWNUM < n` keep a prefix, `ROWNUM = 1` keeps one row,
    `ROWNUM = 2` and `ROWNUM > 1` keep none.

    With GROUP BY or aggregates, Oracle filters the rows before grouping: the filter
    moves into a subquery over the single table (`_filter_before_grouping`).

    Raises:
        TranslationError: For ROWNUM filters this cannot express: combined with OR, a
            comparison other than <, <=, =, >, >=, or with GROUP BY or aggregates over
            more than one table.

    """
    for select in list(expression.find_all(exp.Select)):
        if not any(_is_rownum(column, select) for column in select.find_all(exp.Column)):
            continue
        where = select.args.get("where")
        kept: list[exp.Expr] = []
        filters: list[exp.Expr] = []
        if isinstance(where, exp.Where):
            condition = where.this
            conjuncts = list(condition.flatten()) if isinstance(condition, exp.And) else [condition]
            for conjunct in conjuncts:
                if any(_is_rownum(column, select) for column in conjunct.find_all(exp.Column)):
                    filters.append(_rownum_filter(conjunct, select))
                else:
                    kept.append(conjunct)
        if filters:
            has_aggregate = any(
                node.find_ancestor(exp.Select) is select and not node.find_ancestor(exp.Window)
                for node in select.find_all(exp.AggFunc)
            )
            where_clause = exp.Where(this=exp.and_(*kept)) if kept else None
            qualify_clause = exp.Qualify(this=exp.and_(*filters))
            if select.args.get("group") is not None or has_aggregate:
                _filter_before_grouping(select, where_clause, qualify_clause)
            else:
                select.set("where", where_clause)
                select.set("qualify", qualify_clause)
        for column in list(select.find_all(exp.Column)):
            if _is_rownum(column, select):
                column.replace(_row_number())


def _filter_before_grouping(
    select: exp.Select, where: exp.Where | None, qualify: exp.Qualify
) -> None:
    """Filter the single table of a grouping query in a subquery that keeps its name."""
    source = select.args.get("from_")
    table = source.this if isinstance(source, exp.From) else None
    if not isinstance(table, exp.Table) or select.args.get("joins"):
        raise TranslationError(
            "ROWNUM in WHERE of a query with GROUP BY or aggregates is only supported for "
            "a single table (Oracle filters the rows before grouping); filter in a subquery"
        )
    name = table.alias_or_name
    inner = exp.Select(
        expressions=[exp.Star()],
        from_=exp.From(this=table.copy()),
        where=where,
        qualify=qualify,
    )
    select.set(
        "from_",
        exp.From(this=exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(name)))),
    )
    select.set("where", None)


def _is_rownum(column: exp.Column, select: exp.Select) -> bool:
    """Whether `column` is an unqualified ROWNUM of this query level."""
    return (
        not column.table
        and column.name.upper() == "ROWNUM"
        and column.find_ancestor(exp.Select) is select
    )


def _row_number() -> exp.Expr:
    return _template("ROW_NUMBER() OVER ()")


_FLIPPED: Final[dict[type[exp.Expr], type[exp.Expr]]] = {
    exp.LT: exp.GT,
    exp.LTE: exp.GTE,
    exp.GT: exp.LT,
    exp.GTE: exp.LTE,
    exp.EQ: exp.EQ,
}


def _rownum_filter(conjunct: exp.Expr, select: exp.Select) -> exp.Expr:
    """Turn one `ROWNUM <op> n` WHERE condition into its QUALIFY condition."""
    comparison = conjunct.unnest()
    if type(comparison) in _FLIPPED and isinstance(comparison, exp.Binary):
        left, right = comparison.this, comparison.expression
        op: type[exp.Expr] | None
        n: exp.Expr | None
        if isinstance(left, exp.Column) and _is_rownum(left, select):
            op, n = type(comparison), right
        elif isinstance(right, exp.Column) and _is_rownum(right, select):
            op, n = _FLIPPED[type(comparison)], left
        else:
            op, n = None, None
        if (
            op is not None
            and n is not None
            and not any(_is_rownum(column, select) for column in n.find_all(exp.Column))
        ):
            if op is exp.LTE:
                return _template("ROW_NUMBER() OVER () <= :n", n=n)
            if op is exp.LT:
                return _template("ROW_NUMBER() OVER () < :n", n=n)
            if op is exp.EQ:
                return _template("(ROW_NUMBER() OVER () = 1 AND :n = 1)", n=n)
            if op is exp.GT:
                # DuckDB needs a window function in QUALIFY.
                return _template("(ROW_NUMBER() OVER () > 0 AND :n < 1)", n=n)
            return _template("(ROW_NUMBER() OVER () > 0 AND :n <= 1)", n=n)
    raise TranslationError(
        f"ROWNUM condition is not supported: {conjunct.sql('oracle')}; "
        "use ROWNUM <, <=, =, >, >= a value, joined to other conditions with AND"
    )


# DuckDB functions that `Connection` registers for Oracle (see `oracle_format`).
ORACLE_TO_CHAR_DATE: Final = "polyquack_oracle_to_char_date"
ORACLE_TO_CHAR_NUMBER: Final = "polyquack_oracle_to_char_number"


def _oracle_to_char(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Format TO_CHAR with Oracle's format models, through polyquack's DuckDB functions.

    The argument's type picks the formatter: a date or timestamp, a number, or text
    (returned as is). Without a format, dates use Oracle's default NLS formats and
    numbers Oracle's default text (`.5`). A literal format is checked here.

    Raises:
        TranslationError: For a format element polyquack does not support.

    """
    pairs = _typed_pairs(expression, (exp.ToChar,), read, schema)
    if not pairs:
        pairs = [(node, node) for node in expression.find_all(exp.ToChar)]
    for node, typed in pairs:
        value, fmt = node.this, node.args.get("format")
        literal = fmt.this if isinstance(fmt, exp.Literal) and fmt.is_string else None
        kind = _to_char_kind(typed.this, literal)
        if kind == "text":
            node.replace(exp.Cast(this=value, to=exp.DataType.build("VARCHAR")))
            continue
        if kind == "date":
            default = (
                oracle_format.DATE_DEFAULT_FORMAT
                if _is_oracle_date(typed.this)
                else oracle_format.TIMESTAMP_DEFAULT_FORMAT
            )
            format_arg = fmt if fmt is not None else exp.Literal.string(default)
            function, cast_to = ORACLE_TO_CHAR_DATE, "TIMESTAMP"
        else:
            format_arg = fmt if fmt is not None else exp.Literal.string("")
            function, cast_to = ORACLE_TO_CHAR_NUMBER, "VARCHAR"
        if isinstance(format_arg, exp.Literal):
            _check_to_char_format(kind, str(format_arg.this))
        node.replace(
            exp.Anonymous(
                this=function,
                expressions=[
                    exp.Cast(this=value, to=exp.DataType.build(cast_to)),
                    format_arg,
                ],
            )
        )


def _check_to_char_format(kind: str, fmt: str) -> None:
    """Raise TranslationError if `fmt` has an element polyquack cannot format."""
    try:
        if kind == "date":
            oracle_format.format_datetime(datetime(2026, 1, 1), fmt)
        else:
            oracle_format.format_number("0", fmt)
    except ValueError as exc:
        raise TranslationError(f"TO_CHAR: {exc}") from exc


_NUMBER_FORMAT: Final = re.compile(r"(?i)(FM)?(S|\$)*[90,G.D]*(S|MI|PR)?")


def _to_char_kind(value: exp.Expr, literal_format: str | None) -> str:
    """Return "date", "number" or "text" for the TO_CHAR argument `value` (typed)."""
    if _is_datetime(value):
        return "date"
    if _is_number(value):
        return "number"
    value_type = value.type
    if value_type is not None and value_type.this in exp.DataType.TEXT_TYPES:
        return "text"
    if literal_format is None:
        return "text"
    return "number" if _NUMBER_FORMAT.fullmatch(literal_format) else "date"


_ORACLE_DEFAULT_TIMESTAMP_FORMAT: Final = "%Y-%m-%d %H:%M:%S.%f"
_DATETIME_TYPES: Final = frozenset(
    {
        exp.DataType.Type.DATE,
        exp.DataType.Type.DATETIME,
        exp.DataType.Type.TIMESTAMP,
        exp.DataType.Type.TIMESTAMPTZ,
        exp.DataType.Type.TIMESTAMPLTZ,
    }
)


def _oracle_dates(
    expression: exp.Expr,
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Give Oracle DATE its time of day and its arithmetic on DuckDB TIMESTAMP.

    - `DATE '...'` and `TO_DATE` give a TIMESTAMP (DATE columns and casts are handled
      by `_declared_type_columns`).
    - `TIMESTAMP '...'` becomes a cast: sqlglot's STRPTIME format requires fractional
      seconds, so `TIMESTAMP '2026-03-15 10:20:30'` would fail.
    - date +/- n adds n days, fractions included; DATE - DATE is a number of days.
    - TRUNC(date) truncates to the day; LAST_DAY and ADD_MONTHS keep the time of day.
    - SYSDATE and CURRENT_DATE are local time in whole seconds; SYSTIMESTAMP and
      CURRENT_TIMESTAMP local time (naive, as python-oracledb returns them).

    Which operator is date arithmetic comes from the annotator, with DATE columns typed
    from `schema`. Without types, operators are left unchanged.
    """
    # Arithmetic first: it needs DATE literals and TO_DATE still typed as DATE.
    pairs = _typed_pairs(expression, (exp.Add, exp.Sub, exp.Anonymous), read, schema)
    for node, typed in pairs:
        if isinstance(node, exp.Anonymous):
            if (
                node.name.upper() == "TRUNC"
                and len(node.expressions) == 1
                and _is_datetime(typed.expressions[0])
            ):
                node.replace(_template("DATE_TRUNC('DAY', :x)", x=node.expressions[0]))
            continue
        left, right = typed.this, typed.expression
        if isinstance(node, exp.Add) and _is_datetime(left) and _is_number(right):
            node.replace(exp.Add(this=node.this, expression=_days(node.expression)))
        elif isinstance(node, exp.Add) and _is_number(left) and _is_datetime(right):
            node.replace(exp.Add(this=node.expression, expression=_days(node.this)))
        elif isinstance(node, exp.Sub) and _is_datetime(left) and _is_number(right):
            node.replace(exp.Sub(this=node.this, expression=_days(node.expression)))
        elif isinstance(node, exp.Sub) and _is_oracle_date(left) and _is_oracle_date(right):
            node.replace(
                _template("((EPOCH(:a) - EPOCH(:b)) / 86400)", a=node.this, b=node.expression)
            )
    for node in list(expression.find_all(exp.DateStrToDate)):
        node.replace(exp.Cast(this=node.this, to=exp.DataType.build("TIMESTAMP")))
    for node in list(expression.find_all(exp.StrToDate)):
        node.replace(exp.StrToTime(this=node.this, format=node.args.get("format")))
    for node in list(expression.find_all(exp.StrToTime)):
        fmt = node.args.get("format")
        if isinstance(fmt, exp.Literal) and fmt.this == _ORACLE_DEFAULT_TIMESTAMP_FORMAT:
            node.replace(exp.Cast(this=node.this, to=exp.DataType.build("TIMESTAMP")))
    # polyquack is embedded, so the database server's clock (SYSDATE, SYSTIMESTAMP) and
    # the session's (CURRENT_DATE, CURRENT_TIMESTAMP) are both local time. Drivers return
    # naive datetimes; DATE results have whole seconds.
    for node in list(expression.find_all(exp.CurrentTimestamp, exp.CurrentDate)):
        whole_seconds = isinstance(node, exp.CurrentDate) or bool(node.args.get("sysdate"))
        node.replace(
            _template("DATE_TRUNC('SECOND', LOCALTIMESTAMP)")
            if whole_seconds
            else _template("LOCALTIMESTAMP")
        )
    for node in list(expression.find_all(exp.Systimestamp)):
        node.replace(_template("LOCALTIMESTAMP"))
    for node in list(expression.find_all(exp.LastDay)):
        node.replace(_keep_time_of_day("LAST_DAY(:x)", node.this))
    for node in list(expression.find_all(exp.AddMonths)):
        x, months = node.this, node.expression
        shifted = _template("(:x + TO_MONTHS(CAST(TRUNC(:n) AS BIGINT)))", x=x, n=months)
        node.replace(
            _template(
                "CASE WHEN DATE_TRUNC('DAY', :x) = CAST(LAST_DAY(:x) AS TIMESTAMP) "
                "THEN :month_end ELSE :shifted END",
                x=x,
                month_end=_keep_time_of_day("LAST_DAY(:x)", shifted, time_from=x),
                shifted=shifted,
            )
        )


def _keep_time_of_day(date_sql: str, x: exp.Expr, time_from: exp.Expr | None = None) -> exp.Expr:
    """Return `date_sql` (a DATE expression of :x) as a TIMESTAMP with the time of x."""
    source = x if time_from is None else time_from
    return _template(
        f"(CAST({date_sql} AS TIMESTAMP) + (:t - DATE_TRUNC('DAY', :t)))", x=x, t=source
    )


def _template(sql: str, **nodes: exp.Expr) -> exp.Expr:
    """Parse DuckDB `sql` and put a copy of each node in place of its `:name`."""
    tree = sqlglot.parse_one(sql, read=TARGET_DIALECT)
    for placeholder in list(tree.find_all(exp.Placeholder)):
        placeholder.replace(nodes[placeholder.name].copy())
    return tree


def _days(n: exp.Expr) -> exp.Expr:
    """Return an interval of n days, fractions included, as Oracle date arithmetic counts."""
    return _template("(:n) * INTERVAL '1' DAY", n=n)


def _is_datetime(node: exp.Expr) -> bool:
    node_type = node.type
    return (node_type is not None and node_type.this in _DATETIME_TYPES) or _is_sysdate(node)


def _is_oracle_date(node: exp.Expr) -> bool:
    node_type = node.type
    return (node_type is not None and node_type.this == exp.DataType.Type.DATE) or _is_sysdate(node)


def _is_sysdate(node: exp.Expr) -> bool:
    return isinstance(node, exp.CurrentTimestamp) and bool(node.args.get("sysdate"))


def _is_number(node: exp.Expr) -> bool:
    node_type = node.type
    return node_type is not None and node_type.this in exp.DataType.NUMERIC_TYPES


def _typing_schema(
    schema: Mapping[str, Mapping[str, str]] | None, read: str | type[sqlglot.Dialect]
) -> dict[str, object]:
    """
    Return `schema` for sqlglot's typing, with DuckDB's type names read as DuckDB's.

    Read with the source dialect, DuckDB's TIMESTAMP would be T-SQL's ROWVERSION. The
    declared types kept in column comments (MySQL BIT(n), DB2 CHAR(n), ...) that DuckDB
    cannot read are left to the dialect.
    """
    del read  # the declared types are left as text, which sqlglot reads in `read`
    return {
        table: {column: _duckdb_type(kind) for column, kind in columns.items()}
        for table, columns in (schema or {}).items()
    }


@functools.cache
def _duckdb_type(kind: str) -> exp.DataType | str:
    try:
        data_type = exp.DataType.build(kind, dialect="duckdb")
    except SqlglotError:
        return kind
    if data_type.this == exp.DataType.Type.TIMESTAMPNTZ:  # how sqlglot reads DuckDB's TIMESTAMP
        return exp.DataType.build("TIMESTAMP")
    return data_type


def _typed_pairs(
    expression: exp.Expr,
    node_cls: tuple[type[exp.Expr], ...],
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
) -> list[tuple[exp.Expr, exp.Expr]]:
    """
    Pair each node of `node_cls` with its counterpart in a type-annotated copy.

    Columns are typed from `schema`. Returns [] when typing fails or the copy's nodes do
    not line up with the original's.
    """
    nodes = list(expression.find_all(*node_cls, bfs=False))
    if not nodes:
        return []
    typing_schema = _typing_schema(schema, read)
    try:
        typed = qualify(
            expression.copy(),
            schema=typing_schema,
            dialect=read,
            validate_qualify_columns=False,
        )
        typed = annotate_types(typed, schema=typing_schema, dialect=read)
    except SqlglotError:
        return []
    typed_nodes = list(typed.find_all(*node_cls, bfs=False))
    if len(typed_nodes) != len(nodes):
        return []
    return list(zip(nodes, typed_nodes, strict=True))


def _operator_flags(
    expression: exp.Expr,
    node_cls: type[exp.Expr],
    read: str | type[sqlglot.Dialect],
    schema: Mapping[str, Mapping[str, str]] | None,
    decide: Callable[[exp.Expr, exp.Expr], bool],
) -> list[bool]:
    """
    For each operator node of `node_cls` in source order, whether `decide` holds.

    Operand types come from the annotator on a copy, with columns typed from `schema`.
    If typing fails, every operator is reported as False (the safe, unchanged form).
    """
    nodes = list(expression.find_all(node_cls, bfs=False))
    if not nodes:
        return []
    typing_schema = _typing_schema(schema, read)
    try:
        typed = qualify(
            expression.copy(),
            schema=typing_schema,
            dialect=read,
            validate_qualify_columns=False,
        )
        typed = annotate_types(typed, schema=typing_schema, dialect=read)
    except SqlglotError:
        return [False] * len(nodes)
    return [decide(node.this, node.expression) for node in typed.find_all(node_cls, bfs=False)]


def _either_is_text(left: exp.Expr, right: exp.Expr) -> bool:
    return _is_text_typed(left) or _is_text_typed(right)


def _both_are_integers(left: exp.Expr, right: exp.Expr) -> bool:
    return _is_integer_typed(left) and _is_integer_typed(right)


def _is_integer_typed(node: exp.Expr) -> bool:
    node_type = node.type
    return node_type is not None and node_type.is_type(*exp.DataType.INTEGER_TYPES)


def _is_text_typed(node: exp.Expr) -> bool:
    node_type = node.type
    return node_type is not None and node_type.is_type(*exp.DataType.TEXT_TYPES)


def _is_string_literal(node: exp.Expr | None) -> bool:
    return isinstance(node, exp.Literal) and node.is_string


_DML: Final = (exp.Insert, exp.Update, exp.Delete, exp.Merge)


def _returns_rows(expression: exp.Expr) -> bool | None:
    """Whether a statement returns rows: see `TranslatedStatement.returns_rows`."""
    if isinstance(expression, (exp.Query, exp.Values)):
        return True
    if isinstance(expression, _DML):
        return expression.args.get("returning") is not None
    return None


def bind_names(sql: str, dialect: str) -> tuple[str, ...]:
    """
    Return the bind variable names in `sql`, in order of first appearance.

    Named binds (`:id`, `@id`) and numbered binds (`:1`, `$1`) use their name.
    Positional binds (`?`, MySQL `%s`) use their 1-based position, as Oracle does for `:1`.

    Args:
        sql: SQL in the source dialect.
        dialect: Validated source dialect name.

    Returns:
        Distinct bind names in order of appearance.

    Raises:
        TranslationError: If the SQL cannot be parsed.

    """
    read: str | type[sqlglot.Dialect] = _READ_DIALECTS.get(dialect, dialect)
    try:
        expressions = sqlglot.parse(sql, read=read)
    except SqlglotError as exc:
        raise TranslationError(f"Cannot parse {dialect} SQL: {exc}") from exc

    names: list[str] = []
    positional = 0
    for expression in expressions:
        if expression is None:
            continue
        found, positional = _collect_binds(expression, positional)
        names.extend(name for name in found if name not in names)
    return tuple(names)


def _bind_names_in(expression: exp.Expr) -> tuple[str, ...]:
    """Distinct bind names of one statement, numbering positional binds from 1."""
    return _collect_binds(expression, 0)[0]


def _collect_binds(expression: exp.Expr, positional: int) -> tuple[tuple[str, ...], int]:
    """Distinct bind names in `expression`, and the positional count after it."""
    names: list[str] = []
    for node in expression.find_all(exp.Parameter, exp.Placeholder, bfs=False):
        name = node.name
        if isinstance(node, exp.Placeholder) and name in ("", "?"):
            positional += 1
            name = str(positional)
        if name not in names:
            names.append(name)
    return tuple(names), positional
