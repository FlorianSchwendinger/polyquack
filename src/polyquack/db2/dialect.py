"""
The DB2 LUW sqlglot dialect, which sqlglot does not have.

It relies on sqlglot parser internals (`_parse_statement`, `_parse_term`, `_parse_types`,
`_parse_table`, `_match_text_seq`, `_tokens`); sqlglot is pinned in pyproject.toml and
tests/test_db2.py catches a break.
"""

from collections.abc import Collection
from typing import Final

from sqlglot import TokenType, exp
from sqlglot.dialects.dialect import Dialect, NormalizationStrategy
from sqlglot.parser import Parser
from sqlglot.tokens import Tokenizer

# DB2 labeled durations (`d + 3 DAYS`), by the DuckDB interval unit they become.
DB2_DURATION_UNITS: Final = {
    f"{unit}{plural}": unit
    for unit in ("YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND", "MICROSECOND")
    for plural in ("", "S")
}

# Clauses DB2 allows at the end of a statement that do not change its result here: an
# embedded database has one session, so isolation and optimizer hints have no effect.
_DB2_ISOLATION: Final = ("UR", "CS", "RS", "RR")
_DB2_LOCKS: Final = ("SHARE", "UPDATE", "EXCLUSIVE")


class DataChangeTable(exp.Expression):
    """
    DB2 `FINAL TABLE (INSERT ...)`, `NEW TABLE (...)` or `OLD TABLE (...)` in a FROM clause.

    `translate` turns `SELECT ... FROM FINAL TABLE (dml)` into `dml RETURNING ...`, or
    raises `TranslationError`; DuckDB never sees this node.
    """

    arg_types = {"this": True, "kind": True, "alias": False}  # noqa: RUF012 - sqlglot style


class DB2Tokenizer(Tokenizer):
    """DB2 LUW tokens: two-word special registers and DB2-only type names."""

    KEYWORDS = {  # noqa: RUF012 - sqlglot's Tokenizer declares this as a plain dict
        **Tokenizer.KEYWORDS,
        "CURRENT DATE": TokenType.CURRENT_DATE,
        "CURRENT TIME": TokenType.CURRENT_TIME,
        "CURRENT TIMESTAMP": TokenType.CURRENT_TIMESTAMP,
        "CURRENT SCHEMA": TokenType.CURRENT_SCHEMA,
        "CURRENT USER": TokenType.CURRENT_USER,
        "DECFLOAT": TokenType.DECFLOAT,
        "GRAPHIC": TokenType.CHAR,
        "VARGRAPHIC": TokenType.VARCHAR,
        "DBCLOB": TokenType.TEXT,
    }


