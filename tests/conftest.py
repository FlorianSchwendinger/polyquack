"""Shared fixtures: a PostgreSQL-dialect file with a seeded `users` table."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from polyquack import Connection, connect


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[Connection]:
    with connect(tmp_path / "users.duckdb", dialect="postgres") as connection:
        connection.execute("CREATE TABLE users (id INT PRIMARY KEY, name VARCHAR)")
        connection.execute("INSERT INTO users (id, name) VALUES (1, 'alice'), (2, 'bob')")
        connection.commit()
        yield connection
