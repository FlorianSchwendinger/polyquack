"""Start real database servers in Docker for differential tests.

Containers publish a random local port, are polled until they accept a
connection, and are removed when the context exits. Docker honours the
standard DOCKER_HOST environment variable.
"""

import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

DOCKER_TIMEOUT_SECONDS = 600


@dataclass(frozen=True, slots=True)
class Server:
    """A running container and the local port that maps to its database port."""

    name: str
    port: int


def docker_available() -> bool:
    """Return True if the Docker daemon answers."""
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _published_port(container: str, container_port: int) -> int:
    result = subprocess.run(
        ["docker", "port", container, f"{container_port}/tcp"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    # Output looks like "127.0.0.1:49153" (possibly one line per address).
    first = result.stdout.strip().splitlines()[0]
    return int(first.rsplit(":", 1)[1])


@contextmanager
def running_server(
    image: str,
    container_port: int,
    env: dict[str, str],
    is_ready: Callable[[int], bool],
    startup_timeout: float,
    args: list[str] | None = None,
    docker_args: list[str] | None = None,
) -> Iterator[Server]:
    """Run a database container and wait until it accepts connections.

    Args:
        image: Docker image reference.
        container_port: Port the database listens on inside the container.
        env: Environment variables for the container.
        is_ready: Returns True once a connection to the given local port succeeds.
        startup_timeout: Seconds to wait before giving up.
        args: Extra arguments placed after the image name.
        docker_args: Extra `docker run` options placed before the image name.

    Yields:
        The running Server.

    Raises:
        TimeoutError: If the server does not become ready in time.
    """
    name = f"devsql-diff-{uuid.uuid4().hex[:8]}"
    command = ["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1::{container_port}"]
    for key, value in env.items():
        command += ["-e", f"{key}={value}"]
    command += docker_args or []
    command.append(image)
    command += args or []
    subprocess.run(
        command, capture_output=True, text=True, timeout=DOCKER_TIMEOUT_SECONDS, check=True
    )
    try:
        port = _published_port(name, container_port)
        deadline = time.monotonic() + startup_timeout
        while not is_ready(port):
            if time.monotonic() > deadline:
                raise TimeoutError(f"{image} not ready after {startup_timeout} seconds")
            time.sleep(2)
        yield Server(name=name, port=port)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False, timeout=120)
