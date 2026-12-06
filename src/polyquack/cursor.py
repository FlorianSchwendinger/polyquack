"""A minimal DB-API style cursor over a polyquack Connection."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Self

from polyquack.errors import ConnectionClosedError, InterfaceError, ProgrammingError
from polyquack.result import QueryResult
from polyquack.translate import bind_names

if TYPE_CHECKING:
    from polyquack.connection import Connection


class Cursor:
    """
    Fetches the rows of the last statement executed on it.

    After `close()` it behaves as python-oracledb's cursor does (the strictest of the
    drivers): every operation and attribute raises `ConnectionClosedError` (an
    InterfaceError), including a second `close()`, except `rowcount` (-1) and
    `statement` (None). A cursor of a closed connection raises it too.

    `lastrowid` is the identity value the last INSERT generated for T-SQL, MySQL and DB2
    (as pymssql and pymysql report it), else None.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._rows: list[tuple[Any, ...]] | None = None
        self._columns: tuple[str, ...] = ()
        self._rowcount: int = -1
        self._lastrowid: int | None = None
        self._statement: str | None = None
        self._prepared: str | None = None
        self._bindvars: Any = ()
        self._pos = 0
        self._arraysize = 1
        self._closed = False

    def _check_open(self) -> None:
        if self._closed:
            raise ConnectionClosedError("Cursor is closed")
        self._connection._open()  # raises ConnectionClosedError for a closed connection

    @property
    def arraysize(self) -> int:
        """Rows that `fetchmany()` returns when no size is given (default 1)."""
        self._check_open()
        return self._arraysize

    @arraysize.setter
    def arraysize(self, value: int) -> None:
        self._check_open()
        self._arraysize = value

    @property
    def description(self) -> tuple[tuple[str, None, None, None, None, None, None], ...] | None:
        """Column names of the last query; the other DB-API fields are None."""
        self._check_open()
        if not self._columns:
            return None
        return tuple((name, None, None, None, None, None, None) for name in self._columns)

    def prepare(self, sql: str) -> None:
        """Set the statement that a later `execute(None, ...)` or `executemany(None, ...)` runs."""
        self._check_open()
        self._prepared = sql
        self._statement = sql

    @property
    def statement(self) -> str | None:
        """SQL of the last statement executed or prepared, as the caller wrote it."""
        return None if self._closed else self._statement

    @property
    def bindvars(self) -> Any:
        """Values bound by the last execute or executemany. Only input binds are supported."""
        self._check_open()
        return self._bindvars

    def bindnames(self) -> tuple[str, ...]:
        """
        Bind variable names of the last statement executed or prepared.

        Raises:
            ProgrammingError: If no statement has been executed or prepared.

        """
        self._check_open()
        if self._statement is None:
            raise ProgrammingError("No statement has been executed or prepared")
        return bind_names(self._statement, self._connection.dialect)

    def _resolve(self, sql: str | None) -> str:
        if sql is None:
            if self._prepared is None:
                raise ProgrammingError("No SQL given and no statement has been prepared")
            sql = self._prepared
        self._statement = sql
        return sql

    def execute(self, sql: str | None = None, params: Any = None) -> Self:
        """Run one statement and keep its rows for fetching. `sql=None` reruns the prepared one."""
        self._check_open()
        text = self._resolve(sql)
        self._bindvars = params if params is not None else ()
        self._apply(self._connection.query(text, params))
        return self

    def executemany(self, sql: str | None, seq_of_params: Iterable[Any]) -> Self:
        """Run one statement once per bind set; `rowcount` is the sum over all runs."""
        self._check_open()
        text = self._resolve(sql)
        total = 0
        lastrowid = None
        for params in seq_of_params:
            self._bindvars = params
            outcome = self._connection.query(text, params)
            total += max(outcome.rowcount, 0)
            lastrowid = outcome.lastrowid
        self._apply(QueryResult(rows=[], columns=(), rowcount=total, lastrowid=lastrowid))
        return self

    @property
    def rowcount(self) -> int:
        """Rows affected by the last DML statement, or -1 when not reported (or closed)."""
        return -1 if self._closed else self._rowcount

    @property
    def lastrowid(self) -> int | None:
        """Identity value the last INSERT generated (T-SQL, MySQL, DB2), else None."""
        self._check_open()
        return self._lastrowid

    def _apply(self, outcome: QueryResult) -> None:
        self._rows = outcome.rows
        self._columns = outcome.columns
        self._rowcount = outcome.rowcount
        self._lastrowid = outcome.lastrowid
        self._pos = 0

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return the next row, or None when none are left."""
        rows = self._require_rows()
        if self._pos >= len(rows):
            return None
        self._pos += 1
        return rows[self._pos - 1]

    def fetchmany(self, size: int | None = None) -> list[tuple[Any, ...]]:
        """
        Return up to `size` rows (default `arraysize`); [] when none are left.

        Raises:
            InterfaceError: If `size` is negative (no rows are consumed).

        """
        rows = self._require_rows()
        count = self._arraysize if size is None else size
        if count < 0:
            raise InterfaceError(f"fetchmany size must be 0 or more, not {count}")
        batch = rows[self._pos : self._pos + count]
        self._pos += len(batch)
        return batch

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return all remaining rows."""
        rows = self._require_rows()
        batch = rows[self._pos :]
        self._pos = len(rows)
        return batch

    def close(self) -> None:
        """
        Close the cursor and release its rows.

        Raises:
            ConnectionClosedError: If the cursor is already closed (as python-oracledb).

        """
        if self._closed:
            raise ConnectionClosedError("Cursor is closed")
        self._closed = True
        self._rows = None

    def _require_rows(self) -> list[tuple[Any, ...]]:
        self._check_open()
        if self._rows is None:
            raise ProgrammingError("No statement has been executed on this cursor")
        return self._rows
