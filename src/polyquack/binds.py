"""Match caller bind values to the bind names of translated statements."""

from collections.abc import Mapping, Sequence
from typing import Any

from polyquack.errors import ProgrammingError
from polyquack.translate import TranslatedStatement

# Bind values from the caller: a sequence (by position), a mapping (by name), or None.
type Params = Sequence[Any] | Mapping[str, Any] | None

# Values in the form DuckDB takes: a list for `?` and `$1`, a dict for `$name`.
type BoundValues = list[Any] | dict[str, Any]

# The DuckDB SQL to run, with its values.
type Bound = tuple[str, BoundValues]


def bind_all(
    statements: Sequence[TranslatedStatement], params: Params, *, check_unused: bool = True
) -> list[Bound]:
    """
    Return the DuckDB SQL and bind values for each statement, checked before any runs.

    A mapping binds by name. Keys are case-insensitive and may keep their `:`, `@` or `$`
    prefix. Numbered binds (`:1`, `$1`) take the keys "1", "2", ...

    A sequence binds by position:

    - Oracle, as python-oracledb: one value per placeholder occurrence, left to right,
      whatever the names (`:2, :1` takes the first value for `:2`; a repeated name needs
      its value repeated).
    - Other dialects: numbered binds by number; named binds in the order in which each
      distinct name first appears, as `Cursor.bindnames()` reports it.

    Each statement gets the values for its own binds, so one set of values can serve
    several statements. With `check_unused=False` a mapping may hold keys that none of
    `statements` uses (for binding the rest of a call whose earlier statements ran).

    Raises:
        ProgrammingError: If values are missing, left over, or of the wrong kind.

    """
    if isinstance(params, (str, bytes)):
        raise ProgrammingError("Bind values must be a sequence or a mapping, not a string")
    if isinstance(params, Mapping):
        return _bind_by_name(statements, params, check_unused=check_unused)
    values = list(params or ())
    bound: list[Bound] = []
    for statement in statements:
        if statement.positional_sql is not None:
            if len(values) != statement.occurrences:
                raise ProgrammingError(
                    f"Statement has {statement.occurrences} bind placeholder(s), bound left "
                    f"to right, but {len(values)} value(s) were given"
                )
            bound.append((statement.positional_sql, values))
            continue
        names = _distinct(statement.binds)
        if not names:
            bound.append((statement.sql, []))
            continue
        if len(values) != len(names):
            raise ProgrammingError(
                f"Statement has {len(names)} bind(s) ({', '.join(names)}) "
                f"but {len(values)} value(s) were given"
            )
        if _is_numbered(names):
            bound.append((statement.sql, values))
        else:
            bound.append((statement.sql, dict(zip(names, values, strict=True))))
    return bound


def _bind_by_name(
    statements: Sequence[TranslatedStatement], params: Mapping[str, Any], *, check_unused: bool
) -> list[Bound]:
    values: dict[str, Any] = {}
    for key, value in params.items():
        name = _normalize(str(key))
        if name in values:
            raise ProgrammingError(f"Bind value {key!r} is given twice (names ignore case)")
        values[name] = value
    used: set[str] = set()
    bound: list[Bound] = []
    for statement in statements:
        names = _distinct(statement.binds)
        missing = [name for name in names if name not in values]
        if missing:
            raise ProgrammingError(f"No value given for bind(s): {', '.join(missing)}")
        used.update(names)
        if statement.positional_sql is not None:
            # Oracle: fill the numbered occurrences by name, which also allows `:1` and
            # `:name` in one statement (DuckDB cannot mix numbered and named binds).
            occurrence_values = [values[name.lower()] for name in statement.occurrence_names]
            bound.append((statement.positional_sql, occurrence_values))
        else:
            bound.append((statement.sql, {name: values[name] for name in names}))
    unused = sorted(set(values) - used)
    if unused and check_unused:
        raise ProgrammingError(f"Bind value(s) not used by the SQL: {', '.join(unused)}")
    return bound


def _normalize(name: str) -> str:
    return name.lstrip(":@$").lower()


def _distinct(names: Sequence[str]) -> list[str]:
    """Bind names lower-cased and de-duplicated, keeping first appearance (DuckDB ignores case)."""
    result: list[str] = []
    for name in names:
        lowered = name.lower()
        if lowered not in result:
            result.append(lowered)
    return result


def _is_numbered(names: Sequence[str]) -> bool:
    return all(name.isdigit() for name in names)
