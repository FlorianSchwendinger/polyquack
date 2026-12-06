"""
Result column names as each database's driver reports them in `cursor.description`.

DuckDB names an unaliased expression after its own SQL (`count_star()`); the databases
each have their own rule:

- Oracle: the expression as written, upper-cased, without blanks (`COUNT(*)`, `'A'||NAME`).
- DB2: the column's position (`1`, `2`, ...).
- PostgreSQL: the function's name (`count`), `case`, or `?column?` (FigureColname).
- MySQL: the expression exactly as written.
- SQL Server: an empty name.

Column references and aliases keep their name, folded to upper case (Oracle, DB2) or
lower case (PostgreSQL) unless quoted. Names of `*` come from DuckDB: polyquack creates
tables with the names folded as the database folds them (see `translate`).
"""

import re
from collections.abc import Sequence
from typing import Final

import sqlglot
from sqlglot import TokenType, exp
from sqlglot.tokenizer_core import Token

# Marks a `*` projection: its names are DuckDB's, however many columns it expands to.
STAR: Final = "*"

# Dialects whose names polyquack computes; others report DuckDB's names.
NAMED_DIALECTS: Final = frozenset({"oracle", "db2", "postgres", "mysql", "tsql"})

# PostgreSQL's names for casts of a value without a name (`'1'::int` is `int4`).
_POSTGRES_TYPE_NAMES: Final = {
    exp.DataType.Type.INT: "int4",
    exp.DataType.Type.BIGINT: "int8",
    exp.DataType.Type.SMALLINT: "int2",
    exp.DataType.Type.TEXT: "text",
    exp.DataType.Type.VARCHAR: "varchar",
    exp.DataType.Type.CHAR: "bpchar",
    exp.DataType.Type.DECIMAL: "numeric",
    exp.DataType.Type.DATE: "date",
    exp.DataType.Type.TIMESTAMP: "timestamp",
    exp.DataType.Type.BOOLEAN: "bool",
    exp.DataType.Type.DOUBLE: "float8",
    exp.DataType.Type.FLOAT: "float4",
}

# Tokens that end a select list at depth 0.
_LIST_END: Final = frozenset(
    {
        TokenType.FROM,
        TokenType.INTO,
        TokenType.WHERE,
        TokenType.GROUP_BY,
        TokenType.HAVING,
        TokenType.ORDER_BY,
        TokenType.UNION,
        TokenType.EXCEPT,
        TokenType.INTERSECT,
        TokenType.LIMIT,
        TokenType.FETCH,
        TokenType.OFFSET,
        TokenType.WINDOW,
        TokenType.QUALIFY,
    }
)


def statement_sources(sql: str, read: str | type[sqlglot.Dialect]) -> list[list[Token]]:
    """Split the tokens of `sql` at top-level semicolons, as `sqlglot.parse` splits it."""
    tokens = sqlglot.Dialect.get_or_raise(read).tokenize(sql)
    chunks: list[list[Token]] = [[]]
    depth = 0
    for token in tokens:
        if token.token_type == TokenType.L_PAREN:
            depth += 1
        elif token.token_type == TokenType.R_PAREN:
            depth -= 1
        if token.token_type == TokenType.SEMICOLON and depth == 0:
            chunks.append([])
        else:
            chunks[-1].append(token)
    if not chunks[-1] and len(chunks) > 1:
        chunks.pop()  # a final semicolon
    return chunks


def column_names(
    expression: exp.Expr, tokens: Sequence[Token], sql: str, dialect: str
) -> tuple[str, ...] | None:
    """
    Return the names of the columns `expression` returns, with `STAR` for each `*`.

    None when polyquack keeps DuckDB's names (other statements and dialects).
    """
    if dialect not in NAMED_DIALECTS:
        return None
    query = expression
    while isinstance(query, exp.SetOperation):
        query = query.this
    while isinstance(query, exp.Subquery):
        query = query.this
    if isinstance(query, exp.Values):
        if dialect != "db2":
            return None
        width = len(query.expressions[0].expressions) if query.expressions else 0
        return tuple(str(position) for position in range(1, width + 1))
    if isinstance(expression, (exp.Insert, exp.Update, exp.Delete)):
        returning = expression.args.get("returning")
        projections = returning.expressions if isinstance(returning, exp.Returning) else []
        texts = [projection.sql() for projection in projections]
    elif isinstance(query, exp.Select):
        projections = query.expressions
        texts = _projection_texts(tokens, sql, len(projections))
    else:
        return None
    return tuple(
        _name(projection, text, position, dialect)
        for position, (projection, text) in enumerate(zip(projections, texts, strict=True), 1)
    )


