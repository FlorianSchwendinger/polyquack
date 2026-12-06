"""What applications do first: generated keys, upserts, lookups by name, column names."""

from decimal import Decimal
from pathlib import Path

import pytest

from polyquack import DataError, connect


@pytest.mark.parametrize(
    ("dialect", "create", "last_id"),
    [
        (
            "tsql",
            "CREATE TABLE a (id INT IDENTITY(5,2) PRIMARY KEY, n INT)",
            "SELECT SCOPE_IDENTITY()",
        ),
        (
            "mysql",
            "CREATE TABLE a (id INT AUTO_INCREMENT PRIMARY KEY, n INT)",
            "SELECT LAST_INSERT_ID()",
        ),
        ("postgres", "CREATE TABLE a (id SERIAL PRIMARY KEY, n INT)", "SELECT currval('a_id_seq')"),
        ("oracle", "CREATE TABLE a (id NUMBER GENERATED AS IDENTITY, n NUMBER)", None),
        (
            "db2",
            "CREATE TABLE a (id INT NOT NULL GENERATED ALWAYS AS IDENTITY "
            "(START WITH 5, INCREMENT BY 2), n INT)",
            "SELECT IDENTITY_VAL_LOCAL() FROM SYSIBM.SYSDUMMY1",
        ),
    ],
)
def test_identity_columns(tmp_path: Path, dialect: str, create: str, last_id: str | None) -> None:
    with connect(tmp_path / "a.duckdb", dialect=dialect) as conn:
        conn.execute(create)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO a (n) VALUES (10)")
        cursor.execute("INSERT INTO a (n) VALUES (20)")
        ids = [row[0] for row in conn.execute("SELECT id FROM a ORDER BY id")]
        assert ids[1] > ids[0]
        if last_id is not None:
            assert conn.execute(last_id)[0][0] == ids[1]
        if dialect in ("tsql", "mysql", "db2"):
            assert cursor.lastrowid == ids[1]
        # A table created again starts again: its sequence is created afresh.
        conn.execute("DROP TABLE a")
        conn.execute(create)
        conn.execute("INSERT INTO a (n) VALUES (30)")
        assert conn.execute("SELECT id FROM a") == [(ids[0],)]


def test_tsql_identity_values_are_decimals(tmp_path: Path) -> None:
    with connect(tmp_path / "a.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE a (id INT IDENTITY PRIMARY KEY, n INT)")
        rows = conn.execute("INSERT INTO a (n) VALUES (1); SELECT SCOPE_IDENTITY(), @@IDENTITY")
    assert rows == [(Decimal(1), Decimal(1))]


def test_mysql_last_insert_id_is_the_first_of_a_multi_row_insert(tmp_path: Path) -> None:
    with connect(tmp_path / "a.duckdb", dialect="mysql") as conn:
        conn.execute("CREATE TABLE a (id INT AUTO_INCREMENT PRIMARY KEY, n INT) AUTO_INCREMENT=100")
        conn.execute("INSERT INTO a (n) VALUES (1), (2), (3)")
        assert conn.execute("SELECT LAST_INSERT_ID()") == [(100,)]


def test_sequences(tmp_path: Path) -> None:
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE SEQUENCE s START WITH 5")
        assert conn.execute("SELECT s.NEXTVAL, s.CURRVAL FROM dual") == [(5, 5)]
    with connect(tmp_path / "t.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE SEQUENCE s START WITH 5")
        assert conn.execute("SELECT NEXT VALUE FOR s") == [(5,)]
    with connect(tmp_path / "d.duckdb", dialect="db2") as conn:
        conn.execute("CREATE SEQUENCE s START WITH 5")
        sql = "SELECT NEXT VALUE FOR s, PREVIOUS VALUE FOR s FROM SYSIBM.SYSDUMMY1"
        assert conn.execute(sql) == [(5, 5)]


def test_mysql_upserts(tmp_path: Path) -> None:
    with connect(tmp_path / "m.duckdb", dialect="mysql") as conn:
        conn.execute("CREATE TABLE a (id INT PRIMARY KEY, n VARCHAR(5), c INT DEFAULT 0)")
        conn.execute("INSERT INTO a (id, n) VALUES (1, 'x')")
        conn.execute("INSERT INTO a (id, n) VALUES (1, 'y') ON DUPLICATE KEY UPDATE n = VALUES(n)")
        conn.execute(
            "INSERT INTO a (id, n) VALUES (1, 'z') AS new "
            "ON DUPLICATE KEY UPDATE n = new.n, c = a.c + 1"
        )
        conn.execute("INSERT IGNORE INTO a (id, n) VALUES (1, 'ignored'), (2, 'b')")
        assert conn.execute("SELECT * FROM a ORDER BY id") == [(1, "z", 1), (2, "b", 0)]
        conn.execute("REPLACE INTO a (id, n) VALUES (2, 'r')")
        assert conn.execute("SELECT n FROM a WHERE id = 2") == [("r",)]


