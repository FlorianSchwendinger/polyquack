"""
Table settings DuckDB cannot keep, and the statements that carry them out.

DuckDB checks foreign keys without seeing deletes made earlier in the same transaction,
so deleting child rows and then their parent fails there. polyquack therefore creates no
foreign keys in DuckDB. It keeps them, with other table settings, as JSON in the table's
comment (`TableInfo`), and carries them out itself:

- DELETE first applies each child's ON DELETE CASCADE, SET NULL or SET DEFAULT
  (recursively), and raises for NO ACTION / RESTRICT if a child row still refers to a
  deleted row.
- INSERT and UPDATE of a child check that each new reference exists in the parent;
  UPDATE of a referenced parent key raises if child rows refer to it.
- Oracle GLOBAL TEMPORARY tables (and ON COMMIT DELETE ROWS) are ordinary tables whose
  rows `Connection` deletes at commit and when it opens the file.
- MySQL ON UPDATE CURRENT_TIMESTAMP columns are set by an UPDATE that does not set them.

A violation raises DuckDB's `error()` with a message that `errors.map_duckdb_error` maps
to IntegrityError.
"""

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Final

import sqlglot
from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB

from polyquack.errors import FOREIGN_KEY_VIOLATION, TranslationError

TABLE_COMMENT_PREFIX: Final = "polyquack:"
_TARGET: Final = "duckdb"
_ACTIONS: Final = ("CASCADE", "SET NULL", "SET DEFAULT", "RESTRICT", "NO ACTION")


@dataclass(frozen=True, slots=True)
class ForeignKey:
    """A foreign key of a child table: its columns refer to `parent_columns` of `parent`."""

    columns: tuple[str, ...]
    parent: str
    parent_columns: tuple[str, ...]
    on_delete: str = "NO ACTION"
    name: str | None = None


@dataclass(frozen=True, slots=True)
class TableInfo:
    """What polyquack keeps about a table in its comment."""

    foreign_keys: tuple[ForeignKey, ...] = ()
    on_commit: str | None = None  # "DELETE ROWS" or "PRESERVE ROWS": a global temporary table
    on_update_now: tuple[str, ...] = ()  # MySQL ON UPDATE CURRENT_TIMESTAMP columns
    comment: str | None = None  # the table's own comment (COMMENT ON TABLE)

    def to_comment(self) -> str:
        """Return the table comment that stores this."""
        return TABLE_COMMENT_PREFIX + json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_comment(cls, comment: str | None) -> "TableInfo | None":
        """Read a table comment written by `to_comment`; None for any other comment."""
        if not comment or not comment.startswith(TABLE_COMMENT_PREFIX):
            return None
        try:
            data = json.loads(comment[len(TABLE_COMMENT_PREFIX) :])
        except json.JSONDecodeError:
            return None
        keys = tuple(
            ForeignKey(
                columns=tuple(fk["columns"]),
                parent=fk["parent"],
                parent_columns=tuple(fk["parent_columns"]),
                on_delete=fk["on_delete"],
                name=fk.get("name"),
            )
            for fk in data.get("foreign_keys", ())
        )
        return cls(
            foreign_keys=keys,
            on_commit=data.get("on_commit"),
            on_update_now=tuple(data.get("on_update_now", ())),
            comment=data.get("comment"),
        )


@dataclass(frozen=True, slots=True)
class Catalog:
    """Table settings and primary keys, by lower-cased table name, as `Connection` reads them."""

    tables: Mapping[str, TableInfo] = field(default_factory=dict)
    primary_keys: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    columns: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def info(self, table: str) -> TableInfo:
        """Return the settings of `table` (empty if it has none)."""
        return self.tables.get(table.lower(), TableInfo())

    def children(self, parent: str) -> list[tuple[str, ForeignKey]]:
        """Return (child table, foreign key) for each foreign key that refers to `parent`."""
        return [
            (child, key)
            for child, info in self.tables.items()
            for key in info.foreign_keys
            if key.parent.lower() == parent.lower()
        ]


# --- DDL --------------------------------------------------------------------------------


