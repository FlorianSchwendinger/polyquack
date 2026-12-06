"""Application schemas: table definitions, foreign keys, system views, older SQL forms."""

import time
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

import pytest

from polyquack import Connection, IntegrityError, TranslationError, connect


@pytest.fixture
def pg(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "pg.duckdb", dialect="postgres", autocommit=True) as conn:
        conn.execute("CREATE TABLE parent (id INT PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO parent VALUES (1, 'a'), (2, 'b'), (3, 'c')")
        yield conn


def test_on_delete_cascade_reaches_grandchildren(pg: Connection) -> None:
    pg.execute(
        "CREATE TABLE child (id INT PRIMARY KEY, pid INT REFERENCES parent ON DELETE CASCADE)"
    )
    pg.execute("CREATE TABLE grand (id INT, cid INT REFERENCES child (id) ON DELETE CASCADE)")
    pg.execute("INSERT INTO child VALUES (10, 1), (20, 2)")
    pg.execute("INSERT INTO grand VALUES (100, 10), (200, 20)")
    pg.execute("DELETE FROM parent WHERE id = 1")
    assert pg.execute("SELECT id FROM child") == [(20,)]
    assert pg.execute("SELECT id FROM grand") == [(200,)]


def test_on_delete_set_null(pg: Connection) -> None:
    pg.execute(
        "CREATE TABLE child (id INT, pid INT, "
        "CONSTRAINT fk FOREIGN KEY (pid) REFERENCES parent (id) ON DELETE SET NULL)"
    )
    pg.execute("INSERT INTO child VALUES (10, 1)")
    pg.execute("DELETE FROM parent WHERE id = 1")
    assert pg.execute("SELECT id, pid FROM child") == [(10, None)]


def test_no_action_blocks_the_delete(pg: Connection) -> None:
    pg.execute("CREATE TABLE child (id INT, pid INT REFERENCES parent (id))")
    pg.execute("INSERT INTO child VALUES (10, 3)")
    with pytest.raises(IntegrityError, match="still referenced"):
        pg.execute("DELETE FROM parent WHERE id = 3")
    assert pg.execute("SELECT COUNT(*) FROM parent") == [(3,)]


def test_references_are_checked_on_insert_and_update(pg: Connection) -> None:
    pg.execute("CREATE TABLE child (id INT, pid INT REFERENCES parent (id))")
    pg.execute("INSERT INTO child VALUES (10, 1), (11, NULL)")
    with pytest.raises(IntegrityError, match="does not have"):
        pg.execute("INSERT INTO child VALUES (12, 99)")
    with pytest.raises(IntegrityError, match="missing"):
        pg.execute("UPDATE child SET pid = 98 WHERE id = 10")
    with pytest.raises(IntegrityError, match="still referenced"):
        pg.execute("UPDATE parent SET id = 7 WHERE id = 1")
    pg.execute("UPDATE child SET pid = 2 WHERE id = 10")
    assert pg.execute("SELECT pid FROM child WHERE id = 10") == [(2,)]


def test_children_then_parent_in_one_transaction(tmp_path: Path) -> None:
    # DuckDB's own foreign keys reject this: they do not see the transaction's deletes.
    with connect(tmp_path / "t.duckdb", dialect="postgres") as conn:
        conn.execute("CREATE TABLE parent (id INT PRIMARY KEY)")
        conn.execute("CREATE TABLE child (id INT, pid INT REFERENCES parent (id))")
        conn.execute("INSERT INTO parent VALUES (1)")
        conn.execute("INSERT INTO child VALUES (10, 1)")
        conn.commit()
        conn.execute("DELETE FROM child WHERE pid = 1")
        conn.execute("DELETE FROM parent WHERE id = 1")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM parent") == [(0,)]


def test_self_referencing_cascade(pg: Connection) -> None:
    pg.execute(
        "CREATE TABLE cat (id INT PRIMARY KEY, up INT REFERENCES cat (id) ON DELETE CASCADE)"
    )
    pg.execute("INSERT INTO cat VALUES (1, NULL), (2, 1), (3, 2), (4, NULL)")
    pg.execute("DELETE FROM cat WHERE id = 1")
    assert pg.execute("SELECT id FROM cat") == [(4,)]


