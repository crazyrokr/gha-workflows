"""Parity between scripts.bump_addon_version and the ha-addon-release skill.

Both scripts must compute the same new version for every well-formed X.Y.Z
fixture and bump level. The skill's bump runs with --replay (computes the
edits, writes nothing) and an explicit --bump (no upstream --target-* inputs
needed); its resume detection shells out to git, so fixtures live in a
throwaway git repo. Divergence is expected only on malformed inputs: the
skill parses leniently, the CI script fails closed with exit 20.

Point HA_ADDON_RELEASE_SKILL at the skill directory to enable; the tests
skip cleanly when the variable is unset or the path does not exist.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SKILL_DIR = os.environ.get("HA_ADDON_RELEASE_SKILL", "")
SKILL_BUMP = os.path.join(SKILL_DIR, "scripts", "bump") if SKILL_DIR else ""

requires_skill = unittest.skipIf(
    not os.path.isfile(SKILL_BUMP),
    "ha-addon-release skill not found (set HA_ADDON_RELEASE_SKILL)")

WELL_FORMED = ["0.0.0", "0.2.5", "1.0.0", "12.31.9"]
MALFORMED = ["0.2", "v1.2.3", "0.2.5-rc1"]
LEVELS = ["patch", "minor", "major"]


def run_git(repo, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


class SkillParityMixin:
    def make_repo(self, version):
        root = tempfile.mkdtemp(prefix="bump-parity-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        addon = os.path.join(root, "obsidian")
        os.makedirs(addon)
        self.write_config(addon, version)
        run_git(root, "init", "-q", "-b", "main")
        run_git(root, "add", "-A")
        run_git(root, "-c", "user.name=bump-parity",
                "-c", "user.email=bump-parity@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture")
        return root, addon

    def write_config(self, addon, version):
        with open(os.path.join(addon, "config.yaml"), "w", encoding="utf-8") as handle:
            handle.write(f"name: Obsidian\nversion: {version}\n")

    def read_config(self, addon):
        with open(os.path.join(addon, "config.yaml"), encoding="utf-8") as handle:
            return handle.read()

    def run_skill(self, root, addon, level):
        return subprocess.run(
            [sys.executable, SKILL_BUMP, "--repo", root, "--addon", addon,
             "--bump", level, "--replay"],
            capture_output=True, text=True)

    def run_ci(self, addon, level):
        return subprocess.run(
            [sys.executable, "-m", "scripts.bump_addon_version",
             "--addon", addon, "--bump", level],
            cwd=REPO_ROOT, capture_output=True, text=True)


@requires_skill
class VersionParityTests(SkillParityMixin, unittest.TestCase):
    def test_new_versions_match_for_well_formed_fixtures(self):
        # Given well-formed X.Y.Z fixtures committed in a temp git repo
        for version in WELL_FORMED:
            root, addon = self.make_repo(version)
            for level in LEVELS:
                with self.subTest(version=version, level=level):
                    self.write_config(addon, version)
                    # When both scripts compute the new version
                    skill = self.run_skill(root, addon, level)
                    self.assertEqual(skill.returncode, 0, skill.stdout + skill.stderr)
                    skill_version = json.loads(skill.stdout)["data"]["new_version"]
                    ci = self.run_ci(addon, level)
                    self.assertEqual(ci.returncode, 0, ci.stdout + ci.stderr)
                    # Then they agree
                    self.assertEqual(ci.stdout.strip(), skill_version)


@requires_skill
class MalformedDivergenceTests(SkillParityMixin, unittest.TestCase):
    def test_ci_fails_closed_where_the_skill_is_lenient(self):
        # Given malformed versions the skill's parse_version accepts
        for version in MALFORMED:
            root, addon = self.make_repo(version)
            for level in LEVELS:
                with self.subTest(version=version, level=level):
                    before = self.read_config(addon)
                    # When both scripts run on the same fixture
                    skill = self.run_skill(root, addon, level)
                    ci = self.run_ci(addon, level)
                    # Then the skill succeeds and the CI script fails closed
                    self.assertEqual(skill.returncode, 0, skill.stdout + skill.stderr)
                    self.assertIn("new_version", json.loads(skill.stdout)["data"])
                    self.assertEqual(ci.returncode, 20)
                    self.assertEqual(self.read_config(addon), before)


if __name__ == "__main__":
    unittest.main()
