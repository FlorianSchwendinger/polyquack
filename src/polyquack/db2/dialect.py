"""
The DB2 LUW sqlglot dialect, which sqlglot does not have.

It relies on sqlglot parser internals (`_parse_statement`, `_parse_term`, `_parse_types`,
`_parse_table`, `_match_text_seq`, `_tokens`); sqlglot is pinned in pyproject.toml and
tests/test_db2.py catches a break.
"""

from collections.abc import Callable, Collection
from typing import Final

from sqlglot import TokenType, exp
from sqlglot.dialects.dialect import Dialect, NormalizationStrategy, build_formatted_time
from sqlglot.helper import seq_get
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

    # X'0102' (CHAR FOR BIT DATA) and BX'0102' (BINARY) are both bytes.
    HEX_STRINGS = [("X'", "'"), ("x'", "'"), ("BX'", "'"), ("bx'", "'")]  # noqa: RUF012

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
        # DB2 FLOAT is a DOUBLE (FLOAT(n) a REAL for n <= 24); REAL stays a 4-byte FLOAT.
        "FLOAT": TokenType.DOUBLE,
    }


def _cast(type_sql: str) -> Callable[[list[exp.Expr]], exp.Expr]:
    """Build DB2's cast functions (`INTEGER(x)`, `DOUBLE(x)`, ...): one argument only."""

    def build(args: list[exp.Expr]) -> exp.Expr:
        if len(args) != 1:
            return exp.Anonymous(this=type_sql, expressions=args)  # DuckDB rejects it
        return exp.Cast(this=args[0], to=exp.DataType.build(type_sql))

    return build


def _decimal(args: list[exp.Expr]) -> exp.Expr:
    """DECIMAL(x, precision = 15, scale = 0), as DB2 defines it."""
    precision = seq_get(args, 1)
    scale = seq_get(args, 2)
    p = precision.name if isinstance(precision, exp.Literal) else "15"
    s = scale.name if isinstance(scale, exp.Literal) else "0"
    return exp.Cast(this=args[0], to=exp.DataType.build(f"DECIMAL({p},{s})"))


def _days(args: list[exp.Expr]) -> exp.Expr:
    """DAYS(d): 1 for 0001-01-01, so the proleptic Gregorian ordinal (`date.toordinal()`)."""
    since = exp.DateDiff(
        this=exp.Cast(this=args[0], to=exp.DataType.build("DATE")),
        expression=exp.Cast(this=exp.Literal.string("0001-01-01"), to=exp.DataType.build("DATE")),
        unit=exp.var("DAY"),
    )
    return exp.Paren(this=exp.Add(this=since, expression=exp.Literal.number(1)))


def _microsecond(args: list[exp.Expr]) -> exp.Expr:
    """MICROSECOND(ts) is the fraction of the second; DuckDB's includes the seconds."""
    part = exp.Extract(this=exp.var("MICROSECOND"), expression=seq_get(args, 0))
    return exp.Paren(this=exp.Mod(this=part, expression=exp.Literal.number(1_000_000)))


def _translate(args: list[exp.Expr]) -> exp.Expr:
    """DB2 TRANSLATE(x, to, from) puts `to` before `from`; TRANSLATE(x) is UPPER(x)."""
    if len(args) == 1:
        return exp.Upper(this=args[0])
    if len(args) == 3:
        return exp.Anonymous(this="TRANSLATE", expressions=[args[0], args[2], args[1]])
    return exp.Anonymous(this="DB2_TRANSLATE", expressions=args)  # DuckDB rejects it


_TO_TIMESTAMP: Final = build_formatted_time(exp.StrToTime, "oracle")  # Oracle's format models


