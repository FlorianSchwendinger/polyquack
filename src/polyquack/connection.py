"""A DuckDB database that accepts SQL in a declared dialect."""

from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import duckdb

from polyquack import oracle_format
from polyquack.binds import BoundValues, Params, bind_all
from polyquack.convert import row_converter
from polyquack.cursor import Cursor
from polyquack.errors import ConnectionClosedError, TransactionAbortedError, map_duckdb_error
from polyquack.result import QueryResult
from polyquack.translate import (
    COMMENT_PREFIX,
    ORACLE_TO_CHAR_DATE,
    ORACLE_TO_CHAR_NUMBER,
    STATEMENT_NOW,
    STATEMENT_TIME_DIALECTS,
    STATEMENT_UTC_NOW,
    Control,
    TranslatedStatement,
    translate,
    validate_dialect,
)


class Connection:
    """
    Runs translated SQL on one DuckDB file.

    Statements stay pending until `commit()`. `rollback()` and `close()` discard them.
    With `autocommit=True` each successful statement is committed at once, except inside
    an explicit transaction: a `BEGIN` statement suspends autocommit until a `COMMIT` or
    `ROLLBACK` statement, or `commit()` / `rollback()`.

    A failing statement discards all pending work, because DuckDB has no SAVEPOINT and
    cannot undo one statement alone. The transaction then stays aborted, as in PostgreSQL:
    every statement and `commit()` raise `TransactionAbortedError` until `rollback()` (or a
    `ROLLBACK` statement) is called. This keeps code that expects Oracle/SQL Server style
    statement-level undo from committing nothing without noticing.
    """

    def __init__(self, path: Path, dialect: str, *, autocommit: bool = False) -> None:
        self._dialect = validate_dialect(dialect)
        self._autocommit = autocommit
        self._aborted_by: str | None = None
        # An explicit BEGIN under autocommit suspends autocommit until COMMIT or ROLLBACK.
        self._explicit = False
        self._conn: duckdb.DuckDBPyConnection | None = duckdb.connect(str(path))
        if self._dialect == "oracle":
            _register_oracle_functions(self._conn)
        self._statement_start = datetime.now(UTC)
        if self._dialect in STATEMENT_TIME_DIALECTS:
            self._register_statement_time(self._conn)
        self._conn.execute("BEGIN")

    @property
    def dialect(self) -> str:
        """Source dialect used to translate SQL."""
        return self._dialect

    @property
    def aborted(self) -> bool:
        """Whether an earlier error aborted the transaction; `rollback()` clears it."""
        return self._aborted_by is not None

    @property
    def autocommit(self) -> bool:
        """Whether each successful statement is committed immediately."""
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._autocommit = value

    def cursor(self) -> Cursor:
        """Return a new cursor bound to this connection."""
        self._open()
        return Cursor(self)

    def execute(self, sql: str, params: Params = None) -> list[tuple[Any, ...]]:
        """
        Translate and run `sql`; return the rows of the last statement.

        `params` is a sequence (bound by position) or a mapping (bound by name, keys
        case-insensitive, `:`/`@`/`$` prefix optional). Values are checked against every
        statement's binds before any statement runs.

        Raises:
            ConnectionClosedError: If the connection is closed.
            TranslationError: If the SQL cannot be translated.
            ProgrammingError: If bind values are missing, left over or of the wrong kind.
                Nothing runs and the transaction is not aborted.
            TransactionAbortedError: If an earlier error aborted the transaction and
                `rollback()` has not been called since.
            DatabaseError: A DB-API subclass matching the DuckDB error. Pending work is
                discarded and, without autocommit, the transaction stays aborted.

        """
        return self.query(sql, params).rows

    def query(self, sql: str, params: Params = None) -> QueryResult:
        """Like `execute`, but also return column names and the affected-row count."""
        conn = self._open()
        statements = translate(sql, self._dialect, self._catalog_schema())
        bound = bind_all(statements, params)
        outcome = QueryResult(rows=[], columns=())
        try:
            index = 0
            while index < len(statements):
                statement = statements[index]
                text, values = bound[index]
                if self._aborted_by is not None and statement.control is not Control.ROLLBACK:
                    raise self._aborted_error()
                outcome = self._run_one(conn, statement, text, values)
                if self._autocommit and not self._explicit and statement.control is None:
                    self.commit()
                if statement.is_ddl and index + 1 < len(statements):
                    # Later statements may use the tables this one changed: translate them
                    # again with the new catalog (operator types, result types).
                    fresh = translate(sql, self._dialect, self._catalog_schema())
                    if len(fresh) == len(statements):
                        rest = fresh[index + 1 :]
                        statements = statements[: index + 1] + rest
                        bound = bound[: index + 1] + bind_all(rest, params, check_unused=False)
                index += 1
        except duckdb.Error as exc:
            self._restart()
            if not self._autocommit or self._explicit:
                self._aborted_by = str(exc)
            raise map_duckdb_error(exc) from exc
        return outcome

    def _run_one(
        self,
        conn: duckdb.DuckDBPyConnection,
        statement: TranslatedStatement,
        text: str,
        values: BoundValues,
    ) -> QueryResult:
        """Run one statement as `text` (its SQL in the form the bind values need)."""
        if statement.control is Control.COMMIT:
            self.commit()
            return QueryResult(rows=[], columns=())
        if statement.control is Control.ROLLBACK:
            self.rollback()
            return QueryResult(rows=[], columns=())
        if statement.control is Control.BEGIN:
            # A transaction is always open. Under autocommit, BEGIN starts an explicit one
            # that lasts until COMMIT or ROLLBACK; without autocommit it changes nothing.
            if self._autocommit:
                self._explicit = True
            return QueryResult(rows=[], columns=())
        self._statement_start = datetime.now(UTC)
        result = conn.execute(text, values)
        columns = tuple(str(column[0]) for column in result.description or ())
        returns_rows = statement.returns_rows
        if returns_rows is None:
            # SHOW, DESCRIBE, PRAGMA, DDL, ...: DuckDB answers statements without rows with
            # a single "Count" or "Success" status column.
            returns_rows = bool(columns) and columns not in (("Count",), ("Success",))
        if not returns_rows:
            return QueryResult(rows=[], columns=(), rowcount=result.rowcount)
        rows = result.fetchall()
        convert = row_converter(self._dialect, statement.output_types, len(columns))
        if convert is not None:
            rows = [convert(row) for row in rows]
        # DML with RETURNING reports the affected rows, as psycopg and python-oracledb do.
        rowcount = len(rows) if statement.is_dml else -1
        return QueryResult(rows=rows, columns=columns, rowcount=rowcount)

    def explain(self, sql: str) -> list[str]:
        """
        Return the DuckDB statements `execute` would run, without running them.

        Transaction-control statements appear as `-- polyquack: <action>` comments.
        """
        self._open()
        return [
            f"-- polyquack: {statement.control.value}" if statement.control else statement.sql
            for statement in translate(sql, self._dialect, self._catalog_schema())
        ]

    def commit(self) -> None:
        """
        Make pending statements permanent.

        Raises:
            TransactionAbortedError: If an earlier error aborted the transaction. Nothing is
                committed and the transaction stays aborted until `rollback()`.
            DatabaseError: A DB-API subclass if DuckDB cannot commit (for example
                `IntegrityError` for a key another connection committed first). The pending
                work is discarded and a new transaction is open.

        """
        conn = self._open()
        if self._aborted_by is not None:
            raise self._aborted_error()
        try:
            conn.execute("COMMIT")
        except duckdb.Error as exc:
            # A failed COMMIT (for example a key another connection committed first)
            # rolls the transaction back and leaves none open: start a clean one.
            self._restart()
            self._explicit = False
            raise map_duckdb_error(exc) from exc
        self._begin(conn)
        self._explicit = False

    def rollback(self) -> None:
        """Discard pending statements and clear an aborted transaction."""
        self._restart()
        self._aborted_by = None
        self._explicit = False

    def _restart(self) -> None:
        """Roll back the DuckDB transaction, if one is open, and open a new one."""
        conn = self._open()
        try:
            conn.execute("ROLLBACK")
        except duckdb.TransactionException:
            pass  # No transaction is open, for example after a failed COMMIT.
        self._begin(conn)

    @staticmethod
    def _begin(conn: duckdb.DuckDBPyConnection) -> None:
        try:
            conn.execute("BEGIN")
        except duckdb.Error as exc:
            raise map_duckdb_error(exc) from exc

    def _aborted_error(self) -> TransactionAbortedError:
        return TransactionAbortedError(
            f"Transaction aborted by an earlier error ({self._aborted_by}); its pending work "
            "was discarded. Call rollback() before running more statements."
        )

    def close(self) -> None:
        """Roll back pending statements and close the file. Safe to call twice."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _catalog_schema(self) -> dict[str, dict[str, str]] | None:
        """
        Table -> column -> declared type, read from DuckDB, in column order.

        T-SQL, PostgreSQL and DB2 use it to type operators; Oracle and MySQL to convert results
        by declared type. Types DuckDB cannot express are read from the column comment
        (MySQL `BIT(n)`, Oracle `FLOAT`).
        """
        if self._dialect not in ("tsql", "postgres", "oracle", "mysql", "db2"):
            return None
        rows = (
            self._open()
            .execute(
                "SELECT table_name, column_name, data_type, comment FROM duckdb_columns() "
                "WHERE NOT internal ORDER BY table_name, column_index"
            )
            .fetchall()
        )
        schema: dict[str, dict[str, str]] = {}
        for table, column, data_type, comment in rows:
            declared = str(data_type)
            if str(comment or "").startswith(COMMENT_PREFIX):
                declared = str(comment)[len(COMMENT_PREFIX) :]
            schema.setdefault(str(table), {})[str(column)] = declared
        return schema

    def _register_statement_time(self, conn: duckdb.DuckDBPyConnection) -> None:
        """
        Register the functions that give the time the current statement started.

        `translate` puts them in place of the current-time functions (`STATEMENT_NOW`).
        Without side effects DuckDB calls each once per statement, so every row of a
        statement sees the same time, as in the real databases.
        """
        from duckdb.sqltypes import TIMESTAMP  # noqa: PLC0415 - only some dialects

        def local_now() -> datetime:
            return self._statement_start.astimezone().replace(tzinfo=None)

        def utc_now() -> datetime:
            return self._statement_start.replace(tzinfo=None)

        conn.create_function(STATEMENT_NOW, local_now, [], TIMESTAMP, side_effects=False)
        conn.create_function(STATEMENT_UTC_NOW, utc_now, [], TIMESTAMP, side_effects=False)

    def _open(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            raise ConnectionClosedError("Connection is closed")
        return self._conn

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def _register_oracle_functions(conn: duckdb.DuckDBPyConnection) -> None:
    """Register the DuckDB functions that Oracle TO_CHAR translates to (see `oracle_format`)."""
    from duckdb.sqltypes import TIMESTAMP, VARCHAR  # noqa: PLC0415 - Oracle only

    conn.create_function(
        ORACLE_TO_CHAR_DATE, oracle_format.format_datetime, [TIMESTAMP, VARCHAR], VARCHAR
    )
    conn.create_function(
        ORACLE_TO_CHAR_NUMBER, oracle_format.format_number, [VARCHAR, VARCHAR], VARCHAR
    )


def connect(path: str | Path, dialect: str, *, autocommit: bool = False) -> Connection:
    """
    Open a DuckDB file that accepts SQL in `dialect`.

    Raises:
        UnsupportedDialectError: If the dialect is unknown to sqlglot.

    """
    return Connection(Path(path), dialect, autocommit=autocommit)
