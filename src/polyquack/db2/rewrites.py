"""DB2 LUW rewrites: what DuckDB does not express the way DB2 does."""

import re
from collections.abc import Callable, Mapping
from typing import Final

from sqlglot import exp

from polyquack.db2.dialect import DataChangeTable
from polyquack.errors import TranslationError

# DB2 DECFLOAT, stored like Oracle NUMBER: DuckDB has no decimal floating point type.
DECFLOAT: Final = "DECIMAL(38,10)"


# Pairs each node of the given classes with its counterpart in a type-annotated copy
# (`translate._typed_pairs` for the statement being translated).
type TypedPairs = Callable[[tuple[type[exp.Expr], ...]], list[tuple[exp.Expr, exp.Expr]]]


def rewrite(
    expression: exp.Expr,
    typed_pairs: TypedPairs,
    schema: Mapping[str, Mapping[str, str]] | None,
) -> None:
    """
    Rewrite DB2 constructs in place, in the order the functions below need.

    `schema` is table -> column -> declared type, as `Connection` reads it (CHAR(n)
    columns are VARCHAR in DuckDB, with their declared type in a column comment).
    """
    _pad_char_writes(expression, schema or {})
    _special_registers(expression)
    _types(expression)
    _datetime_functions(expression)
    _char(expression, typed_pairs)
    # GREATEST and LEAST are NULL when any argument is NULL (sqlglot: NULLs ignored).
    for extreme in expression.find_all(exp.Greatest, exp.Least):
        extreme.set("ignore_nulls", False)
    _durations(expression, typed_pairs)
    _add_months_keeps_date(expression, typed_pairs)


def _datetime_functions(expression: exp.Expr) -> None:
    """DATE(x), TIME(x) and TIMESTAMP(x) of one argument are casts."""
    kinds = {exp.Date: "DATE", exp.Time: "TIME", exp.Timestamp: "TIMESTAMP"}
    for node in list(expression.find_all(*kinds)):
        arguments = [node.this, *node.expressions]
        if len(arguments) == 1 and not node.args.get("zone"):
            to = exp.DataType.build(kinds[type(node)])
            node.replace(exp.Cast(this=node.this, to=to))


_CHAR_DECLARED: Final = re.compile(r"CHAR\((\d+)\)", re.IGNORECASE)


def _pad_char_writes(expression: exp.Expr, schema: Mapping[str, Mapping[str, str]]) -> None:
    """
    Pad the values INSERT and UPDATE write to CHAR(n) columns, and CAST(... AS CHAR(n)).

    DB2 stores CHAR(n) blank-padded to n, and rejects a longer value unless the excess is
    blanks. INSERT ... SELECT pads the SELECT's columns.
    """
    for cast in list(expression.find_all(exp.Cast)):
        target = cast.args["to"]
        if target.is_type(exp.DataType.Type.CHAR) and target.expressions:
            length = int(target.expressions[0].name)
            text = exp.Cast(this=cast.this, to=exp.DataType.build("VARCHAR"))
            cast.replace(_rpad(text, length))
    table = expression.find(exp.Table) if isinstance(expression, (exp.Insert, exp.Update)) else None
    if table is None:
        return
    declared = next(
        (columns for name, columns in schema.items() if name.lower() == table.name.lower()), {}
    )
    lengths = {
        column.lower(): int(match.group(1))
        for column, kind in declared.items()
        if (match := _CHAR_DECLARED.fullmatch(kind))
    }
    if not lengths:
        return
    if isinstance(expression, exp.Update):
        for assignment in expression.expressions:
            if isinstance(assignment, exp.EQ) and assignment.this.name.lower() in lengths:
                length = lengths[assignment.this.name.lower()]
                assignment.set("expression", _char_value(assignment.expression, length))
        return
    target = expression.this
    names = (
        [column.name for column in target.expressions]
        if isinstance(target, exp.Schema)
        else list(declared)
    )
    source = expression.expression
    if isinstance(source, exp.Values):
        rows = [row.expressions for row in source.expressions if isinstance(row, exp.Tuple)]
    elif isinstance(source, exp.Select):
        rows = [source.expressions]
    else:
        return
    for row in rows:
        for name, value in zip(names, list(row), strict=False):
            if name.lower() in lengths:
                value.replace(_char_value(value.copy(), lengths[name.lower()]))


