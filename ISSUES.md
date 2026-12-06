# polyquack - known issues

Found in a code review on 2026-12-05. Each issue was reproduced on the code as of that day, and none is caught by the unit tests. Severity: **serious** means a wrong result or lost data without an error; **minor** means a wrong error class, a missed error or an edge case.

Suggested order: the minor ones (12), then the known limits if a caller needs them. Every fix should come with a regression test.

---

## Serious

### 1. Rows from `RETURNING`, `SHOW` and `VALUES` are discarded - FIXED

Fixed 2026-12-05: whether a statement returns rows is decided from its parsed form (queries, `VALUES`, and `INSERT`/`UPDATE`/`DELETE`/`MERGE` with `RETURNING`). For other statements (`SHOW`, `DESCRIBE`, `PRAGMA`, DDL) DuckDB's result decides: a single `Count` or `Success` column means no rows. DML with `RETURNING` sets `rowcount` to the number of rows returned, as psycopg and python-oracledb do. Oracle `RETURNING ... INTO :x` returns the rows instead of filling OUT binds (OUT binds are not supported).


```python
conn.execute("INSERT INTO t VALUES (1, 'a') RETURNING id")  # -> [] (expected [(1,)])
conn.execute("SHOW TABLES")  # -> []
conn.execute("VALUES (1)")  # -> []
```

- Cause: `returns_rows()` (`translate.py:244`) re-parses the DuckDB SQL and treats only `exp.Query` as returning rows.
- Impact: the README tells users to use `RETURNING` instead of `lastrowid`, so the recommended workaround does not work.
- Fix idea: decide from the statement AST before generation: a query, a DML statement with a `returning` clause, or `SHOW`/`DESCRIBE`/`PRAGMA`/`VALUES`. Store the decision on `TranslatedStatement` instead of re-parsing.

### 2. Explicit transactions are ignored in autocommit mode - FIXED

Fixed 2026-12-05: under autocommit, a `BEGIN` statement suspends autocommit until a `COMMIT` or `ROLLBACK` statement, or `commit()` / `rollback()`. An error inside it aborts the transaction, as without autocommit.


```python
conn = connect(path, dialect="tsql", autocommit=True)
conn.execute("BEGIN TRANSACTION; INSERT INTO t VALUES (1); ROLLBACK")
conn.execute("SELECT count(*) FROM t")  # -> [(1,)] (expected [(0,)])
```

- The same happens when `BEGIN`, `INSERT` and `ROLLBACK` are separate calls.
- Cause: a `BEGIN` statement is a no-op (`connection.py:117`), and autocommit commits after each statement.
- Impact: databases and drivers in autocommit mode honour an explicit `BEGIN` until `COMMIT`/`ROLLBACK`. T-SQL code relies on this all the time, because autocommit is SQL Server's default. The data is committed silently.
- Fix idea: a `BEGIN` statement under autocommit starts an explicit transaction. Suspend autocommit until a `COMMIT` or `ROLLBACK` statement (or `commit()`/`rollback()`) ends it. An error inside it aborts the transaction as in non-autocommit mode.

### 3. T-SQL `BIT` becomes a DuckDB bit string - FIXED for T-SQL (MySQL: see issue 15)

Fixed 2026-12-05: T-SQL `BIT` is rewritten to `BOOLEAN` and returns `True`/`False`, as pymssql does (checked on Babelfish). Remaining: `f + 0` on a `BIT` column fails, because DuckDB has no `+` for BOOLEAN.

```python
conn.execute("CREATE TABLE t (f BIT)")
conn.execute("INSERT INTO t VALUES (1)")
conn.execute("SELECT f FROM t")  # -> [('00000000000000000000000000000001',)] (expected [(1,)])
```

- Cause: sqlglot maps T-SQL `BIT` to DuckDB `BIT`, which is a bit string type, not a 0/1 flag. This affects both `CREATE TABLE` and `CAST(... AS BIT)`.
- Fix idea: for `tsql`, rewrite the `BIT` data type to `BOOLEAN`, then apply the result-type decision in issue 8. Check `WHERE f = 1` still works.

