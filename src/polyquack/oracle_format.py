"""
Oracle TO_CHAR formatting of datetimes and numbers (English month and day names).

Used through DuckDB functions that `Connection` registers for the Oracle dialect.
Follows Oracle's format models: name case follows the element's case (MON, Mon, mon),
names are padded to the longest name unless FM is on, FM toggles padding and leading
zeros, and numbers get a sign column. Unsupported elements raise `ValueError`.
"""

import calendar
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final

DATE_DEFAULT_FORMAT: Final = "DD-MON-RR"
TIMESTAMP_DEFAULT_FORMAT: Final = "DD-MON-RR HH.MI.SSXFF AM"

_NAME_WIDTH: Final = 9  # "SEPTEMBER", "WEDNESDAY"
_ROMAN: Final = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII")

# Longest first, so that MONTH wins over MON and MM, and DDD over DD.
_DATE_ELEMENTS: Final = (
    "SYYYY", "YYYY", "RRRR", "SSSSS", "MONTH", "A.M.", "P.M.", "HH24", "HH12",
    "YYY", "MON", "DAY", "DDD", "FF1", "FF2", "FF3", "FF4", "FF5", "FF6", "FF7", "FF8",
    "FF9", "YY", "RR", "MM", "RM", "WW", "IW", "DD", "DY", "HH", "MI", "SS", "FF", "AM",
    "PM", "FM", "Y", "Q", "W", "D", "J", "X",
)  # fmt: skip
_DATE_PUNCTUATION: Final = frozenset("-/,.;: ")


def _cased(text: str, element: str) -> str:
    """Return `text` in the case the format element is written in (MON, Mon, mon)."""
    if element[0].isupper() and (len(element) == 1 or element[1].isupper()):
        return text.upper()
    if element[0].isupper():
        return text.capitalize()
    return text.lower()


def format_datetime(value: datetime, fmt: str) -> str:
    """
    Format a datetime as Oracle's TO_CHAR(datetime, fmt) does.

    Raises:
        ValueError: For an element this does not support.

    """
    out: list[str] = []
    fill = True  # FM toggles it off and on
    i = 0
    while i < len(fmt):
        if fmt[i] == '"':
            end = fmt.find('"', i + 1)
            if end < 0:
                raise ValueError(f"Unterminated quoted text in date format {fmt!r}")
            out.append(fmt[i + 1 : end])
            i = end + 1
            continue
        element = next((e for e in _DATE_ELEMENTS if fmt[i : i + len(e)].upper() == e), None)
        if element is None:
            if fmt[i] in _DATE_PUNCTUATION:
                out.append(fmt[i])
                i += 1
                continue
            raise ValueError(f"Date format element at {fmt[i:]!r} is not supported")
        written = fmt[i : i + len(element)]
        i += len(element)
        if element == "FM":
            fill = not fill
            continue
        out.append(_date_element(value, element, written, fill))
    return "".join(out)


def _number(n: int, width: int, fill: bool) -> str:
    return str(n).zfill(width) if fill else str(n)


