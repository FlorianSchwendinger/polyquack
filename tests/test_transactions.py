"""commit, rollback, close and autocommit semantics."""

from pathlib import Path

import pytest

from polyquack import IntegrityError, OperationalError, TransactionAbortedError, connect


def _count(path: Path) -> int:
    with connect(path, dialect="postgres") as conn:
        return int(conn.execute("SELECT count(*) FROM t")[0][0])


def _make_table(path: Path) -> None:
    with connect(path, dialect="postgres") as conn:
        conn.execute("CREATE TABLE t (id INT PRIMARY KEY)")
        conn.commit()


def test_rollback_discards_pending_rows(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM t") == [(0,)]


def test_commit_makes_rows_permanent(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    assert _count(path) == 1


def test_close_discards_pending_rows(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        conn.execute("INSERT INTO t VALUES (1)")
    assert _count(path) == 0


def test_autocommit_commits_each_statement(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres", autocommit=True) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
    assert _count(path) == 1


def test_autocommit_can_be_toggled(tmp_path: Path) -> None:
    with connect(tmp_path / "t.duckdb", dialect="postgres") as conn:
        assert conn.autocommit is False
        conn.autocommit = True
        assert conn.autocommit is True


def test_error_aborts_transaction_and_discards_pending(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO t VALUES (1)")
        assert conn.aborted is True
        conn.rollback()
        assert conn.aborted is False
        assert conn.execute("SELECT count(*) FROM t") == [(0,)]


def test_statement_after_error_raises_until_rollback(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO t VALUES (1); INSERT INTO t VALUES (1)")
        with pytest.raises(TransactionAbortedError, match="rollback"):
            conn.execute("INSERT INTO t VALUES (2)")
        conn.rollback()
        conn.execute("INSERT INTO t VALUES (2)")
        conn.commit()
    assert _count(path) == 1


def test_commit_after_error_raises_and_commits_nothing(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(TransactionAbortedError):
            conn.commit()
        assert conn.aborted is True
    assert _count(path) == 0


def test_aborted_error_is_operational_error() -> None:
    assert issubclass(TransactionAbortedError, OperationalError)


def test_rollback_statement_clears_aborted_transaction(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO t VALUES (1); INSERT INTO t VALUES (1)")
        conn.execute("ROLLBACK; INSERT INTO t VALUES (2)")
        conn.commit()
    assert _count(path) == 1


def test_commit_statement_in_aborted_transaction_raises(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO t VALUES (1); INSERT INTO t VALUES (1)")
        with pytest.raises(TransactionAbortedError):
            conn.execute("COMMIT")


def test_cursor_after_error_raises_until_rollback(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as conn:
        cur = conn.cursor()
        with pytest.raises(IntegrityError):
            cur.executemany("INSERT INTO t VALUES (%s)", [(1,), (1,)])
        with pytest.raises(TransactionAbortedError):
            cur.execute("SELECT 1")
        conn.rollback()
        assert cur.execute("SELECT 1").fetchall() == [(1,)]


def test_autocommit_error_does_not_abort(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres", autocommit=True) as conn:
        conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO t VALUES (1)")
        assert conn.aborted is False
        conn.execute("INSERT INTO t VALUES (2)")
    assert _count(path) == 2


def test_autocommit_explicit_transaction_rolls_back(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="tsql", autocommit=True) as conn:
        conn.execute("BEGIN TRANSACTION; INSERT INTO t VALUES (1); ROLLBACK")
        conn.execute("BEGIN TRANSACTION")
        conn.execute("INSERT INTO t VALUES (2)")
        conn.execute("ROLLBACK")
        conn.execute("INSERT INTO t VALUES (3)")
    assert _count(path) == 1


def test_autocommit_explicit_transaction_commits(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres", autocommit=True) as conn:
        conn.execute("BEGIN")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.execute("INSERT INTO t VALUES (2)")
        conn.execute("BEGIN")
        conn.execute("INSERT INTO t VALUES (3)")
    # close() discards the open explicit transaction; 1 and 2 were committed.
    assert _count(path) == 2


def test_autocommit_error_in_explicit_transaction_aborts(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres", autocommit=True) as conn:
        conn.execute("BEGIN")
        conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(IntegrityError):
            conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(TransactionAbortedError):
            conn.execute("INSERT INTO t VALUES (2)")
        conn.execute("ROLLBACK")
        conn.execute("INSERT INTO t VALUES (4)")
    assert _count(path) == 1


def test_failed_commit_raises_and_leaves_a_clean_transaction(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    _make_table(path)
    with connect(path, dialect="postgres") as first, connect(path, dialect="postgres") as second:
        first.execute("INSERT INTO t VALUES (1)")
        second.execute("INSERT INTO t VALUES (1)")
        first.commit()
        with pytest.raises(IntegrityError, match="constraint"):
            second.commit()
        assert second.aborted is False
        second.execute("INSERT INTO t VALUES (2)")
        second.rollback()
        assert second.execute("SELECT count(*) FROM t") == [(1,)]
