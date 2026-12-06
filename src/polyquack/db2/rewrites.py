"""DB2 LUW rewrites: what DuckDB does not express the way DB2 does."""

from typing import Final

from sqlglot import exp

from polyquack.db2.dialect import DataChangeTable
from polyquack.errors import TranslationError

# DB2 DECFLOAT, stored like Oracle NUMBER: DuckDB has no decimal floating point type.
DECFLOAT: Final = "DECIMAL(38,10)"


def rewrite(expression: exp.Expr) -> None:
    """Rewrite special registers and types in place (see `_special_registers`, `_types`)."""
    _special_registers(expression)
    _types(expression)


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


def _types(expression: exp.Expr) -> None:
    """
    Map DB2 types to DuckDB types with the same range.

    - DECIMAL / NUMERIC without precision is DECIMAL(5,0) in DB2 (DuckDB: DECIMAL(18,3)).
    - FLOAT is DOUBLE, and FLOAT(n) is REAL for n <= 24 (DuckDB FLOAT is 32-bit).
    - DECFLOAT is stored like Oracle NUMBER (`DECFLOAT`).
    GRAPHIC, VARGRAPHIC, DBCLOB and FOR BIT DATA are mapped by the parser.
    """
    for data_type in list(expression.find_all(exp.DataType)):
        params = [param.sql() for param in data_type.expressions]
        if data_type.this == exp.DataType.Type.DECIMAL and not params:
            data_type.replace(exp.DataType.build("DECIMAL(5,0)"))
        elif data_type.this == exp.DataType.Type.DECFLOAT:
            data_type.replace(exp.DataType.build(DECFLOAT))
        elif data_type.this == exp.DataType.Type.FLOAT:
            single = len(params) == 1 and params[0].isdigit() and int(params[0]) <= 24
            data_type.replace(exp.DataType.build("REAL" if single else "DOUBLE"))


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
    columns = [projection.copy() for projection in select.expressions]
    for projection in columns:
        for column in list(projection.find_all(exp.Column)):
            column.set("table", None)
    rewritten: exp.Expr = dml.copy()
    rewritten.set("returning", exp.Returning(expressions=columns))
    return rewritten
