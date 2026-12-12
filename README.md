# gha-workflows

Reusable GitHub Actions workflows, and the tools that ship with them.

## ha-app-e2e

`ha-app-e2e/` is a Python package: a Docker end-to-end harness for Home
Assistant app repositories. It boots the built app image under its real
s6 init next to a fake Supervisor that serves the app options, and owns the
invariants every app repo would otherwise re-implement on its own:

- every container, network and temp directory a launch creates is removed on
  teardown, including when the container constructor fails halfway;
- host directories a container wrote into as root are reclaimed before removal,
  and every directory the harness creates for a mount stays world-traversable;
- requested ports are published on `127.0.0.1` only, never on all interfaces;
- a gated run without a Docker daemon is an error, never a silent green.

The container and launch modules need nothing outside the standard library;
the plugin modules need pytest, 7.2 or newer, for the hook wrapper the failure
dump uses.

### Adopting the package

Pin it in your test requirements, by tag:

```
ha-app-e2e @ git+https://github.com/crazyrokr/gha-workflows.git@ha-app-e2e-v0.1.0#subdirectory=ha-app-e2e
```

Declare the plugin modules in your repository's top-level `conftest.py` — the
file at the root, next to `tests/`. pytest refuses `pytest_plugins` in a nested
conftest, so putting this in `tests/e2e/conftest.py` would break the plain
`pytest tests` run below:

```python
pytest_plugins = ("ha_app_e2e.plugin", "ha_app_e2e.mysql")
```

`ha_app_e2e.plugin` provides the `docker` and `e2e_network` fixtures, the
`HA_APP_E2E` gate and the failure log dump; `ha_app_e2e.mysql` adds the
session `mysql` fixture and the `MysqlServer` query helpers. Everything
app-specific — building the image, the option defaults, the log-format
parsers — stays in your repo: `ha_app_e2e.launch` takes the ports your app
listens on and the options mapping you built.

The suite is skipped unless `HA_APP_E2E=1`, so a plain `pytest tests` run
stays hermetic; with the gate on, a missing daemon fails the run instead of
looking green.

### Running it in CI

`.github/workflows/ha-app-e2e.yaml` is a reusable workflow that runs the gated
suite for any app repository:

```yaml
jobs:
  e2e:
    uses: crazyrokr/gha-workflows/.github/workflows/ha-app-e2e.yaml@<40-char-commit-sha>
    permissions:
      contents: read
```

All inputs are optional: `e2e_dir` (default `tests/e2e`), `requirements`
(default `tests/requirements.txt`) and `python_version` (default `3.13`). A
repository without an `e2e_dir` no-ops instead of failing, so one call site can
serve every app repo.

Pin the call to a full commit SHA rather than a tag or branch: the workflow runs
with your repository's permissions, and a SHA is what makes that call
un-spoofable.

### The package's own tests

`.github/workflows/ha-app-e2e-tests.yaml` runs `ha-app-e2e/tests` on every
push and pull request touching `ha-app-e2e/**`. They are hermetic — a fake
docker CLI, no daemon needed:

```
pip install -e ha-app-e2e pytest
python -m pytest ha-app-e2e/tests -v
```
