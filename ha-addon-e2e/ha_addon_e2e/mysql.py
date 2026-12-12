"""A mysql server the add-on under test can be pointed at.

Load this module as a plugin (`pytest_plugins = ("ha_addon_e2e.mysql",)`) to
get the session-scoped `mysql` fixture; it needs the plugin module's
`e2e_network` fixture alongside it.
"""

import os
import subprocess
import time

import pytest

MYSQL_ROOT_PASSWORD = "e2e-root"


class MysqlServer:
    """Handle on the session mysql container; queries run via docker exec."""

    def __init__(self, name):
        self.name = name
        self.host = name

    def _mysql(self, sql):
        result = subprocess.run(
            ["docker", "exec", self.name, "mysql", "-h127.0.0.1", "-uroot",
             f"-p{MYSQL_ROOT_PASSWORD}", "-N", "-e", sql],
            capture_output=True, text=True, timeout=60, check=True,
        )
        return result.stdout

    def create_database(self, name):
        self._mysql(f"CREATE DATABASE {name}")

    def count_tables(self, schema):
        return int(self._mysql(
            "SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema = '{schema}'"
        ).strip())

    def count_named_tables(self, schema, names):
        quoted = ", ".join(f"'{name}'" for name in names)
        return int(self._mysql(
            "SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema = '{schema}' AND table_name IN ({quoted})"
        ).strip())

    def logs(self):
        result = subprocess.run(
            ["docker", "logs", self.name], capture_output=True, text=True,
            timeout=60,
        )
        return result.stdout + result.stderr


@pytest.fixture(scope="session")
def mysql(docker, e2e_network):
    name = f"ha-addon-e2e-mysql-{os.getpid()}"
    # Explicit pull (timeout=300, one retry): anonymous Docker Hub pulls can
    # hit rate limits, and an implicit pull inside `docker run` would fall
    # under the routine 60 s cap.
    for attempt in (1, 2):
        pull = subprocess.run(["docker", "pull", "mysql:8.4"],
                              capture_output=True, text=True, timeout=300)
        if pull.returncode == 0:
            break
        if attempt == 2:
            pytest.fail(f"could not pull mysql:8.4: {pull.stderr[-2000:]}")
    subprocess.run(
        ["docker", "run", "-d", "--name", name, "--network", e2e_network,
         "-e", f"MYSQL_ROOT_PASSWORD={MYSQL_ROOT_PASSWORD}", "mysql:8.4"],
        capture_output=True, text=True, timeout=120, check=True,
    )
    try:
        # TCP ping only: the image's temporary --skip-networking init server
        # answers a socket ping before the real server restarts.
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            ping = subprocess.run(
                ["docker", "exec", name, "mysqladmin", "ping", "-h127.0.0.1",
                 "-uroot", f"-p{MYSQL_ROOT_PASSWORD}"],
                capture_output=True, text=True, timeout=60,
            )
            if ping.returncode == 0:
                break
            time.sleep(2)
        else:
            pytest.fail(f"mysql did not become ready:\n"
                        f"{MysqlServer(name).logs()[-4000:]}")
        yield MysqlServer(name)
    finally:
        subprocess.run(["docker", "rm", "-f", name],
                       capture_output=True, text=True, timeout=60)