def _char_value(value: exp.Expr, length: int) -> exp.Expr:
    """`value` padded to `length`, or an error if it is longer (beyond trailing blanks)."""
    text = exp.Cast(this=value, to=exp.DataType.build("VARCHAR"))
    too_long = exp.GT(
        this=exp.Length(this=exp.Trim(this=text.copy(), position="TRAILING")),
        expression=exp.Literal.number(length),
    )
    error = exp.Anonymous(
        this="ERROR",
        expressions=[exp.Literal.string(f"Value too long for CHAR({length}) (DB2 SQLSTATE 22001)")],
    )
    return exp.Case(ifs=[exp.If(this=too_long, true=error)], default=_rpad(text, length))


# Width of CHAR(x) for integers: digits and sign.
_CHAR_WIDTH: Final = {
    exp.DataType.Type.SMALLINT: 6,
    exp.DataType.Type.INT: 11,
    exp.DataType.Type.BIGINT: 20,
}


def _char(expression: exp.Expr, typed_pairs: TypedPairs) -> None:
    """
    DB2 CHAR(x): fixed-length text whose form depends on the type of x.

    Integers and decimals are padded with blanks to their width (INT: 11, DECIMAL(p,s):
    p + 2), timestamps use DB2's form `2026-01-31-10.20.30.123456`, times `10.20.30`.

    Raises:
        TranslationError: For CHAR with a second argument, or of a type it does not
            know (such as DOUBLE, or a bind value).

    """
    calls = [
        (node, typed)
        for node, typed in typed_pairs((exp.Anonymous,))
        if node.name.upper() == "CHAR"
    ]
    for node, typed in calls:
        if len(node.expressions) != 1:
            raise TranslationError("DB2 CHAR() with a second argument is not supported")
        value, kind = node.expressions[0], typed.expressions[0].type
        text = exp.Cast(this=value, to=exp.DataType.build("VARCHAR"))
        if kind is None:
            raise TranslationError("DB2 CHAR() of a value of unknown type is not supported")
        if kind.is_type(*exp.DataType.TEXT_TYPES, exp.DataType.Type.DATE):
            replacement: exp.Expr = text
        elif kind.is_type(exp.DataType.Type.TIMESTAMP, exp.DataType.Type.DATETIME):
            replacement = _strftime(value, "%Y-%m-%d-%H.%M.%S.%f")
        elif kind.is_type(exp.DataType.Type.TIME):
            replacement = _strftime(value, "%H.%M.%S")
        elif kind.this in _CHAR_WIDTH:
            replacement = _rpad(text, _CHAR_WIDTH[kind.this])
        elif kind.is_type(exp.DataType.Type.DECIMAL) and kind.expressions:
            replacement = _rpad(text, int(kind.expressions[0].name) + 2)
        else:
            raise TranslationError(f"DB2 CHAR() of {kind.sql()} is not supported")
        node.replace(replacement)


def _strftime(value: exp.Expr, fmt: str) -> exp.Expr:
    timestamp = exp.Cast(this=value, to=exp.DataType.build("TIMESTAMP"))
    return exp.Anonymous(this="STRFTIME", expressions=[timestamp, exp.Literal.string(fmt)])


def _rpad(text: exp.Expr, width: int) -> exp.Expr:
    return exp.Anonymous(
        this="RPAD", expressions=[text, exp.Literal.number(width), exp.Literal.string(" ")]
    )