def test_alter_table_adds_and_drops_foreign_keys(pg: Connection) -> None:
    pg.execute("CREATE TABLE child (id INT, pid INT REFERENCES parent)")
    pg.execute("ALTER TABLE child DROP CONSTRAINT child_pid_fkey")  # PostgreSQL's name
    pg.execute("INSERT INTO child VALUES (1, 99)")
    pg.execute("DELETE FROM child")
    pg.execute("ALTER TABLE child ADD CONSTRAINT fk FOREIGN KEY (pid) REFERENCES parent (id)")
    with pytest.raises(IntegrityError, match="fk"):
        pg.execute("INSERT INTO child VALUES (2, 98)")


def test_table_comment_keeps_foreign_keys(tmp_path: Path) -> None:
    with connect(tmp_path / "o.duckdb", dialect="oracle", autocommit=True) as conn:
        conn.execute("CREATE TABLE parent (id NUMBER PRIMARY KEY)")
        conn.execute("CREATE TABLE child (id NUMBER, pid NUMBER REFERENCES parent)")
        conn.execute("COMMENT ON TABLE child IS 'children'")
        assert conn.execute(
            "SELECT comments FROM user_tab_comments WHERE table_name = 'CHILD'"
        ) == [("children",)]
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO child VALUES (1, 5)")


def test_mysql_ignores_column_references(tmp_path: Path) -> None:
    with connect(tmp_path / "m.duckdb", dialect="mysql", autocommit=True) as conn:
        conn.execute("CREATE TABLE p (id INT PRIMARY KEY)")
        conn.execute("CREATE TABLE c (id INT, pid INT REFERENCES p (id))")
        conn.execute("INSERT INTO c VALUES (1, 99)")  # MySQL parses it but does not enforce it
        assert conn.execute("SELECT pid FROM c") == [(99,)]


def test_oracle_global_temporary_table(tmp_path: Path) -> None:
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE GLOBAL TEMPORARY TABLE tmp (x NUMBER) ON COMMIT DELETE ROWS")
        conn.execute("CREATE GLOBAL TEMPORARY TABLE kept (x NUMBER) ON COMMIT PRESERVE ROWS")
        conn.execute("INSERT INTO tmp VALUES (1)")
        conn.execute("INSERT INTO kept VALUES (1)")
        assert conn.execute("SELECT COUNT(*) FROM tmp") == [(1,)]
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM tmp") == [(0,)]
        assert conn.execute("SELECT COUNT(*) FROM kept") == [(1,)]
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:  # a new session
        assert conn.execute("SELECT COUNT(*) FROM kept") == [(0,)]