### 4. Oracle positional binds are matched by number/name instead of by position - FIXED

Fixed 2026-12-05: for Oracle, a list binds one value per placeholder occurrence, left to right in the source text (the parser records each bind's position; `_by_occurrence` in `translate.py`). A dict still binds by name. Checked against Oracle 23 Free with python-oracledb on 8 cases (`:2, :1`, repeated names, CTE, subquery, `OFFSET`/`FETCH`): all match. One difference: too few values raise `ProgrammingError` before anything runs; python-oracledb raises `DatabaseError` (ORA-01008). `ProgrammingError` is a `DatabaseError` subclass. T-SQL `@name` with a list keeps first-appearance order (pymssql has no positional binding for named placeholders).


python-oracledb binds a sequence "from left to right" and "pays no attention to the name of the bind variable". For SQL statements, a repeated name needs its value repeated. Source: <https://python-oracledb.readthedocs.io/en/latest/user_guide/bind.html>, sections 8.1.2 and 8.2.

```python
conn.execute("SELECT :2, :1 FROM dual", ["a", "b"])  # -> [('b', 'a')] (oracledb: ('a', 'b'))
conn.execute("SELECT :a, :b, :a FROM dual", [1, 2, 1])  # -> ProgrammingError (oracledb: (1, 2, 1))
conn.execute("SELECT :a, :b, :a FROM dual", [1, 2])  # -> (1, 2, 1) (oracledb Thin: error)
```

- Cause: `binds.py` maps a list to distinct names in order of first appearance, and passes numbered binds to DuckDB, which binds `$2` to the second value.
- Impact: values land in the wrong columns without an error.
- Fix idea: for `oracle` with a sequence, bind by occurrence. Rewrite each placeholder occurrence to a positional `?` in the translated SQL and require one value per occurrence. A mapping still binds by name. `Cursor.bindnames()` is unaffected: it lists distinct names, as oracledb does. Decide separately whether T-SQL `@name` with a list should keep first-appearance order (pymssql does not support it).

### 5. Integer division loses precision above 2^53 - WON'T FIX

Decided 2026-12-05: not needed.

```python
conn = connect(path, dialect="postgres")
conn.execute("SELECT 9007199254740993 / 1")  # -> [(9007199254740992,)]
```

- Cause: integer `/` in PostgreSQL and T-SQL is rewritten to `CAST(TRUNC(a / b) AS BIGINT)` (`translate.py:161`). DuckDB's `/` returns a DOUBLE.
- Fix idea: use DuckDB's integer division `a // b`. It is exact and truncates toward zero, as PostgreSQL and T-SQL do (checked: `-7 // 2` and `7 // -2` give `-3`). Keep division by zero raising an error.

---

## Serious, smaller blast radius

### 6. Integer division misses tables created in the same call - FIXED

Fixed 2026-12-06: after a CREATE, ALTER or DROP, the connection translates the rest of the call again with the new catalog (bind values were checked before anything ran).

```python
conn.execute("CREATE TABLE d (a INT, b INT); INSERT INTO d VALUES (7, 2); SELECT a / b FROM d")
# -> [(3.5,)]; the same SELECT in a later call -> [(3,)]
```

- Cause: `query()` reads the catalog once, before translating any statement (`connection.py:91`). Tables created earlier in the same call are not known when the later statements are typed.
- Fix idea: when a call contains DDL, translate and run the statements one at a time, refreshing the catalog after each DDL statement. Bind values must still be checked for all statements before the first runs.

### 7. `DATALENGTH` fails on non-ASCII text and miscounts backslashes - FIXED

Fixed 2026-12-06: `DATALENGTH` is the UTF-8 byte length of text (`OCTET_LENGTH(ENCODE(...))`) or the length of a BLOB; non-ASCII text and backslashes count correctly. Remaining difference: SQL Server counts `NVARCHAR` as UTF-16 (2 bytes per character) and numbers by their storage size.

```python
conn = connect(path, dialect="tsql")
conn.execute("SELECT DATALENGTH('é')")  # -> DataError (expected 2)
conn.execute(r"SELECT DATALENGTH('a\x41b')")  # -> [(3,)] (expected 6)
```

- Cause: the rewrite uses `OCTET_LENGTH(CAST(x AS BLOB))` (`translate.py:177`). DuckDB's VARCHAR-to-BLOB cast rejects non-ASCII characters and interprets `\xNN` escapes.
- Impact: the README claim that it "counts UTF-8 bytes for text" is false.
- Fix idea: use `OCTET_LENGTH(ENCODE(x))`, which gives the UTF-8 bytes. Note that SQL Server counts `NVARCHAR` as UTF-16 (2 bytes per character), so the README limitation stays.

### 8. Booleans become 0/1 for every dialect except PostgreSQL - FIXED

Fixed 2026-12-05 (option A): only MySQL returns 1/0. Checked against the real servers: PostgreSQL, Oracle 23 and T-SQL return `True`/`False`, MySQL returns `1`/`0`. Differential cases `comparison_result_type` (now with Oracle), `boolean_literal` and `bit_cast` cover it.

```python
conn = connect(path, dialect="snowflake")
conn.execute("SELECT TRUE")  # -> [(1,)]
```

- Cause: `_as_source_types()` (`connection.py:191`) converts for every dialect except `postgres`, but its docstring says "MySQL" only.
- Impact: pymssql returns `True`/`False` for SQL Server `BIT`, and python-oracledb returns `bool` for Oracle 23 `BOOLEAN`. Other dialects (DuckDB, Snowflake, BigQuery, ...) have real booleans.
- Decision (2026-12-05): MySQL only.

---

## Found on 2026-12-05 by comparing with the real databases

### 13. Oracle `NUMBER` without precision becomes `DECIMAL(18,3)`: silent rounding and overflow - FIXED

Fixed 2026-12-05 (`_oracle_types` in `translate.py`):

- `NUMBER` -> `DECIMAL(38,10)`: exact up to 28 integer digits and 10 decimals. More decimals are still rounded, and larger integers overflow; Oracle allows 38 significant digits at any scale.
- `NUMBER(*,s)` -> `DECIMAL(38,s)`.
- `INTEGER`, `INT`, `SMALLINT` (Oracle `NUMBER(38)`) -> `DECIMAL(38,0)`; they were DuckDB's 32-bit `INT`.
- `FLOAT` -> `DOUBLE`; it was DuckDB's 32-bit `FLOAT`. `BINARY_DOUBLE` -> `DOUBLE`.

```python
conn = connect(path, dialect="oracle")
conn.execute("CREATE TABLE n (a NUMBER)")
conn.execute("INSERT INTO n VALUES (1.23456789)")
conn.execute("SELECT a FROM n")  # -> [(Decimal('1.235'),)]  (Oracle: 1.23456789)
conn.execute("INSERT INTO n VALUES (12345678901234567890)")  # -> DataError (Oracle: stored)
conn.execute("CREATE TABLE x (v NUMBER(*,2))")  # -> ProgrammingError (Oracle: valid)
```

- Cause: sqlglot turns `NUMBER` into `DECIMAL`, and DuckDB's default `DECIMAL` is `DECIMAL(18,3)`. `NUMBER(*,s)` becomes `DECIMAL(*, s)`, which DuckDB rejects.
- Impact: plain `NUMBER` is the most common Oracle column type. Values with more than 3 decimals are rounded without an error.
- Oracle `NUMBER` is a decimal floating-point type with 38 significant digits. DuckDB has no such type, so every mapping is a trade-off. **Decision needed.**

### 14. Oracle numbers come back as `Decimal`; python-oracledb returns `int` or `float` - FIXED (best effort)

Fixed 2026-12-05 (`convert.py`, `_output_types` in `translate.py`). Each result column is traced to its declared type, through subqueries, CTEs, `UNION`, `CAST`, `MIN`/`MAX`, and the value is converted as python-oracledb does. Checked against Oracle 23 Free on 18 queries: all match except `BINARY_FLOAT` precision (first item below).

Remaining differences:

- `BINARY_FLOAT` is stored as `DOUBLE`, so `0.1` reads back as `0.1` (Oracle: `0.10000000149011612`), and it behaves like `FLOAT` in expressions. sqlglot parses `BINARY_FLOAT` and `FLOAT` to the same type.
- Columns that cannot be traced (a star over an unknown table, a `UNION` whose sides differ, a table created earlier in the same call, see issue 6) use the computed rule: `int` when whole, else `float`. A `NUMBER(p,s)` column read that way gives `2` instead of `2.0`.

Original findings:

Measured on Oracle 23 Free with python-oracledb 26.2 (default settings):

| Oracle value | python-oracledb | polyquack |
|---|---|---|
| `NUMBER(p)`, `NUMBER(p,0)`, `INTEGER` | `int` | `Decimal` (`INTEGER`: `int`) |
| `NUMBER(p,s)`, s > 0 | `float`, even for whole values (`2.0`) | `Decimal('2.00')` |
| `NUMBER` (no precision) and computed values (`7/7`, `ROUND(2.5)`, `SUM`) | `int` if whole, else `float` | `Decimal`, or `float` for `/` (`7/7` -> `1.0`) |
| `FLOAT`, `BINARY_DOUBLE` | `float` | `float` |
| literal `1.5` | `float` | `Decimal('1.5')` |

- python-oracledb decides by the column's declared type, and for unconstrained `NUMBER` by the value. DuckDB loses "unconstrained `NUMBER`" through storage (issue 13) and through expressions, so an exact match for every case is not possible. **Decision needed** (together with issue 13).

### 15. MySQL `BIT(n)` becomes a DuckDB bit string - FIXED

Fixed 2026-12-05: `BIT(n)` is stored as `UBIGINT` with the width in a column comment (`polyquack:BIT(n)`), and values are returned as big-endian bytes of `ceil(n / 8)`, also through subqueries, `UNION` and `MIN`/`MAX`. `b1 + 0` gives an int and `b'101'` gives bytes, as in MySQL. All measured cases match MySQL 8.4.

Remaining differences:

- `ALTER TABLE ... ADD COLUMN c BIT(n)` does not limit values to `2**n - 1`, because DuckDB cannot add a column with a `CHECK`. `CREATE TABLE` does.
- Other expressions on bit columns return an int (MySQL returns an int for arithmetic too, but bytes for some functions, for example `IFNULL(b, 0)`; not checked).

Original findings:

Measured on MySQL 8.4 with pymysql:

| Query | pymysql | polyquack |
|---|---|---|
| `BIT(1)` = 1 | `b'\x01'` | `'000...0001'` (32-character str) |
| `BIT(16)` = 513 | `b'\x02\x01'` | `'000...1000000001'` |
| `BIT(64)` = 0 | `b'\x00' * 8` | `'000...0000'` |
| `b1 + 0` | `1` | `ProgrammingError` |
| `SELECT b'101'` | `b'\x05'` | `5` |

- pymysql returns big-endian bytes, `ceil(n / 8)` long. DuckDB's `BIT` keeps no declared width, and an integer stored in it becomes 32 bits.
- MySQL is low priority. **Decision needed:** match pymysql (needs the declared width, e.g. stored as an integer plus width metadata) or document the difference.

### 16. The differential harness hides number type differences - FIXED

Fixed 2026-12-05: cases can set `exact_types=True` to compare Python types too, and `POLYQUACK_DIFF_EXACT=1` does it for every case. The new boolean, Oracle number and MySQL bit cases are exact. Running every case exact finds the differences in issue 17.

Original finding:

- `_normalize()` in `tests/differential/test_differential.py` turns every `Decimal` and `float` into an `int` (when whole) before comparing. So `Decimal('2.00')` versus `2.0`, and `1.0` versus `1`, compare as equal. That is why issue 14 was never caught.
- Fix idea: compare types as well, or at least distinguish int from float/Decimal, once issue 14 is decided; mark the remaining known differences as strict xfails.

### 17. Other number types differ from the drivers (found with `POLYQUACK_DIFF_EXACT=1`) - FIXED

Fixed 2026-12-06: MySQL `/` of exact numbers is `DECIMAL` with the dividend's scale + 4, `SUM`/`AVG` of exact numbers are `DECIMAL` (decimal literals such as `7.0` count as exact); PostgreSQL `EXTRACT` is numeric (seconds and epoch with fractions), `DATE_PART` a float, and `AVG` of integers an exact numeric to 20 decimals. The full differential suite with `POLYQUACK_DIFF_EXACT=1` now matches every case's Python types.

| Case | Real driver | polyquack |
|---|---|---|
| MySQL `7 / 2` | `Decimal('3.5000')` (pymysql) | `3.5` (float) |
| MySQL `SUM(id)` on `INT` | `Decimal('6')` | `6` (int) |
| PostgreSQL `EXTRACT(YEAR FROM ...)` | `Decimal('2026')` (psycopg, PostgreSQL 14+) | `2026` (int) |

- Values are equal; only the Python type differs.
- Fix idea: MySQL `/` and `SUM` return `DECIMAL`; PostgreSQL `EXTRACT` returns `numeric`. Convert by the traced expression, as for Oracle. Not started.

### 18. T-SQL `OUTPUT` is not translated - FIXED

Fixed 2026-12-06: `OUTPUT inserted.c` / `deleted.c` become `RETURNING c`; a T-SQL parser hook (`TSQLOutput` in `dialects.py`) accepts `DELETE FROM t OUTPUT ... WHERE ...`. `deleted.c` in an UPDATE (old values) and `OUTPUT ... INTO` raise `TranslationError`.

```python
conn = connect(path, dialect="tsql")
conn.execute("INSERT INTO t (id) OUTPUT inserted.id VALUES (1)")
# -> ProgrammingError: sqlglot writes RETURNING inserted.id; DuckDB has no "inserted" table
conn.execute("DELETE FROM t OUTPUT deleted.id WHERE id = 1")
# -> TranslationError: sqlglot cannot parse OUTPUT before WHERE
```

- Fix idea: strip the `inserted.` / `deleted.` qualifiers in the `RETURNING` list. `DELETE ... OUTPUT` needs a parser hook, as for Oracle binds. `OUTPUT ... INTO @table` cannot be supported.

## Found on 2026-12-05 by the differential coverage round

`tests/differential/coverage_cases.py` added 156 real-server comparisons for dates, strings, NULL handling, pagination, GROUP BY and INSERT ... SELECT. 135 match; the 21 below are marked as strict xfails naming these issues. The real servers accepted every query, so each failure is on the polyquack side.

### Serious: silent data loss or wrong values

**19. Oracle `DATE` loses its time of day.** **FIXED 2026-12-05:** Oracle `DATE` columns and casts are stored as `TIMESTAMP` (column comment `polyquack:DATE`); `DATE '...'` and `TO_DATE` give timestamps; `date +/- n` adds days (fractions included), `DATE - DATE` is a number of days, `TRUNC(date)`, `LAST_DAY` and `ADD_MONTHS` keep the time of day. Matches Oracle 23 in the differential cases. Oracle `DATE` holds date and time, and python-oracledb returns `datetime`. polyquack maps it to DuckDB `DATE`:

```python
conn.execute("CREATE TABLE x (d DATE)")
conn.execute("INSERT INTO x VALUES (TO_DATE('2026-03-05 10:20:30', 'YYYY-MM-DD HH24:MI:SS'))")
conn.execute("SELECT d FROM x")  # -> [(datetime.date(2026, 3, 5),)]  time is gone
```

Also `DATE '2026-03-15' + 1`, `ADD_MONTHS`, `TO_DATE`, `LAST_DAY` return `date` (Oracle: `datetime`). Fix idea: map Oracle `DATE` (columns, literals, casts, `TO_DATE`) to DuckDB `TIMESTAMP`.

**29. Oracle `CONCAT` with NULL returns NULL.** **FIXED 2026-12-05:** `CONCAT` gets the same NULL-as-`''` rewrite as `||`. `CONCAT('a', NULL)` -> `NULL` (Oracle: `'a'`). The `||` rewrite treats NULL as `''`; `CONCAT` needs the same.

**30. Oracle `GREATEST`/`LEAST` ignore NULL.** **FIXED 2026-12-05:** sqlglot marked Oracle `GREATEST`/`LEAST` as ignoring NULLs; the flag is cleared. `GREATEST(1, NULL, 3)` -> `3` (Oracle: `NULL`). DuckDB skips NULL arguments, as PostgreSQL does. Fix idea: `CASE WHEN <any argument> IS NULL THEN NULL ELSE GREATEST(...) END`.

**31. T-SQL `AVG` of integers keeps the fraction.** **FIXED 2026-12-05:** `AVG` of an integer argument (typed from the catalog) is truncated to `BIGINT`. `AVG(id)` over 1 and 2 -> `1.5` (SQL Server: `1`; the result has the argument's integer type). Fix idea: truncate when the argument is an integer, typed from the catalog as for `/`.

**28. T-SQL `LEN` counts trailing spaces.** **FIXED 2026-12-05:** `LEN(x)` becomes `LENGTH(RTRIM(x))`. `LEN('ab  ')` -> `4` (SQL Server: `2`). Fix idea: `LENGTH(RTRIM(x))`.

**27. MySQL `LENGTH` counts characters.** **FIXED 2026-12-06:** MySQL `LENGTH` becomes the UTF-8 byte length (`OCTET_LENGTH(ENCODE(...))`, or the BLOB length). `LENGTH('héllo')` -> `5` (MySQL: `6` bytes). Fix idea: `OCTET_LENGTH(ENCODE(x))`. MySQL is low priority.

### Errors on common SQL

**20. Oracle `TIMESTAMP` literals without fractional seconds fail.** **FIXED 2026-12-05:** `TIMESTAMP '...'` becomes `CAST('...' AS TIMESTAMP)`. `TIMESTAMP '2026-03-15 10:20:30'` -> `InvalidInputException` (sqlglot writes `STRPTIME` with a `%f` format). Every Oracle timestamp literal without fractions fails. Fix idea: rewrite the literal to `CAST('...' AS TIMESTAMP)`.

**24. Oracle `ROWNUM` is not supported.** **FIXED 2026-12-06:** `ROWNUM` becomes `ROW_NUMBER() OVER ()`; a WHERE filter on it becomes a QUALIFY condition with Oracle's rule that counting stops at the first failing row (`ROWNUM = 2` and `ROWNUM > 1` return nothing). With GROUP BY or aggregates over one table, the filter moves into a subquery (Oracle filters before grouping). `OR` with ROWNUM, other comparisons, and grouping over joins raise `TranslationError`. Matches Oracle 23 in the differential cases. `WHERE ROWNUM <= 2` -> `BinderException`. Fix idea: a `ROWNUM <= n` / `ROWNUM < n` filter becomes `LIMIT n` on that query level; `ROWNUM` elsewhere becomes `ROW_NUMBER() OVER ()`.

**23. PostgreSQL `INTERVAL '1 month - 1 day'` is not supported.** **FIXED 2026-12-06:** the space between sign and number is removed (`'1 month -1 day'`), which DuckDB reads. DuckDB cannot parse a multi-part interval string. Fix idea: split into `INTERVAL '1 month' - INTERVAL '1 day'`.

**25. MySQL `LIMIT 18446744073709551615` overflows.** **FIXED 2026-12-06:** a MySQL LIMIT at or above 2**63 - 1 is dropped, keeping the OFFSET. This is MySQL's documented way to write OFFSET without a limit. Fix idea: drop a LIMIT at or above 2**63 - 1.

**26. MySQL `GROUP BY ... WITH ROLLUP` is not translated.** **FIXED 2026-12-06:** becomes `GROUP BY ROLLUP(...)`. -> `ParserException`. Fix idea: `GROUP BY ROLLUP(...)`.

### Type differences

**21. Date plus a day/month interval returns `datetime`.** **FIXED 2026-12-06:** a MySQL `DATE_ADD`/`DATE_SUB`/`+ INTERVAL` or T-SQL `DATEADD` on a DATE with a day-or-longer unit is cast back to DATE (typed with the annotator). MySQL `DATE_ADD(DATE '2026-03-15', INTERVAL 1 DAY)` and T-SQL `DATEADD(day, 1, <date>)` return `date`; polyquack returns `datetime` (DuckDB `DATE + INTERVAL` is a `TIMESTAMP`). Fix idea: cast back to `DATE` when the input is a date and the unit is day or larger.

**22. MySQL `TIMESTAMP` literal becomes timezone-aware.** **FIXED 2026-12-06:** MySQL `TIMESTAMP` (literals, casts, columns) maps to naive `TIMESTAMP`, not `TIMESTAMPTZ`. `TIMESTAMP '2026-03-15 10:20:30' + INTERVAL 90 MINUTE` -> `datetime(..., tzinfo=Europe/Vienna)` (MySQL: naive). An aware value cannot be compared with naive ones in Python. Fix idea: map the literal to `TIMESTAMP`, not `TIMESTAMPTZ`.

### Found while fixing 19-31

**32. Oracle `TO_CHAR` with a time format fails.** **FIXED 2026-12-06:** `TO_CHAR` is formatted by polyquack's own functions (`oracle_format.py`, registered in DuckDB for Oracle connections): date elements (YYYY, MON/Mon/mon, MONTH and DAY padded to 9, DD, DDD, D, J, Q, WW, IW, HH/HH12/HH24, MI, SS, FF, AM, quoted text, FM) and number formats (9, 0, `,`, `.`, G, D, FM, $, S, MI, PR); defaults `DD-MON-RR` and Oracle's number text (`.5`). Unsupported elements raise `TranslationError`. Adds numpy as a dependency (DuckDB's Python functions need it). `TO_CHAR(d, 'YYYY-MM-DD HH24:MI')` -> `TranslationError` ("Argument 'format' is not supported for expression 'ToChar'"). `TO_CHAR(DATE '...', 'YYYY-MM-DD')` works.

**33. Oracle `SYSDATE` is UTC.** **FIXED 2026-12-06:** `SYSDATE` and `CURRENT_DATE` are local time in whole seconds, `SYSTIMESTAMP` and `CURRENT_TIMESTAMP` local time with microseconds, all naive as python-oracledb returns them (polyquack's server and session are the same machine). It becomes `CURRENT_TIMESTAMP AT TIME ZONE 'UTC'`; Oracle's `SYSDATE` is the database server's local time.

**34. T-SQL `FLOAT` becomes 32-bit.** **WON'T FIX (decided 2026-12-05).** `CAST(x AS FLOAT)` becomes DuckDB `REAL`; T-SQL `FLOAT` is a 64-bit double (`REAL` is 32-bit). Silent precision loss, as Oracle `FLOAT` had (issue 13). Check whether sqlglot keeps `FLOAT` and `REAL` apart for T-SQL before fixing.

## Minor

### 9. `commit()` and `rollback()` raise raw `duckdb.Error` - FIXED

Fixed 2026-12-05: a failed `COMMIT` (reproduced with two connections committing the same key) raises a DB-API error, `IntegrityError` for a constraint violation, discards the pending work and opens a new transaction. `rollback()` works when no transaction is open.


- `commit()`, `rollback()` and `_restart()` (`connection.py:139-165`) call DuckDB without `map_duckdb_error`. A failing `COMMIT` escapes the DB-API hierarchy.
- A failed `COMMIT` also skips the following `BEGIN`, so later statements would run outside a transaction.
- Fix idea: wrap both in the error mapping, and always re-open the transaction (`try`/`finally`).

### 10. Mixing numbered and named binds aborts the transaction - FIXED

Fixed 2026-12-06: Oracle binds always run through the occurrence-numbered SQL (issue 4); a dict fills each occurrence by name, so `:1` and `:name` can be mixed.

```python
conn.execute("SELECT :1, :name FROM dual", {"1": 1, "name": 2})
# -> NotSupportedError from DuckDB; transaction aborted
```

- Cause: the bind check in `binds.py` accepts the mix, and DuckDB then rejects it.
- Fix idea: reject the mix in `bind_all` with `ProgrammingError` before anything runs. Issue 4's fix (positional `?` per occurrence) may remove the case for sequences.

### 11. Cursor edge cases - FIXED

Fixed 2026-12-06: after `close()` the cursor behaves as python-oracledb's (measured on Oracle 23; the strictest driver, so code that works on polyquack has no surprises in production): every operation and attribute raises `ConnectionClosedError` (an `InterfaceError`), including a second `close()`, `description`, `arraysize`, `bindvars` and `bindnames()`; `rowcount` is -1 and `statement` is None. A cursor of a closed connection raises `ConnectionClosedError`. `fetchmany` with a negative size raises `InterfaceError` without consuming rows, as psycopg does (python-oracledb returns `[]` and drops rows); `fetchmany(0)` returns `[]`.

- A closed cursor still runs `execute`. DB-API 2.0 says it must raise (`cursor.py:128`).
- `fetchmany(-1)` returns all rows but the last (`cursor.py:113`). A negative size should raise `ProgrammingError`.

### 12. T-SQL `+` edge cases

```python
conn = connect(path, dialect="tsql")
conn.execute("SELECT @a + @b", {"a": "x", "b": "y"})  # -> ProgrammingError (expected 'xy')
conn.execute("SELECT 1 + 2 + 'x'")  # -> [('3x',)] (SQL Server: conversion error)
```

- Cause: the `+` rewrite (`translate.py:188`) only sees declared column types and string literals. Bind values have no type at translation time, and a literal on one side turns the whole chain into concatenation.
- Fix idea: low priority. Binds could be typed from their Python values at execute time, but that makes the translation depend on the values.

### 35. The current time is frozen for the whole transaction - FIXED

```python
conn = connect(path, dialect="oracle")
conn.execute("SELECT SYSTIMESTAMP FROM dual")  # 12:32:40.899845
time.sleep(1.2)
conn.execute("SELECT SYSTIMESTAMP FROM dual")  # 12:32:40.899845 again (Oracle: 12:32:42.1...)
```

- Cause: polyquack always keeps a DuckDB transaction open, and DuckDB's `current_timestamp`, `localtimestamp` and `current_date` are the start time of the transaction. That matches PostgreSQL `now()`, but Oracle `SYSDATE`/`SYSTIMESTAMP`, T-SQL `GETDATE()`, MySQL `NOW()` and DB2 `CURRENT TIMESTAMP` give the time of each statement.
- Symptom in the tests: `test_dates.py::test_oracle_current_time_functions_are_local_and_naive` fails now and then, when the fixture's transaction started in the second before the test's `before` time.
- Fixed: for Oracle, T-SQL, MySQL and DB2, `translate` replaces the current-time functions with `polyquack_now()` / `polyquack_utc_now()`, Python functions the connection registers. They return the time the connection stamps before each statement, and DuckDB calls them once per statement (no side effects), so all rows of a statement see one time. This also made T-SQL `GETDATE()` and MySQL `NOW()` naive datetimes, as pymssql and pymysql return them (they carried a time zone), and added T-SQL `GETUTCDATE()` / `SYSUTCDATETIME()`, which DuckDB lacks.
- Left alone: DDL. A column DEFAULT keeps DuckDB's function (start of the transaction), so that the file opens without polyquack. MySQL `NOW()` still has microseconds (MySQL: whole seconds), and T-SQL `GETDATE()` is not rounded to DATETIME's 1/300 s.

---

## Not reviewed

- sqlglot's translation of SQL in general (only the rewrites in `translate.py` were checked).
- Differential suite re-run on 2026-12-05 after the transaction, bind and boolean changes: 80 passed, 2 known MySQL xfails.
