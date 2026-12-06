"""Fixtures that start real database servers and open native connections to them.

Run with: pytest -m differential
Requires Docker (honours DOCKER_HOST) and the `differential` extra. Only DB2:
pytest -m differential -k db2 (see `db2_server` to reuse a running container).
"""

import os
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tests.differential.servers import Server, docker_available, running_server

PASSWORD = "devsql-test"  # noqa: S105 - throwaway password for a disposable test container


def _skip_without_docker() -> None:
    if not docker_available():
        pytest.skip("Docker daemon is not available")


def _open_postgres(port: int) -> Any:
    import psycopg  # noqa: PLC0415 - optional test dependency

    conn = psycopg.connect(
        host="127.0.0.1",
        port=port,
        user="postgres",
        password=PASSWORD,
        dbname="postgres",
        autocommit=True,
        connect_timeout=5,
    )
    return conn


def _open_mysql(port: int) -> Any:
    import pymysql  # noqa: PLC0415 - optional test dependency

    conn = pymysql.connect(
        host="127.0.0.1",
        port=port,
        user="root",
        password=PASSWORD,
        database="mysql",
        autocommit=True,
        connect_timeout=5,
    )
    return conn


def _open_oracle(port: int) -> Any:
    import oracledb  # noqa: PLC0415 - optional test dependency

    conn = oracledb.connect(
        user="system",
        password=PASSWORD,
        dsn=f"127.0.0.1:{port}/FREEPDB1",
    )
    conn.autocommit = True
    return conn


def _open_tsql(port: int) -> Any:
    import pymssql  # noqa: PLC0415 - optional test dependency

    # Babelfish image defaults: user babelfish_user, password 12345678, database master.
    return pymssql.connect(
        server="127.0.0.1",
        port=str(port),
        user="babelfish_user",
        password="12345678",  # noqa: S106 - image default for a disposable local container
        database="master",
        autocommit=True,
        login_timeout=5,
    )


def _open_db2(port: int) -> Any:
    import ibm_db_dbi  # noqa: PLC0415 - optional test dependency

    conn = ibm_db_dbi.connect(
        f"DATABASE=testdb;HOSTNAME=127.0.0.1;PORT={port};PROTOCOL=TCPIP;"
        f"UID=db2inst1;PWD={PASSWORD};CONNECTTIMEOUT=5",
        "",
        "",
    )
    conn.set_autocommit(True)
    return conn


OPENERS: dict[str, Callable[[int], Any]] = {
    "postgres": _open_postgres,
    "mysql": _open_mysql,
    "oracle": _open_oracle,
    "tsql": _open_tsql,
    "db2": _open_db2,
}


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[Server]:
    """Session-wide PostgreSQL container."""
    _skip_without_docker()
    import psycopg  # noqa: PLC0415

    def ready(port: int) -> bool:
        try:
            _open_postgres(port).close()
        except psycopg.OperationalError:
            return False
        return True

    with running_server(
        image="postgres:16-alpine",
        container_port=5432,
        env={"POSTGRES_PASSWORD": PASSWORD},
        is_ready=ready,
        startup_timeout=180,
    ) as server:
        yield server


@pytest.fixture(scope="session")
def mysql_server() -> Iterator[Server]:
    """Session-wide MySQL container."""
    _skip_without_docker()

    def ready(port: int) -> bool:
        try:
            _open_mysql(port).close()
        except Exception:  # noqa: BLE001 - any failure to connect means "not ready yet"
            return False
        return True

    with running_server(
        image="mysql:8.4",
        container_port=3306,
        env={"MYSQL_ROOT_PASSWORD": PASSWORD},
        is_ready=ready,
        startup_timeout=300,
    ) as server:
        yield server


@pytest.fixture(scope="session")
def oracle_server() -> Iterator[Server]:
    """Session-wide Oracle Free container (slow to start)."""
    _skip_without_docker()

    def ready(port: int) -> bool:
        try:
            _open_oracle(port).close()
        except Exception:  # noqa: BLE001 - any failure to connect means "not ready yet"
            return False
        return True

    with running_server(
        image="gvenzl/oracle-free:slim-faststart",
        container_port=1521,
        env={"ORACLE_PASSWORD": PASSWORD},
        is_ready=ready,
        startup_timeout=900,
    ) as server:
        yield server


@pytest.fixture(scope="session")
def tsql_server() -> Iterator[Server]:
    """Session-wide Babelfish for PostgreSQL container, which serves T-SQL over TDS."""
    _skip_without_docker()

    def ready(port: int) -> bool:
        try:
            _open_tsql(port).close()
        except Exception:  # noqa: BLE001 - any failure to connect means "not ready yet"
            return False
        return True

    with running_server(
        image="jonathanpotts/babelfishpg",
        container_port=1433,
        env={},
        is_ready=ready,
        startup_timeout=300,
    ) as server:
        yield server


@pytest.fixture(scope="session")
def db2_server() -> Iterator[Server]:
    """
    Session-wide Db2 Community container (privileged; creates its database at start).

    Db2 takes minutes to start. Set POLYQUACK_DIFF_DB2_PORT to use a container that is
    already running instead (database testdb, user db2inst1, password PASSWORD).
    """
    external = os.environ.get("POLYQUACK_DIFF_DB2_PORT")
    if external:
        yield Server(name="external", port=int(external))
        return
    _skip_without_docker()

    def ready(port: int) -> bool:
        try:
            _open_db2(port).close()
        except Exception:  # noqa: BLE001 - any failure to connect means "not ready yet"
            return False
        return True

    with running_server(
        image="icr.io/db2_community/db2",
        container_port=50000,
        env={
            "LICENSE": "accept",
            "DB2INSTANCE": "db2inst1",
            "DB2INST1_PASSWORD": PASSWORD,
            "DBNAME": "testdb",
            "BLU": "false",
            "ENABLE_ORACLE_COMPATIBILITY": "false",
            "UPDATEAVAIL": "NO",
            "TO_CREATE_SAMPLEDB": "false",
            "REPODB": "false",
            "IS_OSXFS": "false",
            "PERSISTENT_HOME": "false",
            "HADR_ENABLED": "false",
        },
        is_ready=ready,
        startup_timeout=1500,
        docker_args=["--privileged=true"],
    ) as server:
        yield server


@pytest.fixture
def native_conn(engine: str, request: pytest.FixtureRequest) -> Iterator[Any]:
    """Open a native connection to the engine under test, with autocommit on."""
    server: Server = request.getfixturevalue(f"{engine}_server")
    conn = OPENERS[engine](server.port)
    yield conn
    conn.close()
