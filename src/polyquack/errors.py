"""DB-API 2.0 exception hierarchy for polyquack, and mapping of DuckDB errors onto it."""

import duckdb


class Warning(Exception):  # noqa: A001 - name required by DB-API 2.0
    """Important warnings such as data truncation."""


class Error(Exception):
    """Base class for errors raised by polyquack."""


class InterfaceError(Error):
    """Misuse of the interface: unknown dialect, closed connection."""


class DatabaseError(Error):
    """Errors reported by the database while running a statement."""


class DataError(DatabaseError):
    """Problems with the processed data, such as a failed conversion."""


class OperationalError(DatabaseError):
    """Errors in the database operation, such as I/O or transaction failures."""


class IntegrityError(DatabaseError):
    """Constraint violations, such as a duplicate primary key."""


class InternalError(DatabaseError):
    """Internal database errors."""


class ProgrammingError(DatabaseError):
    """Invalid SQL, unknown tables or columns, or a wrong bind count."""


class NotSupportedError(DatabaseError):
    """A feature that DuckDB does not implement."""


class UnsupportedDialectError(InterfaceError):
    """The requested SQL dialect is not known to sqlglot."""


class TransactionAbortedError(OperationalError):
    """An earlier error aborted the transaction; call `rollback()` before continuing."""


class TranslationError(ProgrammingError):
    """SQL could not be parsed or translated to DuckDB."""


class ConnectionClosedError(InterfaceError):
    """A closed connection or cursor was used."""


# Start of the message of polyquack's foreign key checks (`tables`), as DuckDB words its own.
FOREIGN_KEY_VIOLATION = "Violates foreign key constraint"


def map_duckdb_error(exc: duckdb.Error) -> DatabaseError:
    """Return the DB-API error class that matches a DuckDB exception."""
    message = str(exc)
    if isinstance(exc, duckdb.ConstraintException):
        return IntegrityError(message)
    if isinstance(exc, duckdb.InvalidInputException) and FOREIGN_KEY_VIOLATION in message:
        return IntegrityError(message)  # polyquack's foreign key checks (`tables`)
    if isinstance(
        exc, (duckdb.ConversionException, duckdb.OutOfRangeException, duckdb.TypeMismatchException)
    ):
        return DataError(message)
    if isinstance(exc, (duckdb.ParserException, duckdb.BinderException, duckdb.CatalogException)):
        return ProgrammingError(message)
    if isinstance(exc, duckdb.NotImplementedException):
        return NotSupportedError(message)
    if isinstance(exc, duckdb.InternalException):
        return InternalError(message)
    if isinstance(exc, duckdb.TransactionException) and "constraint violation" in message:
        return IntegrityError(message)  # a constraint checked at COMMIT
    if isinstance(exc, (duckdb.TransactionException, duckdb.IOException)):
        return OperationalError(message)
    return DatabaseError(message)
