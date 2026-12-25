"""release_gate - decision gate for the Renovate-triggered auto-release workflow.

Reads a JSON dump of all open PRs (``gh pr list --json ...`` plus per-PR
``files`` and ``diff``) and decides whether enough eligible, green Renovate
PRs are open to release, or whether a merged-but-untagged version must be
finished. Pure decision function ``decide`` plus an argparse CLI:

    python -m scripts.release_gate --pr-list prs.json --regex <re> \
        --min-count 2 --addon obsidian --base-branch main \
        --current-version 1.0.1 --tag-exists false

Exit 0 with one JSON decision object on stdout; exit 2 on invalid input.
Every rule fails closed.
"""

import argparse
import json
import re
import sys

UPDATE_TYPES = ("digest", "patch", "minor", "major")
DEFAULT_ALLOWED_UPDATE_TYPES = ("digest", "patch", "minor")
DEFAULT_AUTHOR = "renovate[bot]"
GREEN_CHECKRUN_CONCLUSIONS = ("SUCCESS", "NEUTRAL", "SKIPPED")

_VERSION_RE = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?")
_VERSION_PREFIX_RE = re.compile(r"v?\d+(?:\.\d+){0,2}")
_IMAGE_REF_RE = re.compile(r"([^\s@:]+(?:/[^\s@:]+)*)(?::([^\s@:]+))?(?:@(sha256:[0-9a-f]+))?")
_DIFF_GIT_RE = re.compile(r"^diff --git a/(.*?) b/(.*)$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_SEPARATOR_CELL_RE = re.compile(r":?-{3,}:?")
_DOCKERFILE_FROM_RE = re.compile(r"(?i)^\s*FROM\s+(?:--\S+\s+)*(\S+)")
_BUILD_YAML_VALUE_RE = re.compile(r"^\s*[\w-]+:\s*[\"']?([^\"'\s]+)[\"']?\s*$")
_CONFIG_IMAGE_RE = re.compile(r"^\s*image:\s*[\"']?([^\"'\s]+)[\"']?\s*$")
_JSON_STRING_RE = re.compile(r'"([^"]+)"')
_LOCK_ENTRY_RE = re.compile(r'^\s*"([^"]+)"\s*:\s*"(sha256:[0-9a-f]+)"\s*,?\s*$')
LOCK_FILE_PATH = ".github/docker-lock.json"


def parse_version(text):
    """Numeric prefix of a version as a 3-tuple; None when unparseable.

    Mirrors the ha-addon-release skill's parse_version: optional leading
    'v', 1-3 dotted numeric components (missing ones 0), '-suffix' ignored.
    """
    if text is None:
        return None
    m = _VERSION_RE.fullmatch(str(text).strip())
    if not m:
        return None
    return tuple(int(x) if x else 0 for x in m.groups())


def version_suffix(tag):
    """The non-numeric remainder of a tag after its numeric prefix."""
    text = str(tag).strip()
    m = _VERSION_PREFIX_RE.match(text)
    return text[m.end():] if m else None


def parse_image_ref(ref):
    """Split 'registry/repo:tag@sha256:...' into (repo, tag, digest)."""
    m = _IMAGE_REF_RE.fullmatch(str(ref).strip())
    if not m:
        return None, None, None
    return m.group(1), m.group(2), m.group(3)


def looks_like_image_ref(ref, strong_context=False):
    """True for image references.

    In strong contexts (Dockerfile FROM lines, image:/build_from values) the
    token is an image ref by position, so single-segment Docker Hub official
    names (python:3.12) qualify when tagged or digested. Elsewhere the
    registry host must be explicit (dotted first segment)."""
    repo, tag, digest = parse_image_ref(ref)
    if not repo or not (tag or digest):
        return False
    if "/" not in repo:
        return strong_context
    first = repo.split("/")[0]
    return "." in first or ":" in first


def normalize_author(login):
    """Canonical author form: 'app/<name>' and '<name>[bot]' both -> '<name>'."""
    login = str(login).strip().lower()
    if login.startswith("app/"):
        login = login[4:]
    if login.endswith("[bot]"):
        login = login[:-5]
    return login


def author_login(author):
    """Extract the login from gh's author object or a plain string."""
    if isinstance(author, str):
        return author
    if isinstance(author, dict):
        return str(author.get("login") or "")
    return ""


def compute_update_type(old_ref, new_ref):
    """Classify an image-ref delta: digest|patch|minor|major, or None.

    The level describes the dependency's own delta (used to filter against
    --allowed-update-types), not the add-on bump mapping. Same tag with a
    new digest -> digest; numeric component up -> that level; same numeric
    prefix with a changed suffix -> patch (mirrors the skill's
    compute_auto_level fall-through). Anything else (downgrade, unparseable,
    no-op) -> None so the caller fails closed.
    """
    _, old_tag, old_digest = parse_image_ref(old_ref)
    _, new_tag, new_digest = parse_image_ref(new_ref)
    if old_tag == new_tag:
        return "digest" if old_digest != new_digest else None
    old = parse_version(old_tag)
    new = parse_version(new_tag)
    if old is None or new is None:
        return None
    if new > old:
        if new[0] > old[0]:
            return "major"
        if new[1] > old[1]:
            return "minor"
        return "patch"
    if new == old:
        return "patch" if version_suffix(old_tag) != version_suffix(new_tag) else None
    return None


def parse_diff(diff_text):
    """Split a unified diff into [{'path', 'removed', 'added'}, ...]."""
    files = []
    current = None
    for line in (diff_text or "").splitlines():
        m = _DIFF_GIT_RE.match(line)
        if m:
            current = {"path": m.group(2), "removed": [], "added": []}
            files.append(current)
            continue
        if current is None or line.startswith("--- ") or line.startswith("+++ "):
            continue
        if line.startswith("-"):
            current["removed"].append(line[1:])
        elif line.startswith("+"):
            current["added"].append(line[1:])
    return files


def image_refs_in_line(path, line):
    """Image references carried by one changed line of an allowlisted file."""
    name = path.rsplit("/", 1)[-1]
    strong = True
    if name == "Dockerfile":
        m = _DOCKERFILE_FROM_RE.match(line)
        refs = [m.group(1)] if m else []
    elif name == "build.yaml":
        m = _BUILD_YAML_VALUE_RE.match(line)
        refs = [m.group(1)] if m else []
    elif name == "config.yaml":
        m = _CONFIG_IMAGE_RE.match(line)
        refs = [m.group(1)] if m else []
    elif path == LOCK_FILE_PATH:
        entry = _LOCK_ENTRY_RE.match(line)
        if entry and "@" not in entry.group(1):
            refs = [f"{entry.group(1)}@{entry.group(2)}"]
        else:
            refs = _JSON_STRING_RE.findall(line)
        strong = False
    else:
        refs, strong = [], False
    return [r for r in refs if looks_like_image_ref(r, strong_context=strong)]


def allowlisted_paths(addon):
    return {
        f"{addon}/config.yaml",
        f"{addon}/build.yaml",
        f"{addon}/Dockerfile",
        f"{addon}/CHANGELOG.md",
        LOCK_FILE_PATH,
    }


def extract_dependencies(diff_files, addon):
    """Map repo -> (old_ref, new_ref) from the diff, or return a problem string.

    Every changed file must be allowlisted and every changed line an image
    reference change. Dockerfile/build.yaml/config.yaml pair removals and
    additions strictly per line; docker-lock.json pairs per repo by net
    change so formatting churn (a re-added line whose only delta is the
    trailing comma) cancels out instead of failing as a duplicate.
    """
    allowlist = allowlisted_paths(addon)
    deps = {}
    for changed in diff_files:
        path = changed["path"]
        if path not in allowlist:
            return {}, f"changed file outside allowlist: {path}"
        if path == LOCK_FILE_PATH:
            problem = merge_lock_file_dependencies(changed, deps)
        else:
            problem = merge_strict_file_dependencies(path, changed, deps)
        if problem:
            return {}, problem
    return deps, None


def merge_strict_file_dependencies(path, changed, deps):
    """Pair removed/added lines one-for-one per repo; return a problem or None."""
    old_refs, new_refs = {}, {}
    for bucket, lines in ((old_refs, changed["removed"]), (new_refs, changed["added"])):
        for line in lines:
            refs = image_refs_in_line(path, line)
            if len(refs) != 1:
                return f"non-image-ref change in {path}: {line.strip()!r}"
            repo = parse_image_ref(refs[0])[0]
            if repo in bucket:
                return f"duplicate image ref for {repo} in {path}"
            bucket[repo] = refs[0]
    for repo in set(old_refs) | set(new_refs):
        if repo not in old_refs or repo not in new_refs:
            return f"unpaired image ref change for {repo} in {path}"
        problem = record_dependency(deps, repo, (old_refs[repo], new_refs[repo]))
        if problem:
            return problem
    return None


def merge_lock_file_dependencies(changed, deps):
    """Pair docker-lock.json changes per repo by net change (ruling R14).

    Equal (repo, tag, digest) refs cancel between removals and additions as a
    multiset, so comma/formatting churn cancels. A tag bump in the lock file
    re-adds the previous line (only the JSON comma moves) and adds the new
    tag line, so after cancellation the net change is one added ref whose
    predecessor is the single canceled ref: that is the dependency pair. A
    hunk that also drops the old line outright nets one removed plus one
    added, which is the same pair directly. Nothing net changed contributes
    no dependency; any other net shape fails closed.
    """
    path = changed["path"]
    removed, added = [], []
    for bucket, lines in ((removed, changed["removed"]), (added, changed["added"])):
        for line in lines:
            refs = image_refs_in_line(path, line)
            if len(refs) != 1:
                return f"non-image-ref change in {path}: {line.strip()!r}"
            bucket.append(refs[0])
    for repo in sorted({parse_image_ref(ref)[0] for ref in removed + added}):
        net_removed, net_added, canceled = cancel_equal_refs(
            [r for r in removed if parse_image_ref(r)[0] == repo],
            [r for r in added if parse_image_ref(r)[0] == repo])
        if not net_removed and not net_added:
            continue
        if len(net_removed) == 1 and len(net_added) == 1:
            pair = (net_removed[0], net_added[0])
        elif not net_removed and len(net_added) == 1 and len(canceled) == 1:
            pair = (canceled[0], net_added[0])
        else:
            return (f"ambiguous docker-lock.json change for {repo}: "
                    f"{len(net_removed)} net removed and {len(net_added)} net added")
        problem = record_dependency(deps, repo, pair)
        if problem:
            return problem
    return None


def cancel_equal_refs(removed, added):
    """Cancel equal refs between two lists as multisets.

    Returns (net_removed, net_added, canceled): the refs left on each side
    and the refs that cancelled out as formatting-only churn.
    """
    remaining_added = list(added)
    net_removed = []
    canceled = []
    for ref in removed:
        if ref in remaining_added:
            remaining_added.remove(ref)
            canceled.append(ref)
        else:
            net_removed.append(ref)
    return net_removed, remaining_added, canceled


def record_dependency(deps, repo, pair):
    """Store a repo's pair, rejecting a cross-file disagreement; return a problem or None."""
    if repo in deps and deps[repo] != pair:
        return f"conflicting changes for {repo} across files"
    deps[repo] = pair
    return None


def parse_renovate_packages(body):
    """Package names from Renovate's first body table (before any <details>).

    A Package cell contributes the text of its first markdown link; anything
    after that link is ignored (real cells append "([source](url))"). A cell
    without a markdown link contributes its trimmed plain text.
    """
    body = str(body or "")
    cut = body.find("<details")
    lines = (body if cut == -1 else body[:cut]).splitlines()
    start = next((i for i, line in enumerate(lines) if line.lstrip().startswith("|")), None)
    if start is None:
        return set()
    packages = set()
    for index, line in enumerate(lines[start:]):
        if not line.lstrip().startswith("|"):
            break
        if index == 0:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells and all(_SEPARATOR_CELL_RE.fullmatch(cell) for cell in cells):
            continue
        link = _LINK_RE.search(cells[0])
        package = (link.group(1) if link else cells[0]).strip().strip("`").strip()
        if package:
            packages.add(package)
    return packages


def check_entry_state(entry):
    """(name, green) for one statusCheckRollup entry; name None if unknown."""
    typename = entry.get("__typename")
    if typename == "CheckRun" or (typename is None and "status" in entry and "conclusion" in entry):
        name = str(entry.get("name") or entry.get("workflowName") or "check")
        green = (entry.get("status") == "COMPLETED"
                 and entry.get("conclusion") in GREEN_CHECKRUN_CONCLUSIONS)
        return name, green
    if typename == "StatusContext" or (typename is None and "context" in entry and "state" in entry):
        return str(entry.get("context") or "status"), entry.get("state") == "SUCCESS"
    return None, False


def checks_green(pr, ignored_checks, allow_empty_checks):
    """(green, failing_descriptions) for a PR's rollup under the policy."""
    entries = pr.get("statusCheckRollup") or []
    if not entries:
        if allow_empty_checks:
            return True, []
        return False, ["no checks reported"]
    failing = []
    for entry in entries:
        name, green = check_entry_state(entry)
        if name is None:
            failing.append("unrecognized check entry")
            continue
        if any(name.startswith(prefix) for prefix in ignored_checks):
            continue
        if not green:
            state = entry.get("conclusion") or entry.get("state") or entry.get("status") or "?"
            failing.append(f"{name} ({state})")
    return not failing, failing


def classify_pr(pr, *, regex, addon, base_branch, author, allowed_update_types,
                ignored_checks, allow_empty_checks):
    """Return (class, author_login, reason) for one open PR."""
    login = author_login(pr.get("author"))
    if normalize_author(login) != normalize_author(author):
        return "out_of_scope", login, f"author {login!r} is not the release author"
    if pr.get("baseRefName") != base_branch:
        return ("out_of_scope", login,
                f"base branch {pr.get('baseRefName')!r} is not {base_branch!r}")
    if len(pr.get("files") or []) == 100:
        return "ineligible", login, "files list truncated at 100 entries"
    deps, problem = extract_dependencies(parse_diff(pr.get("diff")), addon)
    if problem:
        return "ineligible", login, problem
    matched = {repo for repo in deps if regex.search(repo)}
    if not matched:
        return "out_of_scope", login, "no updated dependency matches the regex"
    if matched != set(deps):
        unmatched = ", ".join(sorted(set(deps) - matched))
        return "ineligible", login, f"partial dependency match: {unmatched} outside the regex"
    for repo, (old_ref, new_ref) in sorted(deps.items()):
        level = compute_update_type(old_ref, new_ref)
        if level is None:
            return "ineligible", login, f"unparseable or non-updating version change for {repo}"
        if level not in allowed_update_types:
            return "ineligible", login, f"update type {level!r} for {repo} not in allowed types"
    table = parse_renovate_packages(pr.get("body"))
    if table != set(deps):
        parts = []
        missing = sorted(set(deps) - table)
        extra = sorted(table - set(deps))
        if missing:
            parts.append(f"missing from table: {', '.join(missing)}")
        if extra:
            parts.append(f"not in diff: {', '.join(extra)}")
        return "ineligible", login, "package table disagrees with diff (" + "; ".join(parts) + ")"
    if pr.get("mergeable") != "MERGEABLE":
        return "blocked", login, f"mergeable={pr.get('mergeable') or 'UNKNOWN'}"
    green, failing = checks_green(pr, ignored_checks, allow_empty_checks)
    if not green:
        return "blocked", login, "checks not green: " + ", ".join(failing)
    return "candidate", login, "eligible, mergeable and green"


def decide(prs, *, regex, min_count, addon, base_branch, current_version, tag_exists,
           author=DEFAULT_AUTHOR, allow_empty_checks=False,
           allowed_update_types=DEFAULT_ALLOWED_UPDATE_TYPES, ignored_checks=()):
    """Pure decision: classify every open PR and pick action release|finish|none.

    Raises ValueError on invalid input (the CLI maps it to exit 2).
    """
    if not isinstance(prs, list):
        raise ValueError("pr list must be a JSON array")
    if any(not isinstance(pr, dict) for pr in prs):
        raise ValueError("every PR entry must be a JSON object")
    if int(min_count) < 1:
        raise ValueError("min-count must be >= 1")
    if not addon or not base_branch or not current_version:
        raise ValueError("addon, base-branch and current-version must be non-empty")
    if isinstance(regex, str):
        try:
            regex = re.compile(regex)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
    allowed = tuple(allowed_update_types)
    if not allowed:
        raise ValueError("no allowed update types")
    unknown = [t for t in allowed if t not in UPDATE_TYPES]
    if unknown:
        raise ValueError(f"unknown update types: {', '.join(unknown)}")
    ignored = tuple(ignored_checks)

    classification = []
    candidates = []
    blocked_reasons = []
    for pr in prs:
        cls, login, reason = classify_pr(
            pr, regex=regex, addon=addon, base_branch=base_branch, author=author,
            allowed_update_types=allowed, ignored_checks=ignored,
            allow_empty_checks=allow_empty_checks)
        classification.append({"number": pr.get("number"), "author": login,
                               "class": cls, "reason": reason})
        if cls == "candidate":
            candidates.append(pr)
        elif cls == "blocked":
            blocked_reasons.append(f"#{pr.get('number')} {reason}")

    candidates.sort(key=lambda pr: str(pr.get("createdAt") or ""))
    candidate_out = [{"number": pr.get("number"), "headOid": pr.get("headRefOid")}
                     for pr in candidates]

    if not tag_exists:
        action = "finish"
        reason = f"version {current_version} has no tag - finish the pending release"
    elif blocked_reasons:
        action = "none"
        reason = f"{len(blocked_reasons)} in-scope PR(s) blocked: " + "; ".join(blocked_reasons)
    elif len(candidates) >= int(min_count):
        action = "release"
        reason = (f"{len(candidates)} candidate PR(s) meet min-count {min_count} "
                  f"with no blocked PRs")
    else:
        action = "none"
        reason = f"{len(candidates)} candidate PR(s) below min-count {min_count}"

    return {
        "action": action,
        "candidates": candidate_out,
        "classification": classification,
        "policy": {"ignored_checks": list(ignored), "allow_empty_checks": bool(allow_empty_checks)},
        "reason": reason,
    }


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m scripts.release_gate",
        description="Decide whether open Renovate PRs are ready for auto-release.")
    parser.add_argument("--pr-list", required=True,
                        help="path to a JSON array of open PR objects")
    parser.add_argument("--regex", required=True,
                        help="dependency-name regex (recommend an anchored regex)")
    parser.add_argument("--min-count", required=True, type=int,
                        help="minimum candidate PRs required to release (>= 1)")
    parser.add_argument("--addon", required=True, help="add-on directory name")
    parser.add_argument("--base-branch", required=True, help="release base branch")
    parser.add_argument("--current-version", required=True,
                        help="version currently declared in config.yaml")
    parser.add_argument("--tag-exists", required=True,
                        help="true|false: does the current version's tag exist")
    parser.add_argument("--author", default=DEFAULT_AUTHOR,
                        help="expected PR author (normalized; default renovate[bot])")
    parser.add_argument("--allow-empty-checks", action="store_true",
                        help="treat an empty statusCheckRollup as green")
    parser.add_argument("--allowed-update-types",
                        default=",".join(DEFAULT_ALLOWED_UPDATE_TYPES),
                        help="comma list of digest,patch,minor,major")
    parser.add_argument("--ignored-checks", default="",
                        help="comma list of check name prefixes to ignore")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    tag_text = args.tag_exists.strip().lower()
    if tag_text == "true":
        tag_exists = True
    elif tag_text == "false":
        tag_exists = False
    else:
        print("error: --tag-exists must be true or false", file=sys.stderr)
        return 2
    try:
        with open(args.pr_list, encoding="utf-8") as handle:
            prs = json.load(handle)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read --pr-list: {exc}", file=sys.stderr)
        return 2
    allowed = [t.strip() for t in args.allowed_update_types.split(",") if t.strip()]
    ignored = [t.strip() for t in args.ignored_checks.split(",") if t.strip()]
    try:
        result = decide(
            prs, regex=args.regex, min_count=args.min_count, addon=args.addon,
            base_branch=args.base_branch, current_version=args.current_version,
            tag_exists=tag_exists, author=args.author,
            allow_empty_checks=args.allow_empty_checks,
            allowed_update_types=allowed, ignored_checks=ignored)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
