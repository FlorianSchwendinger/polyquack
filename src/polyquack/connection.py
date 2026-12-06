"""A DuckDB database that accepts SQL in a declared dialect."""

from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import duckdb
from sqlglot import exp

from polyquack import oracle_format, tables
from polyquack.binds import BoundValues, Params, bind_all
from polyquack.convert import row_converter
from polyquack.cursor import Cursor
from polyquack.errors import ConnectionClosedError, TransactionAbortedError, map_duckdb_error
from polyquack.names import STAR
from polyquack.result import QueryResult
from polyquack.translate import (
    COMMENT_PREFIX,
    DEFAULT_COLLATION,
    IDENTITY_DIALECTS,
    LAST_IDENTITY,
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
        collation = DEFAULT_COLLATION.get(self._dialect)
        if collation is not None:
            self._conn.execute(f"SET default_collation = '{collation}'")
        if self._dialect in ("oracle", "db2"):  # DB2 VARCHAR_FORMAT uses Oracle's formats
            _register_oracle_functions(self._conn)
        self._statement_start = datetime.now(UTC)
        # The last identity value an INSERT generated (SCOPE_IDENTITY(), LAST_INSERT_ID()),
        # and each table's identity sequence (None: none), forgotten after DDL.
        self._last_identity: int | None = None
        self._identity_sequences: dict[str, str | None] = {}
        # Translations by SQL text, and the catalog they were made with (see `_translated`).
        self._translations: dict[str, list[TranslatedStatement]] = {}
        self._schema: dict[str, dict[str, str]] | None = None
        self._tables: tables.Catalog | None = None
        if self._dialect in IDENTITY_DIALECTS:
            self._register_last_identity(self._conn)
        if self._dialect in STATEMENT_TIME_DIALECTS:
            self._register_statement_time(self._conn)
        self._conn.execute("BEGIN")
        # A new session does not see the rows of global temporary tables.
        self._clear_temporary_rows(tables.temporary_tables(self._table_catalog()))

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
        statements = self._translated(sql)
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
                    fresh = translate(
                        sql, self._dialect, self._catalog_schema(), self._table_catalog()
                    )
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
        if statement.column_names is not None:
            columns = _driver_names(statement.column_names, columns)
        rows = result.fetchall() if returns_rows else []
        rowcount = result.rowcount
        if statement.is_ddl:
            self._catalog_changed()
        lastrowid = None
        if statement.insert_table is not None and self._dialect in IDENTITY_DIALECTS:
            # After fetching: another query on `conn` would discard the rows.
            lastrowid = self._note_identity(conn, statement.insert_table, rowcount)
        if not returns_rows:
            return QueryResult(rows=[], columns=(), rowcount=rowcount, lastrowid=lastrowid)
        convert = row_converter(self._dialect, statement.output_types, len(columns))
        if convert is not None:
            rows = [convert(row) for row in rows]
        # DML with RETURNING reports the affected rows, as psycopg and python-oracledb do.
        rowcount = len(rows) if statement.is_dml else -1
        return QueryResult(rows=rows, columns=columns, rowcount=rowcount, lastrowid=lastrowid)

    def explain(self, sql: str) -> list[str]:
        """
        Return the DuckDB statements `execute` would run, without running them.

        Transaction-control statements appear as `-- polyquack: <action>` comments.
        """
        self._open()
        return [
            f"-- polyquack: {statement.control.value}" if statement.control else statement.sql
            for statement in self._translated(sql)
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
            self._clear_temporary_rows(tables.cleared_on_commit(self._table_catalog()))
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
        self._catalog_changed()  # the rollback may undo DDL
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

    def _translated(self, sql: str) -> list[TranslatedStatement]:
        """
        Translate `sql`, reusing an earlier translation while the catalog is unchanged.

        Translation depends on the catalog (column types), so the cache is emptied by
        `_catalog_changed`: after this connection's DDL and after a rollback. DDL that
        another connection commits to the same file is seen after that.
        """
        cached = self._translations.get(sql)
        if cached is None:
            cached = translate(sql, self._dialect, self._catalog_schema(), self._table_catalog())
            if len(self._translations) >= _TRANSLATION_CACHE_SIZE:
                self._translations.pop(next(iter(self._translations)))  # the oldest
            self._translations[sql] = cached
        return cached

    def _catalog_changed(self) -> None:
        self._translations.clear()
        self._schema = None
        self._tables = None
        self._identity_sequences.clear()

    def _catalog_schema(self) -> dict[str, dict[str, str]] | None:
        if self._schema is None:
            self._schema = self._read_catalog_schema()
        return self._schema or None

    def _table_catalog(self) -> tables.Catalog:
        """Foreign keys and other table settings (`tables`), primary keys and column order."""
        if self._tables is None:
            conn = self._open()
            settings = {
                str(name).lower(): info
                for name, comment in conn.execute(
                    "SELECT table_name, comment FROM duckdb_tables() WHERE comment LIKE ?",
                    [tables.TABLE_COMMENT_PREFIX + "%"],
                ).fetchall()
                if (info := tables.TableInfo.from_comment(comment)) is not None
            }
            keys = {
                str(name).lower(): tuple(str(c) for c in columns)
                for name, columns in conn.execute(
                    "SELECT table_name, constraint_column_names FROM duckdb_constraints() "
                    "WHERE constraint_type = 'PRIMARY KEY'"
                ).fetchall()
            }
            columns: dict[str, list[str]] = {}
            for name, column in conn.execute(
                "SELECT table_name, column_name FROM duckdb_columns() WHERE NOT internal "
                "ORDER BY table_name, column_index"
            ).fetchall():
                columns.setdefault(str(name).lower(), []).append(str(column))
            self._tables = tables.Catalog(
                tables=settings,
                primary_keys=keys,
                columns={name: tuple(names) for name, names in columns.items()},
            )
        return self._tables

    def _clear_temporary_rows(self, names: list[str]) -> None:
        """Delete the rows of global temporary tables (at commit, or as a session starts)."""
        conn = self._open()
        for name in names:
            conn.execute(exp.delete(exp.to_table(name)).sql("duckdb"))

    def _read_catalog_schema(self) -> dict[str, dict[str, str]]:
        """
        Table -> column -> declared type, read from DuckDB, in column order.

        T-SQL, PostgreSQL and DB2 use it to type operators; Oracle and MySQL to convert results
        by declared type. Types DuckDB cannot express are read from the column comment
        (MySQL `BIT(n)`, Oracle `FLOAT`).
        """
        if self._dialect not in ("tsql", "postgres", "oracle", "mysql", "db2"):
            return {}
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

    def _note_identity(
        self, conn: duckdb.DuckDBPyConnection, table: str, rowcount: int
    ) -> int | None:
        """
        Remember the identity value the INSERT into `table` generated, and return it.

        T-SQL SCOPE_IDENTITY() gives the last value of a multi-row INSERT, MySQL
        LAST_INSERT_ID() the first. Returns None if `table` has no identity column.
        """
        key = table.lower()
        if key not in self._identity_sequences:
            row = conn.execute(
                "SELECT regexp_extract(column_default, '^nextval\\(''(.*)''\\)$', 1) "
                "FROM duckdb_columns() WHERE lower(table_name) = ? "
                "AND column_default LIKE 'nextval(%' LIMIT 1",
                [key],
            ).fetchone()
            self._identity_sequences[key] = str(row[0]) if row else None
        sequence = self._identity_sequences[key]
        if sequence is None:
            return None
        row = conn.execute(
            "SELECT last_value, increment_by FROM duckdb_sequences() "
            "WHERE sequence_name = ? OR schema_name || '.' || sequence_name = ?",
            [sequence.strip('"'), sequence],
        ).fetchone()
        if row is None or row[0] is None:
            return None
        last, increment = int(row[0]), int(row[1])
        if self._dialect == "mysql" and rowcount > 1:
            last -= (rowcount - 1) * increment
        self._last_identity = last
        return last

    def _register_last_identity(self, conn: duckdb.DuckDBPyConnection) -> None:
        """Register `LAST_IDENTITY`, which returns the value `_note_identity` remembered."""
        from duckdb.func import FunctionNullHandling  # noqa: PLC0415 - only some dialects
        from duckdb.sqltypes import BIGINT  # noqa: PLC0415

        def last_identity() -> int | None:
            return self._last_identity

        conn.create_function(
            LAST_IDENTITY,
            last_identity,
            [],
            BIGINT,
            null_handling=FunctionNullHandling.SPECIAL,  # None: no INSERT generated a value
            side_effects=False,
        )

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


_TRANSLATION_CACHE_SIZE = 512


def _driver_names(names: tuple[str, ...], duckdb_names: tuple[str, ...]) -> tuple[str, ...]:
    """
    Merge the driver's column names with DuckDB's, which name the columns of a `*`.

    Keeps DuckDB's names if the two cannot be lined up (several `*`, a count mismatch).
    """
    stars = names.count(STAR)
    fixed = len(names) - stars
    if stars == 0:
        return names if len(names) == len(duckdb_names) else duckdb_names
    if stars > 1 or len(duckdb_names) < fixed:
        return duckdb_names
    at = names.index(STAR)
    expanded = len(duckdb_names) - fixed
    return names[:at] + duckdb_names[at : at + expanded] + names[at + 1 :]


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