def table_ddl(
    expression: exp.Expr, catalog: Catalog, dialect: str = ""
) -> tuple[exp.Expr, list[str]]:
    """
    Take out of CREATE TABLE and ALTER TABLE what DuckDB cannot keep.

    Returns the statement to run in place of `expression` and the statements to run after
    it (CREATE INDEX for MySQL KEY, and the COMMENT ON TABLE that stores `TableInfo`).
    COMMENT ON TABLE keeps the stored settings. Storage options DuckDB does not support
    (ENGINE, CHARSET, TABLESPACE, ON [PRIMARY], ...) are dropped.

    Raises:
        TranslationError: For a foreign key whose parent columns cannot be determined, or
            an ALTER TABLE that mixes foreign keys with other changes.

    """
    if isinstance(expression, exp.Comment) and expression.args.get("kind") == "TABLE":
        return _comment_on_table(expression, catalog), []
    if isinstance(expression, exp.Alter):
        return _alter_table(expression, catalog, dialect)
    if isinstance(expression, exp.Create) and "INDEX" in str(expression.args.get("kind")).upper():
        return _plain_index(expression), []
    if not (isinstance(expression, exp.Create) and isinstance(expression.this, exp.Schema)):
        return expression, []
    table = expression.this.this
    if not isinstance(table, exp.Table):
        return expression, []
    info = TableInfo()
    after: list[str] = []
    own_key = _own_primary_key(expression.this)
    for item in list(expression.this.expressions):
        if isinstance(item, exp.ColumnDef):
            for constraint in list(item.constraints):
                kind = constraint.kind
                if isinstance(kind, exp.Reference) and dialect == "mysql":
                    constraint.pop()  # MySQL parses a column's REFERENCES but ignores it
                elif isinstance(kind, exp.Reference):
                    column_key = _foreign_key(
                        (item.name,), kind, None, table.name, own_key, catalog
                    )
                    info = replace(info, foreign_keys=(*info.foreign_keys, column_key))
                    constraint.pop()
                elif isinstance(kind, exp.OnUpdateColumnConstraint):
                    info = replace(info, on_update_now=(*info.on_update_now, item.name))
                    constraint.pop()
            continue
        key = _table_foreign_key(item, table.name, own_key, catalog)
        if key is not None:
            info = replace(info, foreign_keys=(*info.foreign_keys, key))
            item.pop()
        elif isinstance(item, exp.IndexColumnConstraint):  # MySQL KEY name (columns)
            after.append(_create_index(item, table))
            item.pop()
    properties = expression.args.get("properties")
    if isinstance(properties, exp.Properties):
        for prop in list(properties.expressions):
            if isinstance(prop, exp.OnCommitProperty):
                info = replace(
                    info, on_commit="DELETE ROWS" if prop.args.get("delete") else "PRESERVE ROWS"
                )
                prop.pop()
            elif (
                isinstance(prop, exp.TemporaryProperty) and str(prop.this or "").upper() == "GLOBAL"
            ):
                prop.pop()  # the definition is permanent; its rows are cleared (on_commit)
            elif _unsupported(prop):
                prop.pop()
    if info != TableInfo():
        info = replace(info, foreign_keys=_named(info.foreign_keys, table.name, dialect))
        after.append(_comment_sql(table, info))
    return expression, after


def _named(keys: tuple[ForeignKey, ...], table: str, dialect: str) -> tuple[ForeignKey, ...]:
    """Give unnamed foreign keys the name the database would (for DROP CONSTRAINT)."""
    named = []
    for number, key in enumerate(keys, 1):
        if key.name is None:
            if dialect == "postgres":
                key = replace(key, name=f"{table}_{'_'.join(key.columns)}_fkey")
            elif dialect == "mysql":
                key = replace(key, name=f"{table}_ibfk_{number}")
        named.append(key)
    return tuple(named)


