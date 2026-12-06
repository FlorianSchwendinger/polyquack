"""Result of running one query: rows, column names and affected-row count."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class QueryResult:
    """
    Rows, column names and affected-row count of the last statement of a query.

    rowcount is -1 when DuckDB does not report it (for example for queries). lastrowid is
    the identity value an INSERT generated (T-SQL, MySQL, DB2), else None.
    """

    rows: list[tuple[Any, ...]]
    columns: tuple[str, ...]
    rowcount: int = -1
    lastrowid: int | None = None
