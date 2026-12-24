"""Tests for scripts.bump_addon_version - strict X.Y.Z config.yaml version bump.

Fixtures mirror real Home Assistant add-on config.yaml shapes: a top-level
version with quoting and trailing comments, and a nested indented version
key under options: that must never be touched. Parsing is deliberately
stricter than the ha-addon-release skill: only exact X.Y.Z is accepted,
anything else exits 20 with the file untouched.
"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.bump_addon_version import (
    EXIT_UNPARSEABLE,
    EXIT_USAGE,
    bump_version,
    main,
    parse_strict_version,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class AddonFixtureMixin:
    def make_addon(self, config_content):
        root = tempfile.mkdtemp(prefix="bump-addon-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        addon = os.path.join(root, "obsidian")
        os.makedirs(addon)
        config_path = os.path.join(addon, "config.yaml")
        with open(config_path, "w", encoding="utf-8") as handle:
            handle.write(config_content)
        return addon, config_path

    def read(self, path):
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def run_main(self, args):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(args)
        return code, out.getvalue(), err.getvalue()


class StrictParseTests(unittest.TestCase):
    def test_accepts_exact_three_component_versions(self):
        # Given strict X.Y.Z strings
        # When parsed
        # Then the numeric components come back
        self.assertEqual(parse_strict_version("1.2.3"), (1, 2, 3))
        self.assertEqual(parse_strict_version("0.0.0"), (0, 0, 0))
        self.assertEqual(parse_strict_version("12.31.9"), (12, 31, 9))

    def test_rejects_every_lenient_form(self):
        # Given forms the skill's lenient parse_version would accept
        # When parsed strictly
        # Then all are rejected
        for text in ("0.2", "v1.2.3", "0.2.5-rc1", "1.2.3.4", "1", "", "abc", "1.2.x"):
            with self.subTest(text=text):
                self.assertIsNone(parse_strict_version(text))


class BumpLevelTests(unittest.TestCase):
    def test_patch_increments_patch(self):
        # Given 1.2.3 and a patch bump
        # When bumped
        # Then only the patch component moves
        self.assertEqual(bump_version((1, 2, 3), "patch"), "1.2.4")

    def test_minor_resets_patch(self):
        # Given 1.2.7 and a minor bump
        # When bumped
        # Then minor moves and patch resets to 0
        self.assertEqual(bump_version((1, 2, 7), "minor"), "1.3.0")

    def test_major_resets_minor_and_patch(self):
        # Given 1.2.7 and a major bump
        # When bumped
        # Then major moves and minor and patch reset to 0
        self.assertEqual(bump_version((1, 2, 7), "major"), "2.0.0")

    def test_patch_from_zero(self):
        # Given 0.0.0 and a patch bump
        # When bumped
        # Then the result is 0.0.1
        self.assertEqual(bump_version((0, 0, 0), "patch"), "0.0.1")


class QuotingAndCommentTests(AddonFixtureMixin, unittest.TestCase):
    def bump(self, config_line, level="patch"):
        content = f"name: Obsidian\n{config_line}\nurl: https://example.invalid\n"
        addon, config_path = self.make_addon(content)
        code, stdout, _ = self.run_main(["--addon", addon, "--bump", level])
        return code, stdout, self.read(config_path)

    def test_unquoted_version_bumped(self):
        # Given an unquoted top-level version
        # When patch-bumped
        # Then only the version digits change
        code, stdout, content = self.bump("version: 1.2.3")
        self.assertEqual(code, 0)
        self.assertEqual(stdout.strip(), "1.2.4")
        self.assertIn("version: 1.2.4\n", content)

    def test_single_quoted_version_preserves_quotes(self):
        # Given a single-quoted version
        # When patch-bumped
        # Then the quoting style survives
        code, _, content = self.bump("version: '1.2.3'")
        self.assertEqual(code, 0)
        self.assertIn("version: '1.2.4'\n", content)

    def test_double_quoted_version_preserves_quotes(self):
        # Given a double-quoted version
        # When patch-bumped
        # Then the quoting style survives
        code, _, content = self.bump('version: "1.2.3"')
        self.assertEqual(code, 0)
        self.assertIn('version: "1.2.4"\n', content)

    def test_trailing_comment_preserved(self):
        # Given a version with a trailing comment
        # When patch-bumped
        # Then the comment survives untouched
        code, _, content = self.bump("version: 1.2.3 # current release")
        self.assertEqual(code, 0)
        self.assertIn("version: 1.2.4 # current release\n", content)

    def test_quoted_version_with_comment_preserved(self):
        # Given a quoted version with extra spacing and a comment
        # When patch-bumped
        # Then quoting, spacing and comment all survive
        code, _, content = self.bump('version: "1.2.3"  # note')
        self.assertEqual(code, 0)
        self.assertIn('version: "1.2.4"  # note\n', content)

    def test_rest_of_file_untouched(self):
        # Given a realistic config with keys before and after the version
        content = (
            "name: Obsidian\n"
            "version: 1.2.3 # current release\n"
            "description: Keep this line\n"
            "url: https://example.invalid\n"
            "map:\n"
            "  - config:rw\n"
        )
        addon, config_path = self.make_addon(content)
        # When patch-bumped
        code, _, _ = self.run_main(["--addon", addon, "--bump", "patch"])
        # Then every other line is byte-identical
        self.assertEqual(code, 0)
        self.assertEqual(
            self.read(config_path),
            content.replace("version: 1.2.3", "version: 1.2.4"),
        )


class BumpLevelCliTests(AddonFixtureMixin, unittest.TestCase):
    def test_minor_resets_patch_via_cli(self):
        # Given config.yaml at 1.2.7
        addon, config_path = self.make_addon("version: 1.2.7\n")
        # When the CLI bumps minor
        code, stdout, _ = self.run_main(["--addon", addon, "--bump", "minor"])
        # Then the new version is 1.3.0 on stdout and in the file
        self.assertEqual(code, 0)
        self.assertEqual(stdout.strip(), "1.3.0")
        self.assertEqual(self.read(config_path), "version: 1.3.0\n")

    def test_major_resets_minor_and_patch_via_cli(self):
        # Given config.yaml at 1.2.7
        addon, config_path = self.make_addon("version: 1.2.7\n")
        # When the CLI bumps major
        code, stdout, _ = self.run_main(["--addon", addon, "--bump", "major"])
        # Then the new version is 2.0.0 on stdout and in the file
        self.assertEqual(code, 0)
        self.assertEqual(stdout.strip(), "2.0.0")
        self.assertEqual(self.read(config_path), "version: 2.0.0\n")

    def test_default_bump_level_is_patch(self):
        # Given config.yaml at 1.2.3 and no --bump flag
        addon, config_path = self.make_addon("version: 1.2.3\n")
        # When the CLI runs
        code, stdout, _ = self.run_main(["--addon", addon])
        # Then it bumps patch
        self.assertEqual(code, 0)
        self.assertEqual(stdout.strip(), "1.2.4")


class UnparseableTests(AddonFixtureMixin, unittest.TestCase):
    def test_unparseable_versions_exit_20_and_leave_file_untouched(self):
        # Given configs whose top-level version is not strict X.Y.Z
        cases = [
            "version: 0.2\n",
            "version: v1.2.3\n",
            "version: 0.2.5-rc1\n",
            "version: not-a-version\n",
            "version: 1.2.3.4\n",
            "name: Obsidian\ndescription: no version key here\n",
            "",
        ]
        for content in cases:
            with self.subTest(content=content):
                addon, config_path = self.make_addon(content)
                # When the CLI bumps patch
                code, stdout, stderr = self.run_main(["--addon", addon, "--bump", "patch"])
                # Then it exits 20, prints nothing on stdout and keeps the file
                self.assertEqual(code, EXIT_UNPARSEABLE)
                self.assertEqual(stdout, "")
                self.assertIn("version", stderr)
                self.assertEqual(self.read(config_path), content)

    def test_missing_config_exits_usage_error(self):
        # Given an add-on directory without config.yaml
        root = tempfile.mkdtemp(prefix="bump-addon-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        # When the CLI runs
        code, _, stderr = self.run_main(["--addon", root, "--bump", "patch"])
        # Then it exits 2 with an error
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("config.yaml", stderr)

    def test_missing_addon_dir_exits_usage_error(self):
        # Given a nonexistent add-on directory
        # When the CLI runs
        code, _, _ = self.run_main(["--addon", "/nonexistent/addon", "--bump", "patch"])
        # Then it exits 2
        self.assertEqual(code, EXIT_USAGE)


class NestedVersionTests(AddonFixtureMixin, unittest.TestCase):
    REALISTIC = (
        "name: Obsidian\n"
        "version: 1.2.3 # current release\n"
        "description: Keep me\n"
        "options:\n"
        "  version: 9.9.9\n"
        "  theme: dark\n"
    )

    def test_nested_indented_version_never_touched(self):
        # Given a top-level version and a nested indented version under options
        addon, config_path = self.make_addon(self.REALISTIC)
        # When patch-bumped
        code, stdout, _ = self.run_main(["--addon", addon, "--bump", "patch"])
        # Then only the column-0 version moves and the nested one survives
        self.assertEqual(code, 0)
        self.assertEqual(stdout.strip(), "1.2.4")
        content = self.read(config_path)
        self.assertIn("version: 1.2.4 # current release", content)
        self.assertIn("  version: 9.9.9\n", content)

    def test_only_nested_version_is_unparseable(self):
        # Given a config whose only version key is nested (indented)
        content = "name: Obsidian\noptions:\n  version: 9.9.9\n"
        addon, config_path = self.make_addon(content)
        # When patch-bumped
        code, stdout, _ = self.run_main(["--addon", addon, "--bump", "patch"])
        # Then it fails closed with the file untouched
        self.assertEqual(code, EXIT_UNPARSEABLE)
        self.assertEqual(stdout, "")
        self.assertEqual(self.read(config_path), content)

    def test_nested_version_before_top_level_is_ignored(self):
        # Given a nested version line appearing before the top-level one
        content = "options:\n  version: 9.9.9\nversion: 1.2.3\n"
        addon, config_path = self.make_addon(content)
        # When patch-bumped
        code, stdout, _ = self.run_main(["--addon", addon, "--bump", "patch"])
        # Then the top-level version is the one bumped
        self.assertEqual(code, 0)
        self.assertEqual(stdout.strip(), "1.2.4")
        content_after = self.read(config_path)
        self.assertIn("  version: 9.9.9\n", content_after)
        self.assertIn("version: 1.2.4\n", content_after)


class ModuleCliTests(AddonFixtureMixin, unittest.TestCase):
    def test_python_m_invocation_bumps_in_place(self):
        # Given config.yaml at 1.2.3
        addon, config_path = self.make_addon("version: 1.2.3\n")
        # When invoked as python -m scripts.bump_addon_version from the repo root
        proc = subprocess.run(
            [sys.executable, "-m", "scripts.bump_addon_version",
             "--addon", addon, "--bump", "minor"],
            cwd=REPO_ROOT, capture_output=True, text=True)
        # Then it exits 0, prints the new version and rewrites the file
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1.3.0")
        self.assertEqual(self.read(config_path), "version: 1.3.0\n")


if __name__ == "__main__":
    unittest.main()