def _plain_index(expression: exp.Create) -> exp.Expr:
    """
    Keep of CREATE INDEX what DuckDB supports: name, table, columns, UNIQUE, IF NOT EXISTS.

    CLUSTERED, INCLUDE, WITH (...), USING, TABLESPACE, ON <filegroup>, column order and
    CONCURRENTLY only change storage and speed. A partial index (WHERE) loses its filter.

    Raises:
        TranslationError: For a UNIQUE partial index, whose filter changes which rows
            conflict.

    """
    index = expression.this
    if not isinstance(index, exp.Index):
        return expression
    params = index.args.get("params")
    columns: list[exp.Expr] = []
    if isinstance(params, exp.IndexParameters):
        if params.args.get("where") is not None and expression.args.get("unique"):
            raise TranslationError("A UNIQUE index with a WHERE filter is not supported")
        for column in params.args.get("columns") or []:
            columns.append(column.this if isinstance(column, exp.Ordered) else column)
    index.set("params", exp.IndexParameters(columns=columns))
    expression.set("kind", "INDEX")
    expression.set("concurrently", None)
    return expression


def _unsupported(prop: exp.Expr) -> bool:
    location = DuckDB.Generator.PROPERTIES_LOCATION.get(type(prop))  # type: ignore[arg-type]  # sqlglot keys it by Expression, the base of Expr
    return location == exp.Properties.Location.UNSUPPORTED


def _own_primary_key(schema: exp.Schema) -> tuple[str, ...]:
    for item in schema.expressions:
        if isinstance(item, exp.ColumnDef) and any(
            isinstance(c.kind, exp.PrimaryKeyColumnConstraint) for c in item.constraints
        ):
            return (item.name,)
        if isinstance(item, exp.PrimaryKey):
            return tuple(column.name for column in item.expressions)
        if isinstance(item, exp.Constraint):
            for inner in item.expressions:
                if isinstance(inner, exp.PrimaryKey):
                    return tuple(column.name for column in inner.expressions)
    return ()


def _table_foreign_key(
    item: exp.Expr, table: str, own_key: tuple[str, ...], catalog: Catalog
) -> ForeignKey | None:
    """Read a table constraint `[CONSTRAINT name] FOREIGN KEY ... REFERENCES ...`, or None."""
    name = None
    if isinstance(item, exp.Constraint):
        name = item.name
        keys = [inner for inner in item.expressions if isinstance(inner, exp.ForeignKey)]
        if not keys:
            return None
        item = keys[0]
    if not isinstance(item, exp.ForeignKey):
        return None
    reference = item.args.get("reference")
    if not isinstance(reference, exp.Reference):
        return None
    columns = tuple(column.name for column in item.expressions)
    return _foreign_key(columns, reference, name, table, own_key, catalog)


def _foreign_key(
    columns: tuple[str, ...],
    reference: exp.Reference,
    name: str | None,
    table: str,
    own_key: tuple[str, ...],
    catalog: Catalog,
) -> ForeignKey:
    target = reference.this
    parent_table = target.this if isinstance(target, exp.Schema) else target
    parent = parent_table.name if isinstance(parent_table, exp.Table) else ""
    parent_columns: tuple[str, ...] = ()
    if isinstance(target, exp.Schema):
        parent_columns = tuple(column.name for column in target.expressions)
    if not parent_columns:
        parent_columns = (
            own_key
            if parent.lower() == table.lower()
            else catalog.primary_keys.get(parent.lower(), ())
        )
    if not parent or len(parent_columns) != len(columns):
        raise TranslationError(
            f"Foreign key ({', '.join(columns)}) references {parent or '?'} without columns "
            "that polyquack can determine (name them, or give the parent a primary key)"
        )
    on_delete = "NO ACTION"
    for option in reference.args.get("options") or ():
        text = " ".join(str(option).upper().split())
        if text.startswith("ON DELETE "):
            on_delete = text.removeprefix("ON DELETE ")
    if on_delete not in _ACTIONS:
        raise TranslationError(f"ON DELETE {on_delete} is not supported")
    return ForeignKey(columns, parent, parent_columns, on_delete, name)