def test_oracle_merge_using_dual(tmp_path: Path) -> None:
    sql = (
        "MERGE INTO c USING dual ON (c.id = 1) WHEN MATCHED THEN UPDATE SET name = 'u' "
        "WHEN NOT MATCHED THEN INSERT (id, name) VALUES (1, 'n')"
    )
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE c (id NUMBER PRIMARY KEY, name VARCHAR2(5))")
        conn.execute(sql)
        conn.execute(sql)
        assert conn.execute("SELECT id, name FROM c") == [(1, "u")]


@pytest.mark.parametrize(
    ("dialect", "matches"),
    [("tsql", [1, 2]), ("mysql", [1, 2]), ("postgres", [1]), ("oracle", [1]), ("db2", [1])],
)
def test_text_comparison_case(tmp_path: Path, dialect: str, matches: list[int]) -> None:
    with connect(tmp_path / "c.duckdb", dialect=dialect) as conn:
        conn.execute("CREATE TABLE p (id INT, name VARCHAR(10))")
        conn.execute("INSERT INTO p VALUES (1, 'ALICE'), (2, 'alice')")
        rows = conn.execute("SELECT id FROM p WHERE name = 'ALICE' ORDER BY id")
    assert [row[0] for row in rows] == matches


def test_mysql_ignores_accents_and_tsql_trailing_blanks(tmp_path: Path) -> None:
    with connect(tmp_path / "m.duckdb", dialect="mysql") as conn:
        assert conn.execute("SELECT 'cafe' = 'café', 'a' = 'a '") == [(1, 0)]
    with connect(tmp_path / "t.duckdb", dialect="tsql") as conn:
        assert conn.execute("SELECT CASE WHEN 'a' = 'a  ' THEN 1 ELSE 0 END") == [(1,)]


def test_tsql_convert_raises_on_bad_input(tmp_path: Path) -> None:
    with connect(tmp_path / "t.duckdb", dialect="tsql") as conn:
        assert conn.execute("SELECT CONVERT(INT, '12'), CONVERT(INT, 2.7)") == [(12, 2)]
        with pytest.raises(DataError):
            conn.execute("SELECT CONVERT(INT, 'abc')")


@pytest.mark.parametrize(
    ("dialect", "sql", "names"),
    [
        (
            "oracle",
            "SELECT id, COUNT(*), 'a' || name, n AS total FROM p GROUP BY id, name, n",
            ["ID", "COUNT(*)", "'A'||NAME", "TOTAL"],
        ),
        (
            "db2",
            "SELECT id, COUNT(*), name AS label FROM p GROUP BY id, name",
            ["ID", "2", "LABEL"],
        ),
        (
            "postgres",
            "SELECT ID, COUNT(*), id + 1, CASE WHEN id > 1 THEN 1 END, TRIM(name) "
            "FROM p GROUP BY id, name",
            ["id", "count", "?column?", "case", "btrim"],
        ),
        (
            "mysql",
            "SELECT id, COUNT(*), COALESCE(name, 'x') FROM p GROUP BY id, name",
            ["id", "COUNT(*)", "COALESCE(name, 'x')"],
        ),
        ("tsql", "SELECT id, COUNT(*) AS c, COUNT(*) FROM p GROUP BY id", ["id", "c", ""]),
        ("oracle", "SELECT * FROM p", ["ID", "NAME", "N"]),
        ("postgres", "SELECT p.*, 1 AS one FROM p", ["id", "name", "n", "one"]),
    ],
)
def test_column_names_match_the_driver(
    tmp_path: Path, dialect: str, sql: str, names: list[str]
) -> None:
    with connect(tmp_path / "n.duckdb", dialect=dialect) as conn:
        conn.execute("CREATE TABLE p (Id INT, Name VARCHAR(10), N INT)")
        cursor = conn.cursor()
        cursor.execute(sql)
        assert [column[0] for column in cursor.description or ()] == names


@pytest.mark.parametrize(
    ("dialect", "column", "count"),
    [
        ("tsql", "VARCHAR(10) COLLATE Latin1_General_CS_AS", 0),
        ("tsql", "VARCHAR(10) COLLATE Latin1_General_CI_AS", 1),
        ("mysql", "VARCHAR(10) COLLATE utf8mb4_bin", 0),
        ("mysql", "VARCHAR(10) COLLATE utf8mb4_0900_ai_ci", 1),
    ],
)
def test_collate_clauses(tmp_path: Path, dialect: str, column: str, count: int) -> None:
    with connect(tmp_path / "c.duckdb", dialect=dialect) as conn:
        conn.execute(f"CREATE TABLE p (name {column})")
        conn.execute("INSERT INTO p VALUES ('alice')")
        assert conn.execute("SELECT COUNT(*) FROM p WHERE name = 'ALICE'") == [(count,)]


def test_collate_in_an_expression(tmp_path: Path) -> None:
    with connect(tmp_path / "c.duckdb", dialect="tsql") as conn:
        sql = "SELECT COUNT(*) WHERE 'a' = 'A' COLLATE Latin1_General_CS_AS"
        assert conn.execute(sql) == [(0,)]
