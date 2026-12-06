"""Oracle TO_CHAR formatting. Expected values were measured on Oracle 23 Free."""

from datetime import datetime

import pytest

from polyquack.oracle_format import format_datetime, format_number

MOMENT = datetime(2026, 3, 5, 14, 7, 9)


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [
        ("YYYY-MM-DD HH24:MI:SS", "2026-03-05 14:07:09"),
        ("DD-MON-YYYY", "05-MAR-2026"),
        ("DD.MM.YY", "05.03.26"),
        ("HH:MI AM", "02:07 PM"),
        ("Day", "Thursday "),
        ("fmDay, Month DD", "Thursday, March 5"),
        ("DD-MON-RR", "05-MAR-26"),
        ('YYYY"Q"Q', "2026Q1"),
        ("mon", "mar"),
    ],
)
def test_format_datetime(fmt: str, expected: str) -> None:
    assert format_datetime(MOMENT, fmt) == expected


def test_format_datetime_rejects_unknown_elements() -> None:
    with pytest.raises(ValueError, match="not supported"):
        format_datetime(MOMENT, "YYYY-ZZ")


@pytest.mark.parametrize(
    ("text", "fmt", "expected"),
    [
        ("123.5", "", "123.5"),
        ("0.5", "", ".5"),
        ("-0.25", "", "-.25"),
        ("123", "", "123"),
        ("123.5000000000", "", "123.5"),
        ("1e+20", "", "100000000000000000000"),
        ("1234.5", "9,999.99", " 1,234.50"),
        ("5", "000", " 005"),
        ("5", "FM999", "5"),
        ("-5", "999", "  -5"),
        ("12.345", "FM990.00", "12.35"),
        ("12345", "999", "####"),
    ],
)
def test_format_number(text: str, fmt: str, expected: str) -> None:
    assert format_number(text, fmt) == expected