def _create_index(index: exp.IndexColumnConstraint, table: exp.Table) -> str:
    columns = ", ".join(column.sql(_TARGET) for column in index.expressions)
    name = (
        index.this.sql(_TARGET) if index.this else f"{table.name}_{index.expressions[0].name}_idx"
    )
    return f"CREATE INDEX {name} ON {table.sql(_TARGET)} ({columns})"


def _comment_sql(table: exp.Table, info: TableInfo) -> str:
    text = exp.Literal.string(info.to_comment()).sql(_TARGET)
    return f"COMMENT ON TABLE {table.sql(_TARGET)} IS {text}"


def _comment_on_table(expression: exp.Comment, catalog: Catalog) -> exp.Expr:
    table = expression.this
    info = catalog.tables.get(table.name.lower()) if isinstance(table, exp.Table) else None
    if info is None or not isinstance(table, exp.Table):
        return expression
    comment = expression.expression.name if expression.expression is not None else None
    return sqlglot.parse_one(_comment_sql(table, replace(info, comment=comment)), read=_TARGET)


def _alter_table(
    expression: exp.Alter, catalog: Catalog, dialect: str
) -> tuple[exp.Expr, list[str]]:
    table = expression.this
    actions = expression.args.get("actions") or []
    if not isinstance(table, exp.Table):
        return expression, []
    info = catalog.info(table.name)
    changed = False
    for action in actions:
        if isinstance(action, exp.AddConstraint):
            for constraint in action.expressions:
                key = _table_foreign_key(
                    constraint,
                    table.name,
                    catalog.primary_keys.get(table.name.lower(), ()),
                    catalog,
                )
                if key is not None:
                    info = replace(info, foreign_keys=(*info.foreign_keys, key))
                    changed = True
        elif isinstance(action, exp.Drop) and str(action.args.get("kind")).upper() == "CONSTRAINT":
            names = {t.name.lower() for t in action.args.get("tables") or [action.this] if t}
            kept = tuple(k for k in info.foreign_keys if (k.name or "").lower() not in names)
            if kept != info.foreign_keys:
                info = replace(info, foreign_keys=kept)
                changed = True
    if not changed:
        return expression, []
    info = replace(info, foreign_keys=_named(info.foreign_keys, table.name, dialect))
    if len(actions) != 1:
        raise TranslationError(
            "ALTER TABLE that changes foreign keys together with other changes is not "
            "supported; split it into one ALTER TABLE per change"
        )
    return sqlglot.parse_one(_comment_sql(table, info), read=_TARGET), []


# --- DML --------------------------------------------------------------------------------


def before_statements(expression: exp.Expr, catalog: Catalog) -> list[exp.Expr]:
    """
    Return the statements to run before a DELETE, INSERT or UPDATE, for its foreign keys.

    Also sets MySQL ON UPDATE CURRENT_TIMESTAMP columns in an UPDATE.

    Raises:
        TranslationError: For a cycle of ON DELETE CASCADE through other tables.

    """
    if isinstance(expression, exp.Delete):
        target = expression.this
        if not isinstance(target, exp.Table) or not catalog.tables:
            return []
        return _on_delete(target, expression.args.get("where"), catalog, (target.name.lower(),))
    if isinstance(expression, exp.Insert):
        return _insert_checks(expression, catalog)
    if isinstance(expression, exp.Update):
        _set_on_update_now(expression, catalog)
        return _update_checks(expression, catalog)
    return []


def _source(table: exp.Table, where: exp.Expr | None) -> exp.Select:
    """SELECT ... FROM table WHERE ...: the rows a statement deletes or updates."""
    select = exp.select("*").from_(table.copy())
    if where is not None:
        condition = where.this if isinstance(where, exp.Where) else where
        select.set("where", exp.Where(this=condition.copy()))
    return select


def _referring(child: str, key: ForeignKey, rows: exp.Select) -> exp.Expr:
    """Condition on `child`: its key columns match one of the parent `rows`."""
    alias = "polyquack_parent"
    matches = [
        exp.EQ(
            this=exp.column(parent_column, table=alias),
            expression=exp.column(column, table=child),
        )
        for column, parent_column in zip(key.columns, key.parent_columns, strict=True)
    ]
    inner = exp.select("1").from_(
        exp.Subquery(this=rows.copy(), alias=exp.TableAlias(this=exp.to_identifier(alias)))
    )
    return exp.Exists(this=inner.where(exp.and_(*matches)))


