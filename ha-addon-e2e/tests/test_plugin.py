"""Tests for the pytest plugin: the e2e gate, the docker fixture, the log dump.

Hermetic: the gate is exercised against stub items and the docker fixture
against a mini pytest session with the docker CLI removed from PATH, so no
test here needs a daemon.
"""

from pathlib import PurePath

import pytest

from ha_addon_e2e import container
from ha_addon_e2e import plugin

pytest_plugins = ["pytester"]


class _StubItem:
    def __init__(self, path):
        self.path = PurePath(path)
        self.marks = []

    def add_marker(self, marker):
        self.marks.append(marker)


class _StubContainer:
    def __init__(self, name, logs):
        self.name = name
        self._logs = logs

    def logs(self):
        return self._logs


class _UnreadableContainer:
    name = "ha-addon-e2e-unreadable"

    def logs(self):
        raise RuntimeError("docker daemon is gone")


@pytest.fixture(autouse=True)
def _fresh_launch_registry():
    container.LAUNCHED.clear()
    yield
    container.LAUNCHED.clear()


@pytest.fixture
def items():
    return [_StubItem("/repo/tests/e2e/test_boot.py"),
            _StubItem("/repo/tests/test_options.py")]


@pytest.fixture
def mini_session(pytester):
    pytester.makeconftest('pytest_plugins = ("ha_addon_e2e.plugin",)')
    pytester.makepyfile(
        """
        def test_needs_docker(docker):
            assert True
        """
    )


def test_gate_skips_only_e2e_items_without_env(monkeypatch, items):
    # Given items under .../tests/e2e/ and .../tests/ (hermetic)
    # When the gate runs with HA_ADDON_E2E unset
    # Then only the e2e item carries the skip mark
    monkeypatch.delenv("HA_ADDON_E2E", raising=False)
    plugin.pytest_collection_modifyitems(config=None, items=items)
    assert len(items[0].marks) == 1, "the e2e item must be skipped"
    assert items[1].marks == [], "a hermetic item must never be touched"


def test_gate_releases_e2e_items_with_env(monkeypatch, items):
    # Given the same items and HA_ADDON_E2E=1
    # When the gate runs
    # Then no item is marked
    monkeypatch.setenv("HA_ADDON_E2E", "1")
    plugin.pytest_collection_modifyitems(config=None, items=items)
    assert [item.marks for item in items] == [[], []]


def test_gate_does_not_skip_the_package_own_tests(monkeypatch):
    # Given an item in this package's own test directory, whose path
    # contains "ha-addon-e2e" but no directory named exactly "e2e"
    # When the gate runs with HA_ADDON_E2E unset
    # Then the item is not marked — the gate matches a directory named
    # "e2e", not any path mentioning e2e
    monkeypatch.delenv("HA_ADDON_E2E", raising=False)
    item = _StubItem("/repo/gha-workflows/ha-addon-e2e/tests/test_container.py")
    plugin.pytest_collection_modifyitems(config=None, items=[item])
    assert item.marks == []


def test_docker_fixture_fails_loudly_with_gate_on(pytester, monkeypatch, mini_session):
    # Given a mini test session requesting the docker fixture, gate on,
    # and PATH cleared so the docker CLI is absent
    # When the session runs
    # Then the session is red (the fixture errors, never skips) — a gated
    # run without a daemon must not look green
    monkeypatch.setenv("HA_ADDON_E2E", "1")
    monkeypatch.setenv("PATH", "")
    result = pytester.runpytest("-q")
    result.assert_outcomes(errors=1, skipped=0)
    result.stdout.fnmatch_lines(["*Docker daemon is not available*"])


def test_docker_fixture_skips_without_gate(pytester, monkeypatch, mini_session):
    # Given the same session with the gate off
    # When it runs
    # Then the test is skipped
    monkeypatch.delenv("HA_ADDON_E2E", raising=False)
    monkeypatch.setenv("PATH", "")
    result = pytester.runpytest("-q")
    result.assert_outcomes(skipped=1)


def test_failure_hook_appends_container_logs(pytester):
    # Given a launched container whose logs explain why a test failed
    # When the failing test's report is built
    # Then the container log tail is attached to the report
    pytester.makeconftest('pytest_plugins = ("ha_addon_e2e.plugin",)')
    pytester.makepyfile(
        """
        def test_boom():
            raise RuntimeError("boom")
        """
    )
    container.LAUNCHED.append(
        _StubContainer("ha-addon-e2e-cafe", "Ghost exited: port already in use"))
    result = pytester.runpytest("-q")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Ghost exited: port already in use*"])


def test_failure_hook_survives_unreadable_logs(pytester):
    # Given a launched container whose logs can no longer be read
    # When the failing test's report is built
    # Then the original failure still surfaces, with the log error noted
    pytester.makeconftest('pytest_plugins = ("ha_addon_e2e.plugin",)')
    pytester.makepyfile(
        """
        def test_boom():
            raise RuntimeError("boom")
        """
    )
    container.LAUNCHED.append(_UnreadableContainer())
    result = pytester.runpytest("-q")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*RuntimeError: boom*"])
    result.stdout.fnmatch_lines(["*logs unavailable*"])