def _date_element(value: datetime, element: str, written: str, fill: bool) -> str:
    hour12 = value.hour % 12 or 12
    match element:
        case "YYYY" | "RRRR":
            return _number(value.year, 4, fill)
        case "SYYYY":
            return " " + _number(value.year, 4, fill)
        case "YYY":
            return _number(value.year % 1000, 3, fill)
        case "YY" | "RR":
            return _number(value.year % 100, 2, fill)
        case "Y":
            return str(value.year % 10)
        case "Q":
            return str((value.month - 1) // 3 + 1)
        case "MM":
            return _number(value.month, 2, fill)
        case "RM":
            roman = _ROMAN[value.month - 1]
            return _cased(roman.ljust(4) if fill else roman, written)
        case "MON":
            return _cased(calendar.month_abbr[value.month], written)
        case "MONTH":
            name = calendar.month_name[value.month]
            return _cased(name.ljust(_NAME_WIDTH) if fill else name, written)
        case "WW":
            return _number((value.timetuple().tm_yday - 1) // 7 + 1, 2, fill)
        case "IW":
            return _number(value.isocalendar().week, 2, fill)
        case "W":
            return str((value.day - 1) // 7 + 1)
        case "DDD":
            return _number(value.timetuple().tm_yday, 3, fill)
        case "DD":
            return _number(value.day, 2, fill)
        case "D":
            return str((value.isoweekday() % 7) + 1)  # Sunday = 1, as NLS_TERRITORY AMERICA
        case "DAY":
            name = calendar.day_name[value.weekday()]
            return _cased(name.ljust(_NAME_WIDTH) if fill else name, written)
        case "DY":
            return _cased(calendar.day_abbr[value.weekday()], written)
        case "J":
            return str(value.toordinal() + 1721425)
        case "HH" | "HH12":
            return _number(hour12, 2, fill)
        case "HH24":
            return _number(value.hour, 2, fill)
        case "MI":
            return _number(value.minute, 2, fill)
        case "SS":
            return _number(value.second, 2, fill)
        case "SSSSS":
            return _number(value.hour * 3600 + value.minute * 60 + value.second, 5, fill)
        case "FF":
            return f"{value.microsecond:06d}"
        case "AM" | "PM":
            return _cased("AM" if value.hour < 12 else "PM", written)
        case "A.M." | "P.M.":
            return _cased("A.M." if value.hour < 12 else "P.M.", written)
        case "X":
            return "."
    # FF1 .. FF9
    digits = int(element[2])
    return f"{value.microsecond:06d}{'0' * 3}"[:digits]


_NUMBER_BODY: Final = re.compile(r"[90,G.D]+")


def format_number(text: str, fmt: str) -> str:
    """
    Format a number, given as decimal text, as Oracle's TO_CHAR(number, fmt) does.

    An empty `fmt` gives Oracle's default text: no trailing zeros and no zero before the
    decimal point (`.5`).

    Raises:
        ValueError: For a format element this does not support, or text that is not a
            number.

    """
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Not a number: {text!r}") from exc
    if not fmt:
        return _default_number(value)
    spec = fmt.upper()
    fm = spec.startswith("FM")
    if fm:
        spec = spec[2:]
    sign = "column"
    if spec.startswith("S"):
        sign, spec = "S_lead", spec[1:]
    elif spec.endswith("S"):
        sign, spec = "S_trail", spec[:-1]
    elif spec.endswith("MI"):
        sign, spec = "MI", spec[:-2]
    elif spec.endswith("PR"):
        sign, spec = "PR", spec[:-2]
    dollar = spec.startswith("$")
    if dollar:
        spec = spec[1:]
    if not _NUMBER_BODY.fullmatch(spec):
        raise ValueError(f"Number format {fmt!r} is not supported")
    point = next((i for i, c in enumerate(spec) if c in ".D"), len(spec))
    int_pattern, frac_pattern = spec[:point], spec[point + 1 :]
    n_frac = sum(c in "90" for c in frac_pattern)
    n_int = sum(c in "90" for c in int_pattern)
    rounded = value.quantize(Decimal(1).scaleb(-n_frac), rounding=ROUND_HALF_UP)
    negative = rounded < 0
    magnitude = abs(rounded)
    whole, _, fraction = f"{magnitude:f}".partition(".")
    whole = whole.lstrip("0")
    if len(whole) > n_int:
        return "#" * (len(fmt) + 1 - (2 if fm else 0))
    int_digits = [c for c in int_pattern if c in "90"]
    first_zero = next((i for i, c in enumerate(int_digits) if c == "0"), None)
    minimum = n_int - first_zero if first_zero is not None else 0
    if n_frac == 0:
        minimum = max(minimum, 1)
    whole = whole.zfill(minimum)
    int_out: list[str] = []
    remaining = list(whole)
    for c in reversed(int_pattern):
        if c in "90":
            int_out.append(remaining.pop() if remaining else " ")
        else:  # group separator, shown only with a digit to its left
            int_out.append("," if remaining else " ")
    body = "".join(reversed(int_out))
    if point < len(spec):
        digits = fraction.ljust(n_frac, "0")
        if fm:
            keep = len(digits)
            frac_digit_pattern = [c for c in frac_pattern if c in "90"]
            while keep > 0 and digits[keep - 1] == "0" and frac_digit_pattern[keep - 1] == "9":
                keep -= 1
            digits = digits[:keep]
        body += "." + digits
    start = len(body) - len(body.lstrip(" "))
    lead, number = body[:start], body[start:]
    if dollar:
        number = "$" + number
    match sign:
        case "column":
            result = lead + ("-" if negative else " ") + number
        case "S_lead":
            result = lead + ("-" if negative else "+") + number
        case "S_trail":
            result = lead + number + ("-" if negative else "+")
        case "MI":
            result = lead + number + ("-" if negative else " ")
        case _:  # PR
            result = lead + (f"<{number}>" if negative else f" {number} ")
    return result.strip(" ") if fm else result


def _default_number(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = f"{value.normalize():f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text.startswith("0."):
        text = text[1:]
    elif text.startswith("-0."):
        text = "-" + text[2:]
    return text