def _on_delete(
    parent: exp.Table, where: exp.Expr | None, catalog: Catalog, path: tuple[str, ...]
) -> list[exp.Expr]:
    rows = _source(parent, where)
    statements: list[exp.Expr] = []
    for child, key in catalog.children(parent.name):
        child_table = exp.to_table(child)
        condition = _referring(child, key, rows)
        if key.on_delete == "CASCADE":
            if child in path:
                if child == path[-1] and len(key.columns) == 1:
                    statements.extend(_self_cascade(child_table, key, rows))
                    continue
                raise TranslationError(
                    f"ON DELETE CASCADE through {child} cycles back to it; not supported"
                )
            statements.extend(_on_delete(child_table, condition, catalog, (*path, child)))
            statements.append(exp.delete(child_table).where(condition))
        elif key.on_delete in ("SET NULL", "SET DEFAULT"):
            value: exp.Expr = exp.Null() if key.on_delete == "SET NULL" else exp.var("DEFAULT")
            update = exp.update(child_table, {column: value for column in key.columns})
            statements.append(update.where(condition))
        elif child not in path:  # NO ACTION / RESTRICT (not checked for a self-reference)
            statements.append(_violation(child_table, condition, key, "is still referenced"))
    return statements


def _self_cascade(table: exp.Table, key: ForeignKey, rows: exp.Select) -> list[exp.Expr]:
    """Delete the rows that refer, directly or through others, to deleted rows of `table`."""
    column, parent_column = key.columns[0], key.parent_columns[0]
    tree = exp.to_identifier("polyquack_tree")
    start = exp.select(exp.column(parent_column)).from_(exp.Subquery(this=rows.copy()))
    step = (
        exp.select(exp.column(parent_column, table="c"))
        .from_(exp.alias_(table.copy(), "c", table=True))
        .join(
            exp.Table(this=tree.copy()),
            on=exp.EQ(this=exp.column(column, table="c"), expression=exp.column("k", table=tree)),
        )
    )
    recursive = exp.With(
        recursive=True,
        expressions=[
            exp.CTE(
                this=exp.union(start, step, distinct=True),
                alias=exp.TableAlias(this=tree.copy(), columns=[exp.to_identifier("k")]),
            )
        ],
    )
    keys = exp.select("k").from_(exp.Table(this=tree.copy()))
    keys.set("with_", recursive)
    target = exp.column(parent_column, table=table.name)
    condition = exp.In(this=target, query=exp.Subquery(this=keys))
    return [exp.delete(table).where(condition)]


def _violation(table: exp.Table, condition: exp.Expr, key: ForeignKey, what: str) -> exp.Expr:
    label = f" {key.name}" if key.name else ""
    message = (
        f"{FOREIGN_KEY_VIOLATION}{label}: {key.parent} ({', '.join(key.parent_columns)}) "
        f"{what} by {table.name} ({', '.join(key.columns)})"
    )
    error = exp.Anonymous(this="error", expressions=[exp.Literal.string(message)])
    return exp.select(error).from_(table.copy()).where(condition).limit(1)


def _missing_parent(key: ForeignKey, values: Mapping[str, exp.Expr]) -> exp.Expr:
    """Condition: the new key `values` are all set and no parent row has them."""
    parent = exp.to_table(key.parent)
    matches = [
        exp.EQ(this=exp.column(parent_column, table=key.parent), expression=values[column].copy())
        for column, parent_column in zip(key.columns, key.parent_columns, strict=True)
    ]
    present = [
        exp.Not(this=exp.Is(this=values[c].copy(), expression=exp.Null())) for c in key.columns
    ]
    exists = exp.Exists(this=exp.select("1").from_(parent).where(exp.and_(*matches)))
    return exp.and_(*present, exp.Not(this=exists))