def _durations(expression: exp.Expr, typed_pairs: TypedPairs) -> None:
    """
    DATE - DATE and TIMESTAMP - TIMESTAMP are DB2 durations: decimal numbers.

    A date duration is yyyymmdd (1 month and 6 days is 106); a timestamp duration is
    yyyymmddhhmmss.zzzzzz. DuckDB's age() splits the difference the same way.
    """
    for node, typed in typed_pairs((exp.Sub,)):
        left, right = typed.this.type, typed.expression.type
        if left is None or right is None:
            continue
        both = {left.this, right.this}
        if both == {exp.DataType.Type.DATE}:
            parts, target = _DATE_PARTS, "DECIMAL(8,0)"
        elif both <= {exp.DataType.Type.TIMESTAMP, exp.DataType.Type.DATETIME}:
            parts, target = _TIMESTAMP_PARTS, "DECIMAL(20,6)"
        else:
            continue
        age = exp.Anonymous(this="AGE", expressions=[node.this.copy(), node.expression.copy()])
        total: exp.Expr | None = None
        for part, factor in parts:
            term = exp.Mul(
                this=exp.Anonymous(this="DATE_PART", expressions=[exp.Literal.string(part), age]),
                expression=exp.Literal.number(factor),
            )
            total = term if total is None else exp.Add(this=total, expression=term)
        node.replace(exp.Cast(this=exp.Paren(this=total), to=exp.DataType.build(target)))


_DATE_PARTS: Final[tuple[tuple[str, int | str], ...]] = (
    ("year", 10000),
    ("month", 100),
    ("day", 1),
)
_TIMESTAMP_PARTS: Final[tuple[tuple[str, int | str], ...]] = (
    ("year", 10**10),
    ("month", 10**8),
    ("day", 10**6),
    ("hour", 10**4),
    ("minute", 100),
    ("microseconds", "0.000001"),  # DuckDB: seconds and fraction, in microseconds
)


def _target_columns(dml: exp.Expr) -> list[str]:
    """Return the column names an INSERT lists (the names `AS f(a, b)` renames)."""
    schema = dml.this
    if isinstance(dml, exp.Insert) and isinstance(schema, exp.Schema):
        return [column.name for column in schema.expressions]
    return []


def _add_months_keeps_date(expression: exp.Expr, typed_pairs: TypedPairs) -> None:
    """ADD_MONTHS of a DATE is a DATE in DB2 (DuckDB: a TIMESTAMP)."""
    for node, typed in typed_pairs((exp.AddMonths,)):
        source = typed.this.type
        if source is not None and source.this == exp.DataType.Type.DATE:
            node.replace(exp.Cast(this=node.copy(), to=exp.DataType.build("DATE")))


def _special_registers(expression: exp.Expr) -> None:
    """
    Map DB2 special registers to DuckDB.

    CURRENT TIMESTAMP and CURRENT TIME are local times without a time zone in DB2;
    DuckDB's CURRENT_TIMESTAMP and CURRENT_TIME carry one, so LOCALTIMESTAMP and
    LOCALTIME are used.

    Raises:
        TranslationError: For a special register polyquack does not know, which the
            parser would otherwise read as a column CURRENT with an alias.

    """
    for node in list(expression.find_all(exp.CurrentTimestamp, exp.CurrentTime)):
        if isinstance(node, exp.CurrentTimestamp):
            node.replace(exp.Localtimestamp())
        else:
            node.replace(exp.Localtime())
    for column in expression.find_all(exp.Column):
        identifier = column.this
        if (
            isinstance(identifier, exp.Identifier)
            and not identifier.quoted
            and identifier.name.upper() == "CURRENT"
            and not column.table
        ):
            raise TranslationError(
                "DB2 special register CURRENT ... is not supported; supported: CURRENT DATE, "
                "CURRENT TIME, CURRENT TIMESTAMP, CURRENT SCHEMA, CURRENT USER"
            )


# BLOB(n) parses as VARBINARY(n), CLOB(n) and DBCLOB(n) as TEXT(n).
_LOB_TYPES: Final = (exp.DataType.Type.VARBINARY, exp.DataType.Type.BLOB, exp.DataType.Type.TEXT)


