"""The README's adoption instructions are an API, so they are tested as one.

A consumer copies the plugin-loading snippet out of README.md and puts it in
the conftest the README names. This builds exactly that consumer and runs the
suite the way the README promises it runs, so a README edit that points at a
conftest pytest will not load fails here instead of in the consumer's CI.
"""

import re
from pathlib import Path

pytest_plugins = ["pytester"]

README = Path(__file__).resolve().parent.parent.parent / "README.md"

# The conftest README.md tells a consumer to put the snippet in. Keep this in
# step with the prose: test_readme_snippet_is_a_plugin_declaration guards the
# snippet, this constant guards where it goes.
DOCUMENTED_CONFTEST = "conftest.py"


def _mini_consumer(pytester):
    snippet = re.search(
        r"```python\n(.*?)```", README.read_text(encoding="utf-8"), re.DOTALL
    ).group(1)
    assert "pytest_plugins" in snippet, "README must document plugin loading"
    pytester.makefile(
        ".py",
        **{
            "tests/test_hermetic": "def test_hermetic():\n    assert True\n",
            "tests/e2e/test_boot": "def test_boot():\n    assert True\n",
        },
    )
    documented = pytester.path / DOCUMENTED_CONFTEST
    documented.parent.mkdir(parents=True, exist_ok=True)
    documented.write_text(snippet, encoding="utf-8")


def test_documented_layout_survives_a_full_suite_run(pytester, monkeypatch):
    # Given a consumer that followed the README's plugin instructions
    # When they run the whole suite the way the README promises it stays
    # hermetic
    # Then pytest collects everything and skips only the e2e item — a
    # conftest pytest refuses to load would error the run instead
    monkeypatch.delenv("HA_ADDON_E2E", raising=False)
    _mini_consumer(pytester)
    result = pytester.runpytest("tests", "-q")
    result.assert_outcomes(passed=1, skipped=1, errors=0)


def test_documented_layout_runs_e2e_when_gated(pytester, monkeypatch):
    # Given the same consumer with HA_ADDON_E2E set
    # When they run the whole suite
    # Then the e2e item runs instead of being skipped
    monkeypatch.setenv("HA_ADDON_E2E", "1")
    _mini_consumer(pytester)
    result = pytester.runpytest("tests", "-q")
    result.assert_outcomes(passed=2, skipped=0, errors=0)
