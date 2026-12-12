"""The pytest plugin a consumer loads: gate, docker fixtures, failure diagnostics.

Load it from the consumer's conftest with
`pytest_plugins = ("ha_addon_e2e.plugin",)`.
"""

import os
import subprocess

import pytest

from ha_addon_e2e.container import LAUNCHED


def pytest_collection_modifyitems(config, items):
    if os.environ.get("HA_ADDON_E2E") == "1":
        return
    skip = pytest.mark.skip(reason="Docker e2e suite: set HA_ADDON_E2E=1")
    for item in items:
        if "e2e" in item.path.parts:
            item.add_marker(skip)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.when in ("setup", "call") and report.failed:
        for container in LAUNCHED:
            try:
                tail = container.logs()[-20000:]
            except Exception as error:  # diagnostics must never mask the failure
                tail = f"logs unavailable: {error}"
            report.sections.append((f"docker logs {container.name}", tail))
    return report


@pytest.fixture(scope="session")
def docker():
    try:
        subprocess.run(["docker", "version"], capture_output=True, timeout=30,
                       check=True)
    except (subprocess.SubprocessError, OSError):
        if os.environ.get("HA_ADDON_E2E") == "1":
            pytest.fail("HA_ADDON_E2E=1 but the Docker daemon is not available")
        pytest.skip("Docker is not available")


@pytest.fixture(scope="session")
def e2e_network(docker):
    name = f"ha-addon-e2e-{os.getpid()}"
    subprocess.run(["docker", "network", "create", name],
                   capture_output=True, text=True, timeout=60, check=True)
    yield name
    subprocess.run(["docker", "network", "rm", name],
                   capture_output=True, text=True, timeout=60)
