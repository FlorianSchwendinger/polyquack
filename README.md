# polyquack

Run SQL written in another database dialect on a local DuckDB file. sqlglot translates the SQL to DuckDB, and DuckDB executes it.

## Install

Requires Python 3.12 or newer. Dependencies: `duckdb` 2.x, `sqlglot` 30.38 or newer 30.x (pinned, because the dialect hooks depend on sqlglot internals), and `numpy` (DuckDB's Python functions, used for Oracle `TO_CHAR`, need it).

```bash
uv pip install -e .            # library only
uv pip install -e ".[dev]"     # plus ruff, mypy, pytest
```

## Usage

```python
from polyquack import connect

with connect("app.duckdb", dialect="postgres") as conn:
    conn.execute("CREATE TABLE users (id INT PRIMARY KEY, name VARCHAR)")
    conn.execute("INSERT INTO users VALUES (1, 'alice')")
    conn.commit()
    print(conn.execute("SELECT id, name FROM users LIMIT 10"))  # [(1, 'alice')]
```

- `connect(path, dialect, autocommit=False)` opens or creates the DuckDB file.
- `execute(sql, params)` runs one or more statements and returns the rows of the last one.
- `query(sql, params)` is like `execute`, but returns a `QueryResult` with `rows`, `columns` and `rowcount`.
- `cursor()` returns a cursor with `execute`, `executemany`, `fetchone`, `fetchmany`, `fetchall`, `arraysize`, `description`, `rowcount`, `lastrowid`, `prepare`, `statement`, `bindnames`, `bindvars`, `close`.
- `description` names the columns as the dialect's driver does: Oracle and DB2 upper-case unquoted names (`ID`); unnamed expressions are named as written, upper-cased without blanks (Oracle, `COUNT(*)`), by position (DB2, `1`), after the function (PostgreSQL, `count`, else `?column?`), exactly as written (MySQL), or `''` (SQL Server).
- `lastrowid` is the identity value the last `INSERT` generated for T-SQL, MySQL and DB2 (as `SCOPE_IDENTITY()`, `LAST_INSERT_ID()`, `IDENTITY_VAL_LOCAL()` report it), else `None`.
- `explain(sql)` returns the DuckDB statements that would run, without running them.
- A closed cursor raises `ConnectionClosedError` (an `InterfaceError`) for every operation, including a second `close()`, as python-oracledb does; only `rowcount` (-1) and `statement` (None) stay readable. `fetchmany` with a negative size raises `InterfaceError`.
- `commit()`, `rollback()`, `close()`; properties `dialect`, `autocommit` (settable) and `aborted`.

## Parameters

Pass bind values as a list or tuple (by position) or as a dict (by name):

| Dialect    | Placeholders          | Example                                                  |
|------------|-----------------------|----------------------------------------------------------|
| `oracle`   | `:name`, `:1`         | `execute("... WHERE id = :id", {"id": 5})`               |
| `tsql`     | `@name`, `?`          | `execute("... WHERE id = @id", {"id": 5})`               |
| `postgres` | `$1`, `$2`            | `execute("... WHERE id = $1", [5])`                      |
| `mysql`    | `%s`                  | `execute("... WHERE id = %s", [5])`                      |

- Dict keys ignore case and may keep their prefix: `{"id": 5}`, `{":ID": 5}` and `{"@id": 5}` are the same. Numbered binds take string keys: `{"1": 5}`.
- Oracle, as python-oracledb: a list fills the placeholders left to right, one value per occurrence, whatever their names. `VALUES (:2, :1)` with `[7, "x"]` binds `:2 = 7`, and `:a, :b, :a` needs three values. Use a dict to give a repeated name one value.
- Other dialects: a list fills numbered binds by number, and named binds (T-SQL `@name`) in order of first appearance, one value per name. `cursor.bindnames()` shows the distinct names.
- Values are checked before anything runs. A missing value, an unused key or a wrong count raises `ProgrammingError`, runs nothing and does not abort the transaction.
- With several statements in one call, each statement takes the values for its own binds.

## Dialects

Dialect names are sqlglot dialect names, which describe SQL syntax (not drivers):

| Database   | Dialect    |
|------------|------------|
| Oracle     | `oracle`   |
| SQL Server | `tsql`     |
| PostgreSQL | `postgres` |
| MySQL      | `mysql`    |
| DB2 LUW    | `db2` (experimental) |

An unknown dialect raises `UnsupportedDialectError` at `connect()`.

**DB2 is experimental.** sqlglot has no DB2 dialect, so polyquack has its own (`polyquack.db2`), checked against Db2 Community Edition 12 with `ibm_db` (`pytest -m differential -k db2`). It reads special registers (`CURRENT DATE`, `CURRENT TIMESTAMP`, ...), labeled durations (`d + 3 DAYS`), `VALUES` statements, `FROM SYSIBM.SYSDUMMY1`, `FOR BIT DATA`, `GRAPHIC` and `BX'...'`, and `SELECT ... FROM FINAL TABLE (INSERT ...)` (FINAL/NEW TABLE of INSERT or UPDATE, OLD TABLE of DELETE). Trailing `WITH UR`, `OPTIMIZE FOR n ROWS` and `FOR READ ONLY` are ignored. As in DB2: integer `/` and `AVG` of integers truncate, casts to integers and decimals truncate, `CHAR(n)` columns are blank-padded and text comparisons ignore trailing blanks, `DATE - DATE` is a date duration (`106` for 1 month 6 days), `DECIMAL` defaults to `DECIMAL(5,0)`, and `GREATEST`/`LEAST` are NULL for a NULL argument. DB2 functions such as `INTEGER()`, `DECIMAL()`, `CHAR()`, `DATE()`, `DAYS`, `VALUE`, `POSSTR`, `STRIP`, `TRANSLATE`, `VARCHAR_FORMAT` and `TIMESTAMP_FORMAT` are translated. Not done: column names (DB2 reports `ID` and `1`, `2`, ... for expressions; polyquack reports them as DuckDB does), decimal division returns a float, `DECFLOAT` is a `Decimal` (stored as `DECIMAL(38,10)`; `ibm_db` returns `str`), and `BLOB` is `bytes` (`ibm_db`: `memoryview`). Anything polyquack cannot translate raises `TranslationError`.

## Transactions

Statements stay pending until `commit()`. `rollback()` and `close()` discard them. With `autocommit=True` each statement commits at once, except inside an explicit transaction: a `BEGIN` statement suspends autocommit until `COMMIT` or `ROLLBACK`.

If `commit()` fails (for example, another connection to the same file committed the same key first), it raises the matching DB-API error, such as `IntegrityError`, discards the pending work and opens a new transaction.

User `BEGIN`, `COMMIT` and `ROLLBACK` statements are handled by the connection, not sent to DuckDB.

**Failed statements abort the transaction.** DuckDB has no `SAVEPOINT`, so a failing statement cannot be undone on its own: it discards all pending work. The transaction then stays aborted, as in PostgreSQL. Every further statement, and `commit()`, raises `TransactionAbortedError` until you call `rollback()` (or run `ROLLBACK`):

```python
conn.execute("INSERT INTO users VALUES (2, 'bob')")
try:
    conn.execute("INSERT INTO users VALUES (1, 'dup')")  # IntegrityError
except IntegrityError:
    pass
conn.commit()  # TransactionAbortedError: bob was discarded too
conn.rollback()  # clears the aborted state; the connection is usable again
```

`conn.aborted` tells whether the transaction is aborted. With `autocommit=True` an error affects only the failing statement and does not abort anything.

**Difference from Oracle, SQL Server and MySQL:** there, a failing statement is undone alone and earlier pending work is kept. Code that catches an error mid-transaction and carries on (for example "insert, on duplicate key update instead") will get `TransactionAbortedError` here rather than losing data silently.

## Errors

Errors follow the DB-API 2.0 hierarchy (`DatabaseError`, `ProgrammingError`, `IntegrityError`, and so on). DuckDB errors are mapped onto those classes. polyquack adds:

| Error                     | Subclass of        | Raised when                                        |
|---------------------------|--------------------|----------------------------------------------------|
| `UnsupportedDialectError` | `InterfaceError`   | `connect()` gets a dialect sqlglot does not know   |
| `ConnectionClosedError`   | `InterfaceError`   | a closed connection is used                        |
| `TranslationError`        | `ProgrammingError` | sqlglot cannot parse or translate the SQL          |
| `TransactionAbortedError` | `OperationalError` | a statement or `commit()` follows a failed statement before `rollback()` |

## Result types

Values come back as the source database's usual Python driver returns them. The differential suite checks this against the real servers for the cases it covers:

| Dialect    | Driver            | Booleans          | Numbers                                                        | Other |
|------------|-------------------|-------------------|----------------------------------------------------------------|-------|
| `postgres` | psycopg           | `True` / `False`  | `int`, `float`, `Decimal` for `NUMERIC`, `EXTRACT` and `AVG` of integers |       |
| `mysql`    | pymysql           | `1` / `0`         | `int`, `float`, `Decimal` for `DECIMAL`, exact `/`, `SUM`, `AVG` | `BIT(n)` -> `bytes` of `ceil(n/8)`, big-endian |
| `oracle`   | python-oracledb   | `True` / `False`  | `NUMBER(p)`, `INTEGER` -> `int`; `NUMBER(p,s)`, `FLOAT`, `BINARY_DOUBLE` -> `float`; `NUMBER` and computed values -> `int` when whole, else `float` | |
| `tsql`     | pymssql           | `BIT` -> `True` / `False` | `int`, `float`, `Decimal` for `DECIMAL`                |       |

For Oracle and MySQL each result column is traced to the table column or `CAST` it comes from, through subqueries, CTEs, `UNION` and `MIN`/`MAX`. Columns that cannot be traced are treated as computed values.

Storage follows the source types where DuckDB differs:

- Oracle `NUMBER` without precision is stored as `DECIMAL(38,10)`: exact up to 28 integer digits and 10 decimals. Oracle allows 38 significant digits at any scale.
- Oracle `INTEGER`/`INT`/`SMALLINT` are `DECIMAL(38,0)`, and `FLOAT` is `DOUBLE`, as in Oracle.
- MySQL `BIT(n)` is stored as `UBIGINT`, with the width kept in a column comment (`polyquack:BIT(n)`).
- T-SQL `BIT` is stored as `BOOLEAN`.
- Oracle `ROWNUM` becomes `ROW_NUMBER() OVER ()` (in `QUALIFY` for a `WHERE` filter); `ROWNUM` combined with `OR`, or used in a grouping query over a join, raises `TranslationError`.
- Oracle `TO_CHAR` is formatted by polyquack's DuckDB functions `polyquack_oracle_to_char_date` / `polyquack_oracle_to_char_number`, which exist only on polyquack connections: a view that uses `TO_CHAR` cannot be read by plain DuckDB.
- Oracle `SYSDATE`, `CURRENT_DATE`, `SYSTIMESTAMP` and `CURRENT_TIMESTAMP` are local time (naive datetimes).
- The current time is the time of each statement for Oracle, T-SQL (`GETDATE()`, `SYSDATETIME()`, `GETUTCDATE()`), MySQL (`NOW()`, `UTC_TIMESTAMP()`) and DB2 (`CURRENT TIMESTAMP`), as in those databases, also inside a transaction; every row of one statement sees the same time. PostgreSQL's `now()` is the start of the transaction, as in PostgreSQL. A column `DEFAULT` keeps DuckDB's function, which gives the start of the transaction, so that the file stays readable without polyquack.
- Oracle `DATE` is stored as `TIMESTAMP` (an Oracle `DATE` has a time of day; python-oracledb returns `datetime`). Date arithmetic follows Oracle: `d + 1` adds a day, `d1 - d2` is a number of days.

## Tables and text

- Identity columns work in every dialect: T-SQL `IDENTITY(start, step)`, MySQL `AUTO_INCREMENT` (and `AUTO_INCREMENT=n`), PostgreSQL `SERIAL`, and `GENERATED ... AS IDENTITY`. Each becomes a DuckDB sequence `<table>_<column>_seq` and a column `DEFAULT`. Sequences work as `nextval('s')`, Oracle `s.NEXTVAL` / `s.CURRVAL`, and T-SQL / DB2 `NEXT VALUE FOR s`. `GENERATED ALWAYS` accepts explicit values, which the databases reject.
- Upserts: PostgreSQL `ON CONFLICT`, MySQL `ON DUPLICATE KEY UPDATE` (with `VALUES(c)` or `AS new`), `INSERT IGNORE` and `REPLACE INTO`, and `MERGE` (Oracle `USING dual` too).
- T-SQL and MySQL compare text ignoring case, as their default collations do, in `=`, `<`, `IN`, `LIKE`, `DISTINCT`, `GROUP BY` and `ORDER BY` (DuckDB's `default_collation` is set to `nocase`; for MySQL `nocase.noaccent`, since `utf8mb4_0900_ai_ci` ignores accents too). T-SQL and DB2 ignore trailing blanks in comparisons.
- Oracle, DB2 and PostgreSQL tables keep their unquoted names folded as the database folds them (upper case, lower case), so `SELECT *` reports them so.
- Table definitions as applications write them: storage options DuckDB has no use for are dropped (MySQL `ENGINE`/`CHARSET`, Oracle `TABLESPACE`, T-SQL `ON [PRIMARY]`, `CLUSTERED`, index `INCLUDE`/`WITH`/`USING`/`CONCURRENTLY`), T-SQL `dbo.t` is `t`, `#t` is a temporary table and `VARCHAR(MAX)` is `VARCHAR`, MySQL `KEY ix (c)` becomes an index, `ENUM` and `UNSIGNED` are kept. A partial index loses its `WHERE`; a `UNIQUE` partial index raises `TranslationError`.
- Foreign keys: DuckDB's own cannot delete child rows and then their parent in one transaction, so polyquack keeps foreign keys in the table's comment and carries them out itself. `DELETE` applies `ON DELETE CASCADE` / `SET NULL` / `SET DEFAULT` (also through several tables and in a self-referencing tree), and `NO ACTION` / `RESTRICT`, `INSERT` and `UPDATE` raise `IntegrityError` for a missing or still-referenced row. `ALTER TABLE ... ADD/DROP CONSTRAINT` works, with PostgreSQL's and MySQL's names for unnamed keys. MySQL ignores a `REFERENCES` written on a column, as MySQL does. `ON UPDATE CASCADE` acts as `NO ACTION`.
- Oracle global temporary tables lose their rows at commit (`ON COMMIT DELETE ROWS`) and when a new connection opens the file; MySQL `ON UPDATE CURRENT_TIMESTAMP` columns are set by an `UPDATE` that does not set them.
- System views: T-SQL `sys.tables`, `sys.columns`, `sys.objects`, `sys.views`, `sys.schemas` and `OBJECT_ID()`; Oracle `USER_`/`ALL_TABLES`, `USER_`/`ALL_TAB_COLUMNS`, `USER_VIEWS`, `USER_SEQUENCES`, `USER_OBJECTS`, `USER_INDEXES`, `USER_TAB_COMMENTS`; DB2 `SYSCAT.TABLES`, `SYSCAT.COLUMNS`, `SYSIBM.SYSTABLES` (the columns applications commonly read). T-SQL `IF OBJECT_ID(...) IS [NOT] NULL` and `IF [NOT] EXISTS (...)` around one `DROP` or `CREATE` work; other `IF` raises `TranslationError`.
- Older SQL forms: recursive CTEs without `RECURSIVE` (T-SQL, Oracle, DB2), Oracle `(+)` outer joins, Oracle `CONNECT BY` (`START WITH`, `PRIOR`, `LEVEL`, `NOCYCLE`, `ORDER SIBLINGS BY`, `SYS_CONNECT_BY_PATH`, `CONNECT_BY_ROOT`, depth-first order, and `CONNECT BY LEVEL <= n`), `TOP n WITH TIES` and `FETCH ... WITH TIES`, Oracle `'31-JAN-26'` and T-SQL `'20260131'` date strings, T-SQL `DATEPART(weekday, ...)`, MySQL `UNIX_TIMESTAMP` / `FROM_UNIXTIME` in local time.
- Translations are cached per connection (bulk `executemany` is about five times faster); the cache is emptied by this connection's DDL and by a rollback. DDL another connection commits to the same file is seen after this connection's next rollback or DDL.

## Compatibility

Checked against real servers in Docker for PostgreSQL, MySQL, Oracle, T-SQL and DB2 (`pytest -m differential`): values, their Python types with `POLYQUACK_DIFF_EXACT=1`, and column names. The T-SQL checks use Babelfish for PostgreSQL, a community image, not Microsoft SQL Server: where Babelfish names an unaliased expression after its function, polyquack follows SQL Server (`''`), and Babelfish has no `MERGE`.

Known differences, with the MySQL ones low priority:

- MySQL `||` is logical OR, not concatenation.
- `lastrowid` is `None` for Oracle and PostgreSQL (their drivers report a ROWID or OID); use `RETURNING`.
- An explicit value inserted into a MySQL `AUTO_INCREMENT` column does not move the counter on, as MySQL does.
- T-SQL and MySQL `COLLATE` clauses are mapped by name: case-sensitive and binary collations (`Latin1_General_CS_AS`, `utf8mb4_bin`) compare exactly, `_CI` ones ignore case, `_AI` ones accents too. Other collation names raise an error.
- T-SQL `OUTPUT inserted.c` / `deleted.c` works as `RETURNING`; `deleted.c` in an `UPDATE` and `OUTPUT ... INTO` raise `TranslationError`.
- T-SQL `DATALENGTH` counts UTF-8 bytes of text; SQL Server counts `NVARCHAR` as UTF-16 and numbers by their storage size.
- T-SQL `LIKE` is rewritten to `ILIKE`, which matches the default case-insensitive collation only.
- Only input binds are supported; OUT binds are not.
- A failing statement discards all pending work; see [Transactions](#transactions).
- Oracle `BINARY_FLOAT` is stored as `DOUBLE`, so it is more precise than in Oracle.
- MySQL `BIT(n)` columns added with `ALTER TABLE` are not limited to `n` bits.

Open bugs, with examples, are listed in [ISSUES.md](ISSUES.md).

## Development

```bash
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
ruff check --fix . && ruff format .
mypy
pytest
```

`ruff` and `mypy` target Python 3.12, so syntax newer than the minimum version is reported.

### Differential tests

These run each test case on a real server and on polyquack, and compare the results. They are opt-in, need Docker (`DOCKER_HOST` is honoured), and start disposable containers on random local ports:

```bash
uv pip install -e ".[dev,differential]"
pytest -m differential
```

| Engine     | Image                                  |
|------------|----------------------------------------|
| PostgreSQL | `postgres:16-alpine`                   |
| MySQL      | `mysql:8.4`                            |
| Oracle     | `gvenzl/oracle-free:slim-faststart`    |
| T-SQL      | `jonathanpotts/babelfishpg` (Babelfish) |
| DB2        | `icr.io/db2_community/db2` (privileged, about 3.7 GB, minutes to start; set `POLYQUACK_DIFF_DB2_PORT` to use a running one) |

The first run pulls the images and can take several minutes. Mismatches that are known are marked as strict xfails; remove the marker when a case starts matching.

Cases live in `tests/differential/cases.py` (core) and `tests/differential/coverage_cases.py` (dates, strings, NULL handling, pagination, GROUP BY, INSERT ... SELECT). A case can run extra statements before its query with `before=`.

Values are compared after normalizing numbers (`2`, `2.0` and `Decimal('2')` are equal). Cases with `exact_types=True` also compare Python types; `POLYQUACK_DIFF_EXACT=1 pytest -m differential` does that for every case.
