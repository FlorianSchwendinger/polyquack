"""DB-API 2.0 type constructors."""

import datetime


def Date(year: int, month: int, day: int) -> datetime.date:  # noqa: N802 - DB-API name
    """Build a date value."""
    return datetime.date(year, month, day)


def Timestamp(  # noqa: N802 - DB-API name
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
    microsecond: int = 0,
) -> datetime.datetime:
    """Build a timestamp value."""
    return datetime.datetime(year, month, day, hour, minute, second, microsecond)


def Binary(value: bytes | bytearray | memoryview) -> bytes:  # noqa: N802 - DB-API name
    """Build a binary value as immutable bytes."""
    return bytes(value)
