"""
Oracle hierarchical queries (CONNECT BY) as DuckDB recursive CTEs.

`SELECT ... FROM t [WHERE ...] START WITH c CONNECT BY [NOCYCLE] PRIOR a = b
[ORDER SIBLINGS BY k]` walks the tree from the rows that satisfy `c`, joining each row's
`a` to its children's `b`. The result comes in Oracle's order, depth first with siblings
ordered by `k` (or as stored), unless the query has its own ORDER BY. LEVEL,
SYS_CONNECT_BY_PATH and CONNECT_BY_ROOT are supported; WHERE filters rows after the walk.
A cycle stops the walk instead of raising ORA-01436.

`SELECT LEVEL FROM dual CONNECT BY LEVEL <= n`, Oracle's row generator, is `range`.
"""

from typing import Final

from sqlglot import exp

from polyquack.errors import TranslationError

_TREE: Final = "polyquack_tree"
_LEVEL: Final = "polyquack_level"
_ORDER: Final = "polyquack_order"
_SEEN: Final = "polyquack_seen"


def connect_by(select: exp.Expr) -> exp.Expr:
    """
    Return `select` with its CONNECT BY as a recursive CTE (or `select` unchanged).

    Raises:
        TranslationError: For CONNECT BY over a join, ORDER SIBLINGS BY ... DESC, or PRIOR
            outside the CONNECT BY condition.

    """
    if not isinstance(select, exp.Select):
        return select
    connect = select.args.get("connect")
    if not isinstance(connect, exp.Connect):
        return select
    from_ = select.args.get("from_")
    source = from_.this if isinstance(from_, exp.From) else None
    if not isinstance(source, exp.Table) or select.args.get("joins"):
        raise TranslationError("CONNECT BY is supported over one table only")
    generator = _row_generator(select, source, connect)
    if generator is not None:
        return generator
    if any(prior.find_ancestor(exp.Connect) is None for prior in select.find_all(exp.Prior)):
        raise TranslationError("PRIOR is supported only in the CONNECT BY condition")
    return _walk(select, source, connect)


def _row_generator(select: exp.Select, source: exp.Table, connect: exp.Connect) -> exp.Expr | None:
    """`... FROM dual CONNECT BY LEVEL <= n` (or `< n`): the numbers 1 to n."""
    condition = connect.args.get("connect")
    if source.name.lower() != "dual" or connect.args.get("start") is not None:
        return None
    if not isinstance(condition, (exp.LTE, exp.LT)) or not _is_level(condition.this):
        return None
    last = condition.expression.copy()
    if isinstance(condition, exp.LT):
        last = exp.Sub(this=last, expression=exp.Literal.number(1))
    stop = exp.Add(this=exp.Paren(this=last), expression=exp.Literal.number(1))
    numbers = exp.Anonymous(this="range", expressions=[exp.Literal.number(1), stop])
    alias = exp.TableAlias(this=exp.to_identifier("dual"), columns=[exp.to_identifier("level")])
    select.set("connect", None)
    select.set("from_", exp.From(this=exp.Table(this=numbers, alias=alias)))
    return select


def _is_level(node: exp.Expr) -> bool:
    return isinstance(node, exp.Column) and not node.table and node.name.upper() == "LEVEL"