class DB2Parser(Parser):
    """
    DB2 LUW parser.

    Beyond sqlglot's generic parser it reads labeled durations (`d + 3 DAYS`), `VALUES`
    as a statement, `FOR BIT DATA` types, data-change table references
    (`FROM FINAL TABLE (INSERT ...)`), and ignores trailing isolation, optimizer and
    read-only clauses (`WITH UR`, `OPTIMIZE FOR n ROWS`, `FOR READ ONLY`).
    """

    NO_PAREN_FUNCTIONS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **Parser.NO_PAREN_FUNCTIONS,
        TokenType.CURRENT_SCHEMA: exp.CurrentSchema,
    }

    def _parse_statement(self) -> exp.Expr | None:
        if self._match(TokenType.VALUES):
            statement: exp.Expr | None = self.expression(
                exp.Values(expressions=self._parse_csv(self._parse_value))
            )
        else:
            statement = super()._parse_statement()
        self._skip_statement_options()
        return statement

    def _skip_statement_options(self) -> None:
        while True:
            if self._match_text_seq("WITH") and self._match_texts(_DB2_ISOLATION):
                if self._match_text_seq("USE", "AND", "KEEP"):
                    if not self._match_texts(_DB2_LOCKS) or not self._match_text_seq("LOCKS"):
                        self.raise_error("Expecting SHARE, UPDATE or EXCLUSIVE LOCKS")
            elif self._match_text_seq("OPTIMIZE", "FOR"):
                if not self._match(TokenType.NUMBER) or not self._match_texts(("ROW", "ROWS")):
                    self.raise_error("Expecting OPTIMIZE FOR n ROWS")
            elif self._match_text_seq("FOR", "READ", "ONLY") or self._match_text_seq(
                "FOR", "FETCH", "ONLY"
            ):
                continue
            elif self._match_text_seq("SKIP", "LOCKED", "DATA"):
                continue
            else:
                return

    def _parse_term(self, parse_mod: bool = True) -> exp.Expr | None:
        # sqlglot's loop, with labeled durations as operands of + and -.
        this = self._parse_factor(parse_mod=parse_mod)
        if self._at_duration(this) and self._token_after_duration() in self._DURATION_FOLLOWERS:
            this = self._parse_duration(this)
        while self._match_set(self.TERM):
            klass = self.TERM[self._prev.token_type]
            comments = self._prev_comments
            expression = self._parse_factor(parse_mod=parse_mod)
            if klass in (exp.Add, exp.Sub) and self._at_duration(expression):
                expression = self._parse_duration(expression)
            this = self.expression(klass(this=this, expression=expression), comments=comments)
            if isinstance(this, exp.Collate):
                self._normalize_collate(this)
        return this

    _DURATION_FOLLOWERS: Final = frozenset({TokenType.PLUS, TokenType.DASH})

    def _at_duration(self, operand: exp.Expr | None) -> bool:
        token = self._curr
        return (
            operand is not None
            and token is not None
            and token.token_type not in (TokenType.STRING, TokenType.IDENTIFIER)
            and token.text.upper() in DB2_DURATION_UNITS
        )

    def _token_after_duration(self) -> TokenType | None:
        following = self._next
        return following.token_type if following is not None else None

    def _parse_duration(self, operand: exp.Expr | None) -> exp.Expr:
        unit = DB2_DURATION_UNITS[self._curr.text.upper()]
        self._advance()
        return self.expression(exp.Interval(this=operand, unit=exp.var(unit)))

    def _parse_types(
        self,
        check_func: bool = False,
        schema: bool = False,
        allow_identifiers: bool = True,
        with_collation: bool = False,
    ) -> exp.Expr | None:
        result: exp.Expr | None = super()._parse_types(
            check_func=check_func,
            schema=schema,
            allow_identifiers=allow_identifiers,
            with_collation=with_collation,
        )
        if isinstance(result, exp.DataType) and result.is_type(*exp.DataType.TEXT_TYPES):
            if self._match_text_seq("FOR", "BIT", "DATA"):
                return exp.DataType.build("BLOB")
            if self._match_text_seq("FOR", "SBCS", "DATA") or self._match_text_seq(
                "FOR", "MIXED", "DATA"
            ):
                return result
        return result

    def _parse_table(
        self,
        schema: bool = False,
        joins: bool = False,
        alias_tokens: Collection[TokenType] | None = None,
        parse_bracket: bool = False,
        is_db_reference: bool = False,
        parse_partition: bool = False,
        consume_pipe: bool = False,
    ) -> exp.Expr | None:
        if self._at_data_change_table():
            kind = self._curr.text.upper()
            self._advance(2)
            dml = self._parse_wrapped(self._parse_statement)
            alias = self._parse_table_alias(alias_tokens=alias_tokens or self.TABLE_ALIAS_TOKENS)
            node: exp.Expr = self.expression(DataChangeTable(this=dml, kind=kind, alias=alias))
            return node
        result: exp.Expr | None = super()._parse_table(
            schema=schema,
            joins=joins,
            alias_tokens=alias_tokens,
            parse_bracket=parse_bracket,
            is_db_reference=is_db_reference,
            parse_partition=parse_partition,
            consume_pipe=consume_pipe,
        )
        return result

    def _at_data_change_table(self) -> bool:
        tokens = self._tokens[self._index : self._index + 3]
        return (
            len(tokens) == 3
            and tokens[0].text.upper() in ("FINAL", "NEW", "OLD")
            and tokens[0].token_type != TokenType.IDENTIFIER
            and tokens[1].token_type == TokenType.TABLE
            and tokens[2].token_type == TokenType.L_PAREN
        )


class DB2(Dialect):
    """DB2 LUW: upper-case identifiers, NULLs sort high, and the parser above."""

    NORMALIZATION_STRATEGY = NormalizationStrategy.UPPERCASE
    NULL_ORDERING = "nulls_are_large"
    TYPED_DIVISION = True

    Tokenizer = DB2Tokenizer
    Parser = DB2Parser
