"""Run SQL written in another database dialect on DuckDB."""

from polyquack.connection import Connection, connect
from polyquack.cursor import Cursor
from polyquack.errors import (
    ConnectionClosedError,
    DatabaseError,
    DataError,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    TransactionAbortedError,
    TranslationError,
    UnsupportedDialectError,
    Warning,
)
from polyquack.types import Binary, Date, Timestamp

__version__ = "0.1.0"

apilevel = "2.0"
threadsafety = 1
paramstyle = "named"

__all__ = [
    "Binary",
    "Connection",
    "ConnectionClosedError",
    "Cursor",
    "Date",
    "DatabaseError",
    "DataError",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "Timestamp",
    "TransactionAbortedError",
    "TranslationError",
    "UnsupportedDialectError",
    "Warning",
    "apilevel",
    "connect",
    "paramstyle",
    "threadsafety",
    "__version__",
]