def _walk(select: exp.Select, source: exp.Table, connect: exp.Connect) -> exp.Expr:
    name = source.alias_or_name
    table = exp.Table(this=source.this.copy(), db=source.args.get("db"))
    order = select.args.get("order")
    siblings = isinstance(order, exp.Order) and order.args.get("siblings")
    keys = [ordered for ordered in order.expressions] if siblings and order else []
    if any(ordered.args.get("desc") for ordered in keys):
        raise TranslationError("ORDER SIBLINGS BY ... DESC is not supported")

    def path_item(row: str) -> exp.Expr:
        fields = [
            exp.PropertyEQ(this=exp.to_identifier(f"k{i}"), expression=_on(key.this, row, name))
            for i, key in enumerate(keys)
        ]
        fields.append(
            exp.PropertyEQ(this=exp.to_identifier("r"), expression=exp.column("rowid", table=row))
        )
        return exp.Anonymous(this="struct_pack", expressions=fields)

    anchor_columns: list[exp.Expr] = [
        exp.column(exp.Star(), table="a"),
        exp.alias_(exp.Literal.number(1), _LEVEL),
        exp.alias_(exp.Array(expressions=[path_item("a")]), _ORDER),
        exp.alias_(exp.Array(expressions=[exp.column("rowid", table="a")]), _SEEN),
    ]
    step_columns: list[exp.Expr] = [
        exp.column(exp.Star(), table="c"),
        exp.alias_(
            exp.Add(this=exp.column(_LEVEL, table="p"), expression=exp.Literal.number(1)), _LEVEL
        ),
        exp.alias_(_list_append(exp.column(_ORDER, table="p"), path_item("c")), _ORDER),
        exp.alias_(
            _list_append(exp.column(_SEEN, table="p"), exp.column("rowid", table="c")), _SEEN
        ),
    ]
    extra: list[str] = [_LEVEL, _ORDER, _SEEN]
    for number, node in enumerate(list(select.find_all(exp.Anonymous, exp.ConnectByRoot))):
        if isinstance(node, exp.ConnectByRoot):
            column = f"polyquack_root{number}"
            anchor_columns.append(exp.alias_(_on(node.this, "a", name), column))
            step_columns.append(exp.alias_(exp.column(column, table="p"), column))
        elif node.name.upper() == "SYS_CONNECT_BY_PATH" and len(node.expressions) == 2:
            column = f"polyquack_path{number}"
            value, separator = node.expressions
            anchor_columns.append(
                exp.alias_(
                    exp.DPipe(this=separator.copy(), expression=_on(value, "a", name)), column
                )
            )
            longer = exp.DPipe(
                this=exp.DPipe(this=_parent(column), expression=separator.copy()),
                expression=_on(value, "c", name),
            )
            step_columns.append(exp.alias_(longer, column))
        else:
            continue
        node.replace(exp.column(column, table=name))
        extra.append(column)

    start = connect.args.get("start")
    anchor = exp.select(*anchor_columns).from_(exp.alias_(table.copy(), "a", table=True))
    if start is not None:
        anchor = anchor.where(_on(start, "a", name))
    joined = exp.and_(
        _connect_condition(connect.args["connect"], name),
        exp.Not(
            this=exp.Anonymous(
                this="list_contains",
                expressions=[exp.column(_SEEN, table="p"), exp.column("rowid", table="c")],
            )
        ),
    )
    step = (
        exp.select(*step_columns)
        .from_(exp.alias_(table.copy(), "c", table=True))
        .join(exp.alias_(exp.Table(this=exp.to_identifier(_TREE)), "p", table=True), on=joined)
    )
    tree = exp.CTE(
        this=exp.union(anchor, step, distinct=False),
        alias=exp.TableAlias(this=exp.to_identifier(_TREE)),
    )
    for level in list(select.find_all(exp.Column)):
        if _is_level(level):
            level.replace(exp.column(_LEVEL, table=name))
    for star in select.expressions:
        if isinstance(star, exp.Star):
            star.set("except_", [exp.column(column) for column in extra])
    select.set("connect", None)
    select.set(
        "from_",
        exp.From(this=exp.alias_(exp.Table(this=exp.to_identifier(_TREE)), name, table=True)),
    )
    if siblings or order is None:
        select.set(
            "order", exp.Order(expressions=[exp.Ordered(this=exp.column(_ORDER, table=name))])
        )
    with_ = select.args.get("with_")
    if isinstance(with_, exp.With):
        with_.set("recursive", True)
        with_.append("expressions", tree)
    else:
        select.set("with_", exp.With(recursive=True, expressions=[tree]))
    return select


def _parent(column: str) -> exp.Expr:
    return exp.column(column, table="p")


def _list_append(items: exp.Expr, item: exp.Expr) -> exp.Expr:
    return exp.Anonymous(this="list_append", expressions=[items, item])


def _on(node: exp.Expr, row: str, table: str) -> exp.Expr:
    """`node` with its columns read from `row` (columns of other tables are kept)."""
    copy = node.copy()
    for column in list(copy.find_all(exp.Column)):
        if not column.table or column.table == table:
            column.set("table", exp.to_identifier(row))
    return copy


def _connect_condition(condition: exp.Expr, table: str) -> exp.Expr:
    """Return the CONNECT BY condition with PRIOR columns the parent's (`p`), others `c`."""
    copy = condition.copy()
    for prior in list(copy.find_all(exp.Prior)):
        prior.replace(_on(prior.this, "p", table))
    for column in list(copy.find_all(exp.Column)):
        if column.table in ("", table):
            column.set("table", exp.to_identifier("c"))
    return copy
