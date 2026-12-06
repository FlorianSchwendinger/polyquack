"""Convert DuckDB result values to what the source database's Python driver returns."""

import math
import re
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any, Final

from polyquack.translate import ORACLE_NUMBER

type Converter = Callable[[Any], Any]
type RowConverter = Callable[[tuple[Any, ...]], tuple[Any, ...]]

_DECIMAL: Final = re.compile(r"DECIMAL\((\d+),(\d+)\)")
_BIT: Final = re.compile(r"(?:BIT|BITSTRING)\((\d+)\)")
_FLOAT_TYPES: Final = frozenset({"DOUBLE", "FLOAT", "REAL"})
_INTEGER_TYPES: Final = frozenset(
    {
        "TINYINT",
        "SMALLINT",
        "INTEGER",
        "INT",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
        "UHUGEINT",
    }
)


def row_converter(
    dialect: str, output_types: Sequence[str | None] | None, width: int
) -> RowConverter | None:
    """
    Return a function that converts one result row, or None when rows stay as they are.

    Args:
        dialect: Validated source dialect.
        output_types: Declared type per result column (see `TranslatedStatement`), or None.
        width: Number of result columns.

    """
    if dialect not in ("oracle", "mysql"):
        return None
    types: Sequence[str | None] = (
        output_types if output_types is not None and len(output_types) == width else [None] * width
    )
    make = _oracle_converter if dialect == "oracle" else _mysql_converter
    converters = [make(declared) for declared in types]

    def convert(row: tuple[Any, ...]) -> tuple[Any, ...]:
        return tuple(fn(value) for fn, value in zip(converters, row, strict=True))

    return convert


def _oracle_converter(declared: str | None) -> Converter:
    """
    python-oracledb's default number fetching.

    NUMBER(p) and NUMBER(p,0) -> int; NUMBER(p,s) with s > 0, FLOAT, BINARY_DOUBLE -> float;
    NUMBER without precision and computed values -> int when whole, else float.
    """
    kind = _oracle_number_kind(declared)
    if kind == "int":
        return _to_int
    if kind == "float":
        return _to_float
    return _to_int_if_whole


def _oracle_number_kind(declared: str | None) -> str:
    if declared is None or declared == ORACLE_NUMBER:
        return "auto"
    if declared in _INTEGER_TYPES:
        return "int"
    if declared in _FLOAT_TYPES:
        return "float"
    match = _DECIMAL.fullmatch(declared)
    if match is not None:
        return "int" if match.group(2) == "0" else "float"
    return "auto"


def _is_number(value: Any) -> bool:
    return isinstance(value, (Decimal, float)) and not isinstance(value, bool)


def _to_int(value: Any) -> Any:
    if _is_number(value) and math.isfinite(value):
        return int(value)
    return value


def _to_float(value: Any) -> Any:
    return float(value) if _is_number(value) else value


def _to_int_if_whole(value: Any) -> Any:
    if not _is_number(value):
        return value
    if math.isfinite(value) and value == int(value):
        return int(value)
    return float(value)


def _mysql_converter(declared: str | None) -> Converter:
    """pymysql: BIT(n) -> big-endian bytes of ceil(n / 8); comparisons -> 1/0 (no bool)."""
    match = _BIT.fullmatch(declared) if declared is not None else None
    if match is not None:
        size = (int(match.group(1)) + 7) // 8

        def to_bytes(value: Any) -> Any:
            if isinstance(value, int) and not isinstance(value, bool):
                return value.to_bytes(size, "big")
            return value

        return to_bytes
    return _bool_to_int


def _bool_to_int(value: Any) -> Any:
    return int(value) if isinstance(value, bool) else value