def _types(expression: exp.Expr) -> None:
    """
    Map DB2 types to DuckDB types with the same range.

    - DECIMAL / NUMERIC without precision is DECIMAL(5,0) in DB2 (DuckDB: DECIMAL(18,3)).
    - FLOAT is DOUBLE, and FLOAT(n) is REAL for n <= 24. The tokenizer reads FLOAT as
      DOUBLE, so that REAL (sqlglot's FLOAT type) stays 4 bytes.
    - DECFLOAT is stored like Oracle NUMBER (`DECFLOAT`).
    - BLOB(n) and CLOB(n) lose their length: DuckDB's BLOB takes none, and its
      VARCHAR length is not enforced anyway.
    GRAPHIC, VARGRAPHIC, DBCLOB and FOR BIT DATA are mapped by the parser.
    """
    for data_type in list(expression.find_all(exp.DataType)):
        params = [param.sql() for param in data_type.expressions]
        if data_type.this == exp.DataType.Type.DECIMAL and not params:
            data_type.replace(exp.DataType.build("DECIMAL(5,0)"))
        elif data_type.this == exp.DataType.Type.DECFLOAT:
            data_type.replace(exp.DataType.build(DECFLOAT))
        elif data_type.this == exp.DataType.Type.DOUBLE and params:
            single = params[0].isdigit() and int(params[0]) <= 24
            data_type.replace(exp.DataType.build("REAL" if single else "DOUBLE"))
        elif data_type.this in _LOB_TYPES and params:
            data_type.set("expressions", [])


# The data-change tables DuckDB's RETURNING can provide, by statement: FINAL and NEW TABLE
# are the same without triggers; DELETE returns the deleted (old) rows.
_DATA_CHANGE_KINDS: Final = {
    exp.Insert: ("FINAL", "NEW"),
    exp.Update: ("FINAL", "NEW"),
    exp.Delete: ("OLD",),
}


def data_change(expression: exp.Expr) -> exp.Expr:
    """
    Turn `SELECT cols FROM FINAL TABLE (dml) [AS t]` into `dml RETURNING cols`.

    Raises:
        TranslationError: For any other use of a data-change table: with a join, WHERE,
            GROUP BY, ORDER BY, aggregate or nesting, OLD TABLE of an UPDATE (RETURNING has
            only the new values), or MERGE.

    """
    tables = list(expression.find_all(DataChangeTable))
    if not tables:
        return expression
    table = tables[0]
    select = table.parent.parent if table.parent is not None else None
    dml: exp.Expr = table.this
    kind = str(table.args["kind"])
    allowed = next((k for cls, k in _DATA_CHANGE_KINDS.items() if isinstance(dml, cls)), ())
    if kind not in allowed:
        raise TranslationError(
            f"DB2 {kind} TABLE ({dml.key.upper()} ...) is not supported; supported: "
            "FINAL or NEW TABLE of INSERT or UPDATE, OLD TABLE of DELETE"
        )
    if not isinstance(select, exp.Select):
        select = None
    plain = (
        select is not None
        and len(tables) == 1
        and select is expression
        and isinstance(table.parent, exp.From)
        and not any(
            select.args.get(arg)
            for arg in ("joins", "where", "group", "having", "order", "limit", "offset", "with_")
        )
        and not select.find(exp.AggFunc, exp.Window)
        and not dml.args.get("returning")
    )
    if select is None or not plain:
        raise TranslationError(
            "DB2 data-change table references are supported only as "
            "SELECT <columns> FROM FINAL TABLE (<statement>) without joins, filters, "
            "grouping, ordering or nesting"
        )
    # `AS f(a, b)` renames the statement's columns: map the new names back.
    alias = table.args.get("alias")
    renamed = {
        new.name.lower(): old
        for new, old in zip(
            alias.columns if isinstance(alias, exp.TableAlias) else [],
            _target_columns(dml),
            strict=False,
        )
    }
    columns: list[exp.Expr] = []
    for original in select.expressions:
        projection = original.copy()
        for column in list(projection.find_all(exp.Column)):
            column.set("table", None)
            if column is not projection and column.name.lower() in renamed:
                column.replace(exp.column(renamed[column.name.lower()]))
        if isinstance(projection, exp.Column) and projection.name.lower() in renamed:
            target = exp.column(renamed[projection.name.lower()])
            projection = exp.alias_(target, projection.name)
        columns.append(projection)
    rewritten: exp.Expr = dml.copy()
    rewritten.set("returning", exp.Returning(expressions=columns))
    return rewritten