def test_mysql_table_definition(tmp_path: Path) -> None:
    with connect(tmp_path / "m.duckdb", dialect="mysql", autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE `m` (`id` INT UNSIGNED NOT NULL AUTO_INCREMENT, "
            "`s` ENUM('a','b') NOT NULL DEFAULT 'a', `n` INT, "
            "`updated` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, "
            "PRIMARY KEY (`id`), KEY `ix_s` (`s`)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        conn.execute("INSERT INTO m (s, n) VALUES ('b', 1)")
        first = conn.execute("SELECT updated FROM m")[0][0]
        time.sleep(0.01)
        conn.execute("UPDATE m SET n = 2")
        (later,) = conn.execute("SELECT updated FROM m")[0]
        assert isinstance(later, datetime)
        assert later.tzinfo is None
        assert later > first
        assert conn.execute("SELECT id, s FROM m") == [(1, "b")]
        assert conn.execute("SELECT COUNT(*) FROM duckdb_indexes() WHERE index_name = 'ix_s'") == [
            (1,)
        ]


def test_tsql_table_definition(tmp_path: Path) -> None:
    with connect(tmp_path / "t.duckdb", dialect="tsql", autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE [dbo].[p] ([id] INT IDENTITY(1,1) NOT NULL "
            "CONSTRAINT [pk_p] PRIMARY KEY CLUSTERED, [name] NVARCHAR(MAX)) ON [PRIMARY]"
        )
        conn.execute(
            "CREATE TABLE c (id INT NOT NULL, pid INT REFERENCES p (id) ON DELETE CASCADE, "
            "CONSTRAINT pk_c PRIMARY KEY CLUSTERED (id ASC), UNIQUE NONCLUSTERED (pid))"
        )
        conn.execute(
            "CREATE NONCLUSTERED INDEX ix ON dbo.c (pid DESC) INCLUDE (id) WITH (FILLFACTOR = 80)"
        )
        conn.execute("INSERT INTO dbo.p (name) VALUES (N'Ünïcode')")
        conn.execute("INSERT INTO c VALUES (1, 1)")
        assert conn.execute("SELECT p.name FROM [dbo].[p] p JOIN c ON c.pid = p.id") == [
            ("Ünïcode",)
        ]
        conn.execute("CREATE TABLE #tmp (x INT)")
        # SQL Server's #tmp is a temporary table (sqlglot names it tmp).
        sql = "SELECT temporary FROM duckdb_tables() WHERE table_name = 'tmp'"
        assert conn.execute(sql) == [(True,)]


def test_index_options_are_dropped(pg: Connection) -> None:
    pg.execute(
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ix ON parent USING btree (lower(name))"
    )
    pg.execute("CREATE INDEX ix2 ON parent (id DESC NULLS LAST) WHERE id > 0")
    with pytest.raises(TranslationError, match="UNIQUE index with a WHERE"):
        pg.execute("CREATE UNIQUE INDEX ix3 ON parent (id) WHERE id > 0")


def test_tsql_if_object_id(tmp_path: Path) -> None:
    with connect(tmp_path / "t.duckdb", dialect="tsql", autocommit=True) as conn:
        conn.execute("IF OBJECT_ID('dbo.t', 'U') IS NOT NULL DROP TABLE t")
        conn.execute("IF OBJECT_ID('t') IS NULL CREATE TABLE t (id INT)")
        conn.execute("IF OBJECT_ID('t') IS NULL CREATE TABLE t (id INT)")  # exists: skipped
        assert conn.execute(
            "SELECT CASE WHEN OBJECT_ID('[dbo].[t]') IS NOT NULL THEN 1 END, OBJECT_ID('nope')"
        ) == [(1, None)]
        conn.execute("IF EXISTS (SELECT 1 FROM sys.tables WHERE name = 't') DROP TABLE t")
        assert conn.execute("SELECT COUNT(*) FROM sys.tables") == [(0,)]
        with pytest.raises(TranslationError, match="IF"):
            conn.execute("IF 1 = 1 SELECT 1")


@pytest.mark.parametrize(
    ("dialect", "sql", "expected"),
    [
        ("tsql", "SELECT name FROM sys.tables", [("p",)]),
        (
            "tsql",
            "SELECT c.name FROM sys.columns c JOIN sys.objects o ON c.object_id = o.object_id "
            "WHERE o.name = 'p' ORDER BY c.column_id",
            [("id",), ("name",)],
        ),
        ("oracle", "SELECT table_name FROM user_tables", [("P",)]),
        (
            "oracle",
            "SELECT column_name, data_type, nullable FROM user_tab_columns ORDER BY column_id",
            [("ID", "NUMBER", "N"), ("NAME", "VARCHAR2", "Y")],
        ),
        ("db2", "SELECT tabname, type FROM syscat.tables", [("P", "T")]),
        (
            "db2",
            "SELECT colname, colno FROM syscat.columns ORDER BY colno",
            [("ID", 0), ("NAME", 1)],
        ),
    ],
)
def test_system_views(
    tmp_path: Path, dialect: str, sql: str, expected: list[tuple[object, ...]]
) -> None:
    with connect(tmp_path / "v.duckdb", dialect=dialect) as conn:
        conn.execute("CREATE TABLE p (id INT NOT NULL PRIMARY KEY, name VARCHAR(10))")
        assert conn.execute(sql) == expected


def test_recursive_cte_without_keyword(tmp_path: Path) -> None:
    with connect(tmp_path / "t.duckdb", dialect="tsql") as conn:
        sql = "WITH r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r"
        assert conn.execute(sql) == [(1,), (2,), (3,)]


@pytest.fixture
def tree(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "o.duckdb", dialect="oracle", autocommit=True) as conn:
        conn.execute("CREATE TABLE t (id NUMBER, parent_id NUMBER, name VARCHAR2(10))")
        for row in ("1, NULL, 'root'", "2, 1, 'b'", "3, 1, 'a'", "4, 3, 'x'", "5, NULL, 'r2'"):
            conn.execute(f"INSERT INTO t VALUES ({row})")  # noqa: S608 - test data
        yield conn


def test_oracle_outer_join_marker(tree: Connection) -> None:
    sql = (
        "SELECT p.id, c.id FROM t p, t c WHERE p.id = c.parent_id(+) AND p.id IN (2, 3) ORDER BY 1"
    )
    assert tree.execute(sql) == [(2, None), (3, 4)]


def test_connect_by_walks_depth_first(tree: Connection) -> None:
    rows = tree.execute(
        "SELECT LEVEL, id, SYS_CONNECT_BY_PATH(name, '/'), CONNECT_BY_ROOT name FROM t "
        "START WITH parent_id IS NULL CONNECT BY PRIOR id = parent_id ORDER SIBLINGS BY name"
    )
    # ORDER SIBLINGS BY orders the roots too: r2 before root.
    assert rows == [
        (1, 5, "/r2", "r2"),
        (1, 1, "/root", "root"),
        (2, 3, "/root/a", "root"),
        (3, 4, "/root/a/x", "root"),
        (2, 2, "/root/b", "root"),
    ]


def test_connect_by_filters_after_the_walk(tree: Connection) -> None:
    sql = (
        "SELECT * FROM t WHERE LEVEL > 1 START WITH id = 1 CONNECT BY PRIOR id = parent_id "
        "ORDER BY id"
    )
    assert tree.execute(sql) == [(2, 1, "b"), (3, 1, "a"), (4, 3, "x")]


def test_connect_by_row_generator(tree: Connection) -> None:
    assert tree.execute("SELECT LEVEL FROM dual CONNECT BY LEVEL <= 3") == [(1,), (2,), (3,)]


@pytest.mark.parametrize(
    ("dialect", "sql"),
    [
        ("tsql", "SELECT TOP 1 WITH TIES n FROM s ORDER BY n"),
        ("oracle", "SELECT n FROM s ORDER BY n FETCH FIRST 1 ROWS WITH TIES"),
        ("postgres", "SELECT n FROM s ORDER BY n FETCH FIRST 1 ROWS WITH TIES"),
    ],
)
def test_with_ties(tmp_path: Path, dialect: str, sql: str) -> None:
    with connect(tmp_path / "w.duckdb", dialect=dialect) as conn:
        conn.execute("CREATE TABLE s (n INT)")
        conn.execute("INSERT INTO s VALUES (1), (1), (2)")
        assert conn.execute(sql) == [(1,), (1,)]


def test_date_strings(tmp_path: Path) -> None:
    with connect(tmp_path / "o.duckdb", dialect="oracle") as conn:
        conn.execute("CREATE TABLE t (id NUMBER, d DATE)")
        conn.execute("INSERT INTO t VALUES (1, '31-JAN-26'), (2, '15-mar-75')")
        conn.execute("UPDATE t SET d = '01-FEB-2026' WHERE id = 1")
        rows = conn.execute("SELECT id, d FROM t WHERE d > '01-JAN-1980'")
        assert rows == [(1, datetime(2026, 2, 1))]
    with connect(tmp_path / "t.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE t (id INT, d DATETIME)")
        conn.execute("INSERT INTO t VALUES (1, '20260131 10:20:30')")
        assert conn.execute("SELECT id FROM t WHERE d >= '20260131'") == [(1,)]
        rows = conn.execute("SELECT CAST('20260131' AS DATE), DATEPART(weekday, '2026-01-31')")
        assert rows == [(date(2026, 1, 31), 7)]


def test_mysql_unix_time_is_local(tmp_path: Path) -> None:
    with connect(tmp_path / "m.duckdb", dialect="mysql") as conn:
        local = datetime(2026, 1, 31)
        rows = conn.execute(
            "SELECT UNIX_TIMESTAMP('2026-01-31'), FROM_UNIXTIME(%s)", [int(local.timestamp())]
        )
        assert rows == [(int(local.timestamp()), local)]


def test_translations_are_cached_until_the_catalog_changes(tmp_path: Path) -> None:
    with connect(tmp_path / "c.duckdb", dialect="tsql") as conn:
        conn.execute("CREATE TABLE t (a VARCHAR(5))")
        conn.execute("INSERT INTO t VALUES ('x')")
        assert conn.execute("SELECT a + 1 FROM t WHERE 1 = 0") == []  # typed: a is text
        conn.rollback()  # undoes the table: the cached translation must not be reused
        conn.execute("CREATE TABLE t (a INT)")
        conn.execute("INSERT INTO t VALUES (1)")
        assert conn.execute("SELECT a + 1 FROM t") == [(2,)]