def _projection_texts(tokens: Sequence[Token], sql: str, count: int) -> list[str]:
    """Return the source text of each item of the first top-level select list ('' if unknown)."""
    depth = 0
    start = None
    for index, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            depth += 1
        elif token.token_type == TokenType.R_PAREN:
            depth -= 1
        elif token.token_type == TokenType.SELECT and depth == 0:
            start = index + 1
            break
    if start is None:
        return [""] * count
    items: list[list[Token]] = [[]]
    depth = 0
    for token in tokens[start:]:
        kind = token.token_type
        if depth == 0 and kind in _LIST_END:
            break
        if kind == TokenType.L_PAREN:
            depth += 1
        elif kind == TokenType.R_PAREN:
            depth -= 1
        if kind == TokenType.COMMA and depth == 0:
            items.append([])
        else:
            items[-1].append(token)
    if items and items[0] and items[0][0].token_type in (TokenType.DISTINCT, TokenType.ALL):
        items[0] = items[0][1:]
    if len(items) != count:
        return [""] * count
    return [sql[item[0].start : item[-1].end + 1] if item else "" for item in items]


def _name(projection: exp.Expr, text: str, position: int, dialect: str) -> str:
    if isinstance(projection, exp.Star) or (
        isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
    ):
        return STAR
    if isinstance(projection, exp.Alias):
        return _identifier(projection.args["alias"], dialect)
    if isinstance(projection, exp.Column):
        return _identifier(projection.this, dialect)
    match dialect:
        case "oracle":
            return re.sub(r"\s+", "", text or projection.sql("oracle")).upper()
        case "db2":
            return str(position)
        case "mysql":
            return text or projection.sql("mysql")
        case "postgres":
            return _postgres_name(projection, text)
    return ""  # SQL Server


def _identifier(identifier: exp.Expr, dialect: str) -> str:
    name = identifier.name
    if isinstance(identifier, exp.Identifier) and identifier.quoted:
        return name
    if dialect in ("oracle", "db2"):
        return name.upper()
    if dialect == "postgres":
        return name.lower()
    return name


def _postgres_name(node: exp.Expr, text: str) -> str:
    """PostgreSQL's FigureColname for an expression without an alias."""
    if isinstance(node, exp.Column):
        return node.name.lower() if not node.this.quoted else node.name
    if isinstance(node, exp.Paren):
        return _postgres_name(node.this, "")
    if isinstance(node, exp.Cast):
        inner = _postgres_name(node.this, "")
        if inner != "?column?":
            return inner
        return _POSTGRES_TYPE_NAMES.get(node.to.this, "?column?")
    if isinstance(node, exp.Case):
        default = node.args.get("default")
        if isinstance(default, exp.Column):
            return _postgres_name(default, "")
        return "case"
    if isinstance(node, exp.Window):
        return _postgres_name(node.this, text)
    if isinstance(node, exp.Trim):
        # TRIM(x) runs btrim; TRIM(LEADING ...) ltrim and TRIM(TRAILING ...) rtrim.
        position = str(node.args.get("position") or "").upper()
        return {"LEADING": "ltrim", "TRAILING": "rtrim"}.get(position, "btrim")
    if isinstance(node, exp.Exists):
        return "exists"
    if isinstance(node, exp.Array):
        return "array"
    if isinstance(node, exp.Func):
        # The function's name as written: sqlglot may call it something else.
        match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", text)
        if match:
            return match.group(1).lower()
        return node.sql_name().lower() if not isinstance(node, exp.Anonymous) else node.name.lower()
    return "?column?"