class DB2Parser(Parser):
    """
    DB2 LUW parser.

    Beyond sqlglot's generic parser it reads labeled durations (`d + 3 DAYS`), `VALUES`
    as a statement, `FOR BIT DATA` types, data-change table references
    (`FROM FINAL TABLE (INSERT ...)`), and ignores trailing isolation, optimizer and
    read-only clauses (`WITH UR`, `OPTIMIZE FOR n ROWS`, `FOR READ ONLY`).
    """

    FUNCTIONS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **Parser.FUNCTIONS,
        "INTEGER": _cast("INT"),
        "INT": _cast("INT"),
        "BIGINT": _cast("BIGINT"),
        "SMALLINT": _cast("SMALLINT"),
        "DOUBLE": _cast("DOUBLE"),
        "FLOAT": _cast("DOUBLE"),
        "REAL": _cast("REAL"),
        "VARCHAR": _cast("VARCHAR"),
        "DECIMAL": _decimal,
        "DEC": _decimal,
        "DAYS": _days,
        "MICROSECOND": _microsecond,
        "TRANSLATE": _translate,
        # CHAR(x) depends on the type of x: `rewrites._char` (sqlglot reads it as CHR).
        "CHAR": lambda args: exp.Anonymous(this="CHAR", expressions=args),
        "VALUE": lambda args: exp.Coalesce(this=seq_get(args, 0), expressions=args[1:]),
        "POSSTR": lambda args: exp.StrPosition(this=seq_get(args, 0), substr=seq_get(args, 1)),
        "STRIP": lambda args: (
            exp.Trim(this=args[0])
            if len(args) == 1
            else exp.Anonymous(this="STRIP", expressions=args)
        ),
        # Format models as Oracle's: polyquack formats them itself (`oracle_format`).
        "VARCHAR_FORMAT": exp.ToChar.from_arg_list,
        "TO_CHAR": exp.ToChar.from_arg_list,
        "TIMESTAMP_FORMAT": _TO_TIMESTAMP,
        "TO_DATE": _TO_TIMESTAMP,
        "TO_TIMESTAMP": _TO_TIMESTAMP,
    }
    # CHAR(x) is not CHR(x) in DB2 (see FUNCTIONS).
    FUNCTION_PARSERS = {k: v for k, v in Parser.FUNCTION_PARSERS.items() if k != "CHAR"}  # noqa: RUF012
    NO_PAREN_FUNCTION_PARSERS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **Parser.NO_PAREN_FUNCTION_PARSERS,
        "NEXT": lambda self: self._parse_next_value_for(),
        "PREVIOUS": lambda self: self._parse_previous_value_for(),
    }
    NO_PAREN_FUNCTIONS = {  # noqa: RUF012 - sqlglot's Parser declares this as a plain dict
        **Parser.NO_PAREN_FUNCTIONS,
        TokenType.CURRENT_SCHEMA: exp.CurrentSchema,
    }

    def _parse_previous_value_for(self) -> exp.Expr | None:
        """PREVIOUS VALUE FOR s: the sequence's last value in this session (currval)."""
        if not self._match_text_seq("VALUE", "FOR"):
            self._retreat(self._index - 1)
            return None
        sequence = self._parse_table_parts()
        if sequence is None:
            self.raise_error("Expecting a sequence name")
            return None
        name = exp.Literal.string(sequence.sql("duckdb"))
        return self.expression(exp.Anonymous(this="currval", expressions=[name]))

    def _parse_generated_as_identity(
        self,
    ) -> (
        exp.GeneratedAsIdentityColumnConstraint
        | exp.ComputedColumnConstraint
        | exp.GeneratedAsRowColumnConstraint
    ):
        """
        Parse GENERATED ... AS IDENTITY with DB2's options, which commas may separate.

        Only START WITH and INCREMENT BY matter here; CACHE, CYCLE, MINVALUE and the
        like are read and ignored. Anything else is sqlglot's (GENERATED ... AS (expr)).
        """
        index = self._index
        always = not self._match_text_seq("BY", "DEFAULT")
        if always:
            self._match_text_seq("ALWAYS")
        self._match(TokenType.ALIAS)
        if not self._match_text_seq("IDENTITY"):
            self._retreat(index)
            return super()._parse_generated_as_identity()
        node = exp.GeneratedAsIdentityColumnConstraint(this=always)
        if self._match(TokenType.L_PAREN):
            while not self._match(TokenType.R_PAREN):
                if self._curr is None:
                    self.raise_error("Expecting )")
                    break
                if self._match_text_seq("START", "WITH"):
                    node.set("start", self._parse_bitwise())
                elif self._match_text_seq("INCREMENT", "BY"):
                    node.set("increment", self._parse_bitwise())
                else:
                    self._advance()  # a comma, or an option without effect here
        return self.expression(node)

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