def _insert_checks(expression: exp.Insert, catalog: Catalog) -> list[exp.Expr]:
    target = expression.this
    table = target.this if isinstance(target, exp.Schema) else target
    if not isinstance(table, exp.Table):
        return []
    keys = [
        k for k in catalog.info(table.name).foreign_keys if k.parent.lower() != table.name.lower()
    ]
    source = expression.expression
    if not keys or not isinstance(source, (exp.Values, exp.Select, exp.Union)):
        return []
    columns = (
        [column.name for column in target.expressions]
        if isinstance(target, exp.Schema)
        else list(catalog.columns.get(table.name.lower(), ()))
    )
    if not columns:
        return []
    alias = "polyquack_new"
    rows = exp.Subquery(
        this=source.copy(),
        alias=exp.TableAlias(
            this=exp.to_identifier(alias), columns=[exp.to_identifier(c) for c in columns]
        ),
    )
    lowered = {column.lower(): column for column in columns}
    checks: list[exp.Expr] = []
    for key in keys:
        if not all(column.lower() in lowered for column in key.columns):
            continue  # a key column not given takes its default (NULL)
        values = {
            column: exp.column(lowered[column.lower()], table=alias) for column in key.columns
        }
        checks.append(_violation_from(rows, _missing_parent(key, values), key, table.name))
    return checks


def _violation_from(rows: exp.Expr, condition: exp.Expr, key: ForeignKey, child: str) -> exp.Expr:
    label = f" {key.name}" if key.name else ""
    message = (
        f"{FOREIGN_KEY_VIOLATION}{label}: {child} ({', '.join(key.columns)}) refers to a row "
        f"that {key.parent} does not have"
    )
    error = exp.Anonymous(this="error", expressions=[exp.Literal.string(message)])
    return exp.select(error).from_(rows.copy()).where(condition).limit(1)


def _assignments(expression: exp.Update) -> dict[str, exp.Expr]:
    return {
        assignment.this.name.lower(): assignment.expression
        for assignment in expression.expressions
        if isinstance(assignment, exp.EQ) and isinstance(assignment.this, exp.Column)
    }


def _update_checks(expression: exp.Update, catalog: Catalog) -> list[exp.Expr]:
    table = expression.this
    if not isinstance(table, exp.Table) or not catalog.tables:
        return []
    assigned = _assignments(expression)
    where = expression.args.get("where")
    checks: list[exp.Expr] = []
    name = table.alias_or_name
    for key in catalog.info(table.name).foreign_keys:
        if key.parent.lower() == table.name.lower():
            continue
        if not any(column.lower() in assigned for column in key.columns):
            continue
        values = {
            column: assigned.get(column.lower(), exp.column(column, table=name))
            for column in key.columns
        }
        condition = _missing_parent(key, values)
        if where is not None:
            condition = exp.and_(where.this.copy(), condition)
        checks.append(_violation(table, condition, key, "is missing a row referred to"))
    for child, key in catalog.children(table.name):
        if child == table.name.lower() or not any(
            c.lower() in assigned for c in key.parent_columns
        ):
            continue
        # A referenced key may not change while child rows refer to it (ON UPDATE NO ACTION).
        rows = _source(table, where)
        condition = _referring(child, key, rows)
        checks.append(_violation(exp.to_table(child), condition, key, "is still referenced"))
    return checks


def _set_on_update_now(expression: exp.Update, catalog: Catalog) -> None:
    table = expression.this
    if not isinstance(table, exp.Table):
        return
    assigned = _assignments(expression)
    for column in catalog.info(table.name).on_update_now:
        if column.lower() not in assigned:
            expression.append(
                "expressions", exp.EQ(this=exp.column(column), expression=exp.CurrentTimestamp())
            )


def cleared_on_commit(catalog: Catalog) -> list[str]:
    """Return the tables whose rows a commit deletes (ON COMMIT DELETE ROWS)."""
    return [name for name, info in catalog.tables.items() if info.on_commit == "DELETE ROWS"]


def temporary_tables(catalog: Catalog) -> list[str]:
    """Return the global temporary tables (whose rows a new session does not see)."""
    return [name for name, info in catalog.tables.items() if info.on_commit is not None]
