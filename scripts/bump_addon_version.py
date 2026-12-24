"""bump_addon_version - strict X.Y.Z version bump of an add-on's config.yaml.

Rewrites the top-level ``version:`` key of ``<addon>/config.yaml`` in place,
preserving quoting and trailing comments. The substitution is vendored from
the ha-addon-release skill's ``edit_config_version`` and runs standalone.

Parsing is deliberately stricter than the skill's lenient ``parse_version``:
the current version must match ``X.Y.Z`` exactly (three dotted numeric
components, no ``v`` prefix, no ``-suffix``); anything else fails closed so
CI never publishes a version it cannot name precisely.

    python -m scripts.bump_addon_version --addon <dir> --bump patch|minor|major

Exit 0 with the new version on stdout; exit 20 when the current version is
missing or not strict X.Y.Z (file untouched); exit 2 on usage or I/O errors.
"""

import argparse
import os
import re
import sys

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_UNPARSEABLE = 20

BUMP_LEVELS = ("patch", "minor", "major")
DEFAULT_BUMP = "patch"

_STRICT_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# Same substitution as the skill's edit_config_version: only a version: key
# at column 0 matches (nested indented keys under options: are never touched),
# quoting and trailing comment are preserved, first match only.
_TOP_LEVEL_VERSION_RE = re.compile(r'(?m)^(version:\s*)(["\']?)([^"\'\s#]+)\2(\s*(?:#.*)?)$')


class UnparseableVersion(ValueError):
    """The current config version is missing or not a strict X.Y.Z version."""


def parse_strict_version(text):
    """Exact X.Y.Z as a (major, minor, patch) int tuple; None otherwise."""
    m = _STRICT_VERSION_RE.fullmatch(str(text).strip())
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def bump_version(parts, level):
    """Next version string for strict components and a bump level."""
    major, minor, patch = parts
    if level == "major":
        return f"{major + 1}.0.0"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def find_current_version(content):
    """Value of the first top-level version: key, or None when absent."""
    m = _TOP_LEVEL_VERSION_RE.search(content)
    return m.group(3) if m else None


def apply_version(content, new_version):
    """Replace the top-level version value, keeping quoting and comment."""
    def repl(m):
        head, quote, _value, tail = (
            m.group(1), m.group(2) or "", m.group(3), m.group(4) or "")
        return f"{head}{quote}{new_version}{quote}{tail}"

    return _TOP_LEVEL_VERSION_RE.sub(repl, content, count=1)


def compute_bump(content, level):
    """Return (new_content, new_version); raise UnparseableVersion otherwise."""
    current = find_current_version(content)
    parts = parse_strict_version(current) if current is not None else None
    if parts is None:
        if current is None:
            raise UnparseableVersion("no top-level version: key found in config.yaml")
        raise UnparseableVersion(
            f"current version {current!r} is not a strict X.Y.Z version")
    new_version = bump_version(parts, level)
    return apply_version(content, new_version), new_version


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m scripts.bump_addon_version",
        description="Bump the strict X.Y.Z version in an add-on's config.yaml.")
    parser.add_argument("--addon", required=True,
                        help="add-on directory containing config.yaml")
    parser.add_argument("--bump", choices=BUMP_LEVELS, default=DEFAULT_BUMP,
                        help=f"bump level (default: {DEFAULT_BUMP})")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    config_path = os.path.join(args.addon, "config.yaml")
    try:
        with open(config_path, encoding="utf-8") as handle:
            content = handle.read()
    except OSError as exc:
        print(f"error: cannot read {config_path}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        new_content, new_version = compute_bump(content, args.bump)
    except UnparseableVersion as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_UNPARSEABLE
    try:
        with open(config_path, "w", encoding="utf-8") as handle:
            handle.write(new_content)
    except OSError as exc:
        print(f"error: cannot write {config_path}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(new_version)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
