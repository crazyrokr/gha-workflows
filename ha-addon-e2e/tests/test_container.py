"""Failure-path tests for the container lifecycle (hermetic, no daemon).

The harness promises that every docker resource and temp directory a launch
creates is removed on teardown — including when the container constructor
fails halfway (companion up, add-on start or inspect failed). These tests
fake the docker CLI to force that halfway failure and assert nothing leaks.
"""

import subprocess
import time
from importlib import import_module

import pytest

# The launch module and its launch() function share a name, so the modules are
# resolved through importlib to keep the monkeypatch targets unambiguous.
container = import_module("ha_addon_e2e.container")
launch_module = import_module("ha_addon_e2e.launch")

AddonContainer = container.AddonContainer
LAUNCHED = container.LAUNCHED
launch = launch_module.launch

COMPANION_PREFIX = "ha-addon-e2e-sup-"


@pytest.fixture(autouse=True)
def _fresh_launch_registry():
    LAUNCHED.clear()
    yield
    LAUNCHED.clear()


def _fake_docker(calls, fail_on_addon_run):
    def fake_run(cmd, *args, **kwargs):
        cmd = list(cmd)
        calls.append(cmd)
        name = cmd[cmd.index("--name") + 1] if "--name" in cmd else ""
        if cmd[:3] == ["docker", "run", "-d"] and fail_on_addon_run(name):
            raise subprocess.CalledProcessError(1, cmd, stderr="boom")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="172.99.99.99\n",
                                               stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run


def _name(cmd):
    return cmd[cmd.index("--name") + 1] if "--name" in cmd else ""


def _addon_run(calls):
    runs = [c for c in calls
            if c[:3] == ["docker", "run", "-d"]
            and not _name(c).startswith(COMPANION_PREFIX)]
    assert len(runs) == 1, f"expected exactly one add-on run; calls: {calls}"
    return runs[0]


def _port_args(cmd):
    return [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "-p"]


def test_container_ctor_failure_removes_companion(monkeypatch, tmp_path):
    # Given a docker CLI whose add-on `docker run` fails after the
    # fake-supervisor companion started
    # When AddonContainer is constructed
    # Then the companion is force-removed and the error propagates
    calls = []
    monkeypatch.setattr(
        subprocess, "run",
        _fake_docker(calls, lambda name: not name.startswith(COMPANION_PREFIX)))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    with pytest.raises(subprocess.CalledProcessError):
        AddonContainer("img", "net", tmp_path, tmp_path / "vol", {},
                       ports=(2368, 2369))
    removals = [c for c in calls if c[:3] == ["docker", "rm", "-f"]]
    assert any(c[3].startswith(COMPANION_PREFIX) for c in removals), \
        f"companion was not removed; calls: {calls}"


def test_launch_registers_cleanup_before_construction(monkeypatch, tmp_path):
    # Given a container factory that fails during construction
    # When launch() is called
    # Then it raises, and the finalizer registered before construction
    # removes the temp directories launch created
    calls = []
    finalizers = []
    created = []

    def fake_mkdtemp():
        directory = tmp_path / f"dir{len(created)}"
        directory.mkdir()
        created.append(directory)
        return directory

    def broken_container(*args, **kwargs):
        raise RuntimeError("constructor failed")

    monkeypatch.setattr(subprocess, "run",
                        _fake_docker(calls, lambda name: False))
    monkeypatch.setattr(launch_module.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(launch_module, "AddonContainer", broken_container)
    with pytest.raises(RuntimeError):
        launch("img", "net", {}, addfinalizer=finalizers.append,
               ports=(2368, 2369))
    assert finalizers, "cleanup must be registered before the container is built"
    for finalizer in finalizers:
        finalizer()
    assert not any(directory.exists() for directory in created), \
        "launch leaked its temp directories"


def test_launch_publishes_requested_ports_loopback(monkeypatch, tmp_path):
    # Given a fake docker CLI recording the run command
    # When launch() starts a container with ports=(2368, 2369)
    # Then each port is published on 127.0.0.1 only
    calls = []
    monkeypatch.setattr(subprocess, "run",
                        _fake_docker(calls, lambda name: False))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    launch("img", "net", {}, addfinalizer=lambda finalizer: None,
           ports=(2368, 2369), data_dir=tmp_path, volume=tmp_path / "vol",
           wait=False)
    addon_run = _addon_run(calls)
    assert "-p" in addon_run and all(
        arg.startswith("127.0.0.1::") for arg in _port_args(addon_run))
    assert {arg.split("::")[1] for arg in _port_args(addon_run)} == {"2368", "2369"}


def test_created_dirs_are_world_traversable(monkeypatch, tmp_path):
    # Given launch() creates its own data and volume dirs
    # When the container is constructed
    # Then both dirs have mode 0o755 (survives the container's chown of
    # /config to uid 1000 on hosts whose uid differs, e.g. CI runner 1001)
    created = []

    def fake_mkdtemp():
        directory = tmp_path / f"dir{len(created)}"
        directory.mkdir()
        created.append(directory)
        return directory

    monkeypatch.setattr(launch_module.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(subprocess, "run",
                        _fake_docker([], lambda name: False))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    launch("img", "net", {}, addfinalizer=lambda finalizer: None,
           ports=(2368,), wait=False)
    assert len(created) == 2, "launch must create a data dir and a volume dir"
    for created_dir in created:
        assert created_dir.stat().st_mode & 0o777 == 0o755


def test_container_requires_a_port_to_publish(monkeypatch, tmp_path):
    # Given a caller that asks for no published ports at all
    # When AddonContainer is constructed
    # Then it fails before starting anything, because wait_ready would
    # otherwise have no port to poll
    calls = []
    monkeypatch.setattr(subprocess, "run",
                        _fake_docker(calls, lambda name: False))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    with pytest.raises(ValueError):
        AddonContainer("img", "net", tmp_path, tmp_path / "vol", {}, ports=())
    assert calls == [], "no container may start without a published port"


def test_launch_requires_explicit_options(monkeypatch, tmp_path):
    # Given a caller that has no add-on options to pass
    # When launch() is called with options=None
    # Then it fails loudly instead of writing a "null" options file the
    # fake supervisor would serve as the literal string "null"
    monkeypatch.setattr(subprocess, "run",
                        _fake_docker([], lambda name: False))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    with pytest.raises(TypeError):
        launch("img", "net", None, addfinalizer=lambda finalizer: None,
               ports=(2368,), data_dir=tmp_path, volume=tmp_path / "vol",
               wait=False)
