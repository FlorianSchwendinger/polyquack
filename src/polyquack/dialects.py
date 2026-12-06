"""
sqlglot dialects that read what the stock sqlglot parsers reject.

sqlglot's stock Oracle and MySQL parsers reject two bind forms that applications use:
Oracle positional binds `:1`, `:2`, and the MySQL driver placeholder `%s`. The
parsers below read them as parameters, so no text is rewritten before parsing.
T-SQL gets `DELETE ... OUTPUT ... WHERE`. DB2 LUW, which sqlglot lacks, is in `polyquack.db2`.

They rely on sqlglot parser internals (`PLACEHOLDER_PARSERS`, `_parse_primary`,
`_curr`, `_next`, `_advance`). sqlglot is pinned in pyproject.toml and the bind
tests catch a break.
"""

from collections.abc import Callable, Collection
from typing import Final

from sqlglot import TokenType, exp
from sqlglot.dialects.mysql import MySQL
from sqlglot.dialects.oracle import Oracle
from sqlglot.dialects.tsql import TSQL
from sqlglot.parser import Parser

# sqlglot exposes its parser classes as dialect attributes (`Oracle.Parser`), which mypy
# does not accept as base classes. The `valid-type` / `misc` ignores below are for that.
_OracleBase: Final[type[Parser]] = Oracle.Parser
_MySQLBase: Final[type[Parser]] = MySQL.Parser
_TSQLBase: Final[type[Parser]] = TSQL.Parser

_ORACLE_COLON_PARSER: Final[Callable[[Parser], exp.Expr | None]] = _OracleBase.PLACEHOLDER_PARSERS[
    TokenType.COLON
]


# Node meta key: offset of a bind's `:` in the source SQL. python-oracledb binds a list of
# values by placeholder occurrence, left to right, and sqlglot's tree order is not text order.
BIND_POSITION: Final = "polyquack_bind_position"


def _oracle_colon(parser: Parser) -> exp.Expr | None:
    """Parse `:N` as numbered parameter N; any other `:` form uses Oracle's own parser."""
    colon = parser._prev
    result: exp.Expr | None
    if parser._match(TokenType.NUMBER):
        result = parser.expression(exp.Parameter(this=exp.Literal.number(parser._prev.text)))
    else:
        result = _ORACLE_COLON_PARSER(parser)
    if result is not None and colon is not None:
        result.meta[BIND_POSITION] = colon.start
    return result


class OracleBindsParser(_OracleBase):  # type: ignore[misc,valid-type]
    """
    Oracle parser that also accepts positional binds `:1`, `:2`, ...

    TO_CHAR always parses to `ToChar` with the format as written: sqlglot turns it into a
    strftime-style `TimeToStr` for date literals, which loses Oracle's element case
    (MON vs Mon) and FM. polyquack formats TO_CHAR itself (`oracle_format`).
    """

    PLACEHOLDER_PARSERS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **_OracleBase.PLACEHOLDER_PARSERS,
        TokenType.COLON: _oracle_colon,
    }
    FUNCTIONS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **_OracleBase.FUNCTIONS,
        "TO_CHAR": exp.ToChar.from_arg_list,
    }


class MySQLPlaceholdersParser(_MySQLBase):  # type: ignore[misc,valid-type]
    """MySQL parser that also accepts the driver placeholder `%s` and REPLACE INTO."""

    STATEMENT_PARSERS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **_MySQLBase.STATEMENT_PARSERS,
        TokenType.REPLACE: lambda self: self._parse_replace_into(),
    }

    def _parse_replace_into(self) -> exp.Expr:
        """REPLACE INTO t ...: an INSERT that first deletes rows with the same key."""
        insert: exp.Expr = self._parse_insert()
        insert.set("alternative", "REPLACE")
        return insert

    def _parse_primary(self) -> exp.Expr | None:
        current = self._curr
        following = self._next
        if (
            current is not None
            and following is not None
            and current.token_type == TokenType.MOD
            and following.token_type == TokenType.VAR
            and following.text == "s"
            and following.start == current.end + 1
        ):
            self._advance(2)
            return exp.Placeholder()
        result: exp.Expr | None = super()._parse_primary()
        return result


class OracleBinds(Oracle):
    """Oracle dialect that also accepts positional binds `:1`, `:2`, ..."""

    Parser = OracleBindsParser


class MySQLPlaceholdersTokenizer(MySQL.Tokenizer):
    """MySQL tokens, with REPLACE as a statement (sqlglot keeps it as raw command text)."""

    COMMANDS = MySQL.Tokenizer.COMMANDS - {TokenType.REPLACE}


class MySQLPlaceholders(MySQL):
    """MySQL dialect that also accepts the driver placeholder `%s` and REPLACE INTO."""

    Tokenizer = MySQLPlaceholdersTokenizer
    Parser = MySQLPlaceholdersParser


def _clustered(kind: type[exp.Expr]) -> Callable[[Parser], exp.Expr]:
    """CLUSTERED / NONCLUSTERED with or without a column list (T-SQL omits it on a column)."""

    def parse(parser: Parser) -> exp.Expr:
        if not parser._match(TokenType.L_PAREN, advance=False):
            return exp.var(kind.__name__)  # a marker that `translate` removes
        node: exp.Expr = parser.expression(
            kind(this=parser._parse_wrapped_csv(parser._parse_ordered))
        )
        return node

    return parse


class TSQLOutputParser(_TSQLBase):  # type: ignore[misc,valid-type]
    """T-SQL parser that also accepts `DELETE FROM t OUTPUT ... WHERE ...` and `KEY CLUSTERED`."""

    CONSTRAINT_PARSERS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **_TSQLBase.CONSTRAINT_PARSERS,
        "CLUSTERED": _clustered(exp.ClusteredColumnConstraint),
        "NONCLUSTERED": _clustered(exp.NonClusteredColumnConstraint),
    }

    def _parse_delete(self, alias_tokens: Collection[TokenType] | None = None) -> exp.Delete:
        # sqlglot reads OUTPUT before FROM or after WHERE; T-SQL puts it after the table.
        hint = self._parse_hint()
        tables = None
        if not self._match(TokenType.FROM, advance=False):
            tables = self._parse_csv(lambda: self._parse_table(alias_tokens=alias_tokens))
        returning = self._parse_returning()
        this = self._match(TokenType.FROM) and self._parse_table(
            joins=True, alias_tokens=alias_tokens
        )
        returning = returning or self._parse_returning()
        if not this and tables and len(tables) == 1:
            this, tables = tables[0], None  # DELETE t OUTPUT ... WHERE ...
        node: exp.Delete = self.expression(
            exp.Delete(
                hint=hint,
                tables=tables or None,
                this=this,
                where=self._parse_where(),
                returning=returning or self._parse_returning(),
            )
        )
        return node


class TSQLOutput(TSQL):
    """T-SQL dialect that also accepts `DELETE FROM t OUTPUT ... WHERE ...`."""

    Parser = TSQLOutputParser
