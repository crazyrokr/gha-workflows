"""Tests for the mysql handle's query building (hermetic, no daemon)."""

import subprocess

import pytest

import ha_addon_e2e.mysql as mysql_module
from ha_addon_e2e.mysql import MysqlServer


def _sql(cmd):
    return cmd[cmd.index("-e") + 1]


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="7\n", stderr="")

    monkeypatch.setattr(mysql_module.subprocess, "run", fake_run)
    return calls


def test_count_named_tables_sql_is_schema_scoped(recorded):
    # Given a fake docker exec recording the SQL
    # When count_named_tables("s", ["posts", "users"]) runs
    # Then the SQL filters on table_schema = 's' AND table_name IN ('posts', 'users')
    assert MysqlServer("db").count_named_tables("s", ["posts", "users"]) == 7
    sql = _sql(recorded[-1])
    assert "table_schema = 's'" in sql
    assert "table_name IN ('posts', 'users')" in sql


def test_count_tables_sql_is_schema_scoped(recorded):
    # Given a fake docker exec recording the SQL
    # When count_tables("s") runs
    # Then the SQL counts only inside that schema, so another test's schema
    # can never inflate the result
    assert MysqlServer("db").count_tables("s") == 7
    sql = _sql(recorded[-1])
    assert "table_schema = 's'" in sql
    assert "table_name" not in sql


def test_queries_run_as_root_over_tcp(recorded):
    # Given the add-on reaches mysql over TCP, never through the unix socket
    # When any MysqlServer query runs
    # Then the docker exec carries the loopback host, the root credentials
    # and -N, so the count parses as a bare number
    MysqlServer("db").count_tables("s")
    cmd = recorded[-1]
    assert cmd[:4] == ["docker", "exec", "db", "mysql"]
    assert "-h127.0.0.1" in cmd
    assert "-uroot" in cmd
    assert f"-p{mysql_module.MYSQL_ROOT_PASSWORD}" in cmd
    assert "-N" in cmd
