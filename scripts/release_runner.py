"""release_runner - orchestration for the Renovate-triggered auto-release workflow.

Idempotent subcommands, each deriving its state first:

    prepare     re-verify the gate's candidates, merge them locally onto a
                fresh base, bump the add-on version, and hand the commits to
                later jobs via a git bundle plus a handoff JSON (fresh
                runners share no filesystem).
    publish     re-verify the handed-off commits (base unmoved, merge parents
                equal the approved head OIDs, bump touches only config.yaml),
                push the release exactly once, watch the cicd run and verify
                the published images per architecture.
    finish      tag the pushed SHA - only when publish succeeded and the
                workflow passes --pushed-sha - and report on every merged PR.
    verify-e2e  enforce that the add-on's e2e suite exists, really ran, and
                covered every declared feature and external dependency.

The state machine is keyed on the gate's ``action`` and the current version's
tag, never on HEAD equality: after any completed release HEAD equals the tag
until the next commit, so HEAD equality would block every subsequent release.

    python -m scripts.release_runner <prepare|publish|finish|verify-e2e> \
        --repo <dir> --addon <dir> --decision <path.json> --base <branch> \
        --bump patch --e2e-dir tests/e2e --cicd-workflow <name> \
        [--manifest <path>] [--pushed-sha <sha>]

Exit 0 on success, exit 20 on abort with the exact stop point on stderr.
Only gh/docker/pytest go through the injectable CommandRunner; git runs for
real against the repository working copy.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from xml.etree import ElementTree

from .bump_addon_version import UnparseableVersion, compute_bump, find_current_version
from .release_gate import checks_green

EXIT_OK = 0
EXIT_ABORT = 20

RELEASE_BRANCH = "auto-release"
DEFAULT_AUTHOR_NAME = "ha-app-release[bot]"
DEFAULT_AUTHOR_EMAIL = "ha-app-release[bot]@users.noreply.github.com"
DEFAULT_BUMP = "patch"
DEFAULT_E2E_DIR = "tests/e2e"
BUMP_COMMIT_MESSAGE = "chore: bump version up"

MERGEABLE_POLL_ATTEMPTS = 10
MERGEABLE_POLL_SLEEP_SECONDS = 6
CICD_APPEAR_POLL_ATTEMPTS = 12
CICD_APPEAR_POLL_SLEEP_SECONDS = 10

CICD_FAILURE_CONCLUSIONS = ("failure", "cancelled", "timed_out",
                            "startup_failure")

_IMAGE_LINE_RE = re.compile(r'^image:\s*["\']?([^"\'\s#]+)')
_ARCH_KEY_RE = re.compile(r"^arch:\s*(.*)$")
_ARCH_ITEM_RE = re.compile(r"^\s*-\s*(\S+)\s*$")

CommandResult = namedtuple("CommandResult", "returncode stdout stderr")


class ReleaseAbort(Exception):
    """A fail-closed stop point; the CLI prints it and exits 20."""


class CommandRunner:
    """Default executor for gh/docker/pytest argv lists (never shell)."""

    def run(self, argv, cwd=None, env=None):
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True)
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)


class GitRunner:
    """Real git executor that records every argv for post-hoc assertions."""

    def __init__(self):
        self.calls = []

    def run(self, repo, args, check=True):
        argv = ["git", "-C", repo, *[str(a) for a in args]]
        self.calls.append(argv)
        proc = subprocess.run(argv, capture_output=True, text=True)
        result = CommandResult(proc.returncode, proc.stdout, proc.stderr)
        if check and result.returncode != 0:
            raise ReleaseAbort(
                f"git {' '.join(argv[2:])} failed: {result.stderr.strip()}")
        return result

    def out(self, repo, args):
        return self.run(repo, args).stdout.strip()


class ReleaseRunner:
    def __init__(self, args, runner=None, git=None, sleep=None, env=None):
        self.args = args
        self.runner = runner if runner is not None else CommandRunner()
        self.git = git if git is not None else GitRunner()
        self.sleep = sleep if sleep is not None else time.sleep
        self.env = os.environ if env is None else env
        self.decision = {"candidates": []}

    # ------------------------------------------------------------------ util

    @property
    def config_rel(self):
        return "/".join([str(self.args.addon), "config.yaml"])

    def _config_path(self):
        return os.path.join(self.args.repo, self.args.addon, "config.yaml")

    def _read_config(self, rev=None):
        if rev:
            return self.git.out(self.args.repo, ["show", f"{rev}:{self.config_rel}"])
        with open(self._config_path(), encoding="utf-8") as handle:
            return handle.read()

    def _version(self, rev=None):
        version = find_current_version(self._read_config(rev))
        if not version:
            raise ReleaseAbort(f"no top-level version: key in {self.config_rel}")
        return version

    def _load_json(self, path, what):
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError) as exc:
            raise ReleaseAbort(f"cannot read {what}: {exc}")

    def _load_decision(self):
        if not self.args.decision:
            raise ReleaseAbort("--decision is required for this subcommand")
        self.decision = self._load_json(self.args.decision, "decision JSON")
        return self.decision

    def _handoff_path(self, name):
        return os.path.join(self.args.handoff_dir, name)

    def _gh_json(self, argv):
        result = self.runner.run(argv)
        if result.returncode != 0:
            raise ReleaseAbort(
                f"{' '.join(argv[:4])} failed: {result.stderr.strip()}")
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise ReleaseAbort(f"{' '.join(argv[:4])} returned invalid JSON: {exc}")

    def _summary(self, text):
        path = self.env.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(text + "\n")

    def _output(self, name, value):
        path = self.env.get("GITHUB_OUTPUT")
        if path:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(f"{name}={value}\n")

    def _write_body(self, name, text):
        directory = self.args.handoff_dir or tempfile.gettempdir()
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, f"{name}.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    # ----------------------------------------------------------------- token

    def _require_push_token(self):
        slug = self.env.get("GITHUB_REPOSITORY")
        if not slug:
            raise ReleaseAbort(
                "GITHUB_REPOSITORY is not set - cannot probe token permissions")
        result = self.runner.run(
            ["gh", "api", f"repos/{slug}", "--jq", ".permissions.push"])
        if result.returncode != 0 or result.stdout.strip().lower() != "true":
            raise ReleaseAbort(
                "token probe failed: gh api repos/<repo> .permissions.push "
                "did not return true - aborting before any mutation")

    # ---------------------------------------------------------- re-verification

    def _reverify_pr(self, candidate, policy):
        """Return the verified head OID, or None when the PR is already MERGED."""
        number = candidate["number"]
        expected_oid = candidate.get("headOid")
        pr = None
        for attempt in range(MERGEABLE_POLL_ATTEMPTS):
            pr = self._gh_json([
                "gh", "pr", "view", str(number),
                "--json", "state,mergeable,headRefOid,statusCheckRollup"])
            state = pr.get("state")
            if state == "MERGED":
                return None
            if state != "OPEN":
                raise ReleaseAbort(
                    f"PR #{number} is {state}, not open - aborting before any merge")
            if pr.get("mergeable") != "UNKNOWN":
                break
            if attempt < MERGEABLE_POLL_ATTEMPTS - 1:
                self.sleep(MERGEABLE_POLL_SLEEP_SECONDS)
        else:
            raise ReleaseAbort(
                f"PR #{number} mergeable stayed UNKNOWN after "
                f"{MERGEABLE_POLL_ATTEMPTS} polls - failing closed")
        if pr.get("mergeable") != "MERGEABLE":
            raise ReleaseAbort(
                f"PR #{number} mergeable={pr.get('mergeable')} - aborting before any merge")
        oid = pr.get("headRefOid")
        if expected_oid and oid != expected_oid:
            raise ReleaseAbort(
                f"PR #{number} head moved after the gate: pinned {expected_oid}, "
                f"now {oid} - aborting; the next scheduled run re-gates")
        green, failing = checks_green(
            pr, policy.get("ignored_checks") or (),
            bool(policy.get("allow_empty_checks")))
        if not green:
            raise ReleaseAbort(
                f"PR #{number} checks are no longer green: {', '.join(failing)}")
        return oid

    # ---------------------------------------------------------------- prepare

    def prepare(self):
        decision = self._load_decision()
        action = decision.get("action")
        if action == "finish":
            return self._finish_pending(decision)
        if action != "release":
            raise ReleaseAbort(
                f"decision action {action!r} does not authorize a release")
        self._require_push_token()
        self.git.run(self.args.repo,
                     ["fetch", "origin", self.args.base, "+refs/tags/*:refs/tags/*"])
        if not self._tag_exists(self._version()):
            # Defensive: a stale decision claiming release while the current
            # version is untagged must not bury a broken version under a new
            # bump - finish the pending release instead.
            return self._finish_pending(decision)
        policy = decision.get("policy") or {}
        candidates = decision.get("candidates") or []
        if not candidates:
            raise ReleaseAbort("decision action release carries no candidates")
        to_merge = []
        for candidate in candidates:
            oid = self._reverify_pr(candidate, policy)
            if oid is not None:
                to_merge.append((candidate["number"], oid))
        if not to_merge:
            return self._finish_pending(decision)

        base_sha = self.git.out(self.args.repo, ["rev-parse", f"origin/{self.args.base}"])
        self.git.run(self.args.repo, ["config", "user.name", self.args.author_name])
        self.git.run(self.args.repo, ["config", "user.email", self.args.author_email])
        self.git.run(self.args.repo, ["checkout", "-B", RELEASE_BRANCH, base_sha])

        merge_oids = []
        for number, oid in to_merge:
            self.git.run(self.args.repo, [
                "fetch", "origin",
                f"+refs/pull/{number}/head:refs/heads/{RELEASE_BRANCH}-pr-{number}"])
            merged = self.git.run(self.args.repo, [
                "merge", "--no-ff", "-m",
                f"Merge pull request #{number} (auto-release)", oid], check=False)
            if merged.returncode != 0:
                self.git.run(self.args.repo, ["merge", "--abort"], check=False)
                raise ReleaseAbort(
                    f"merge conflict while merging PR #{number} onto "
                    f"{self.args.base} - nothing pushed, batch aborted")
            merge_oids.append(self.git.out(self.args.repo, ["rev-parse", "HEAD"]))

        content = self._read_config()
        try:
            new_content, new_version = compute_bump(content, self.args.bump)
        except UnparseableVersion as exc:
            raise ReleaseAbort(f"version bump failed: {exc}")
        with open(self._config_path(), "w", encoding="utf-8") as handle:
            handle.write(new_content)
        self.git.run(self.args.repo, ["add", "--", self.config_rel])
        self.git.run(self.args.repo, ["commit", "-m", BUMP_COMMIT_MESSAGE])
        bump_commit = self.git.out(self.args.repo, ["rev-parse", "HEAD"])

        os.makedirs(self.args.handoff_dir, exist_ok=True)
        bundle = self._handoff_path("release.bundle")
        self.git.run(self.args.repo, ["bundle", "create", bundle, RELEASE_BRANCH])
        handoff = {
            "base_sha_at_prepare": base_sha,
            "approved_head_oids": {str(n): o for n, o in to_merge},
            "merge_commit_oids": merge_oids,
            "bump_commit": bump_commit,
            "version": new_version,
            "branch": RELEASE_BRANCH,
        }
        with open(self._handoff_path("release-handoff.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(handoff, handle, indent=2)
        self._summary(
            f"prepare: merged {len(merge_oids)} PR(s) "
            f"({', '.join('#' + str(n) for n, _ in to_merge)}), "
            f"bumped to {new_version}, bundle at {bundle}")
        return EXIT_OK

    # ------------------------------------------------------- finish (resume) path

    def _find_version_commit(self, version):
        """Most recent commit whose diff sets the top-level version line to V.

        Plain ``git log -1 -- path`` would find *any* config edit (the
        auto-locker may have pushed on top); scanning the diffs for the
        ``+version:`` line finds the commit that actually introduced V.
        """
        pattern = re.compile(
            r'^\+version:\s*["\']?' + re.escape(version) + r'["\']?(?:\s*(?:#.*)?)$')
        log = self.git.run(
            self.args.repo, ["log", "--format=commit:%H", "-p", "--", self.config_rel])
        current = None
        for line in log.stdout.splitlines():
            if line.startswith("commit:"):
                current = line[len("commit:"):].strip()
            elif pattern.match(line):
                return current
        return None

    def _finish_pending(self, decision):
        """Resume path: the current version is on base but untagged."""
        self._require_push_token()
        self.git.run(self.args.repo,
                     ["fetch", "origin", self.args.base, "+refs/tags/*:refs/tags/*"])
        version = self._version()
        bump_commit = self._find_version_commit(version)
        if not bump_commit:
            raise ReleaseAbort(
                f"no commit found that introduced version {version} in "
                f"{self.config_rel} - refusing to guess a tag target")
        conclusion = self._watch_cicd(bump_commit)
        if conclusion == "unknown":
            raise ReleaseAbort(
                f"cicd run on untagged bump commit {bump_commit[:8]} could "
                f"not be confirmed after a failed watch - new releases stay "
                f"blocked until it is verified; the next scheduled run "
                f"re-checks")
        if conclusion != "success":
            self.report_failure(
                version,
                f"Release {version} blocked: cicd run on {bump_commit[:8]} is {conclusion}",
                f"The merged bump commit {bump_commit} is untagged and its cicd "
                f"run concluded **{conclusion}**. A broken version must not be "
                f"buried by the next release - propose a revert PR per the "
                f"failure playbook.")
            raise ReleaseAbort(
                f"cicd run on untagged bump commit {bump_commit[:8]} is "
                f"{conclusion} - new releases stay blocked until it is fixed")
        missing = self._verify_images(version, source_rev=bump_commit)
        if missing:
            self.report_failure(
                version,
                f"Release {version} blocked: published images missing",
                f"The cicd run on {bump_commit} is green but these image tags "
                f"are missing: {', '.join(missing)}. The default branch "
                f"advertises {version} without a published image - propose a "
                f"revert PR per the failure playbook.")
            raise ReleaseAbort(
                f"published images missing for {version}: {', '.join(missing)} "
                f"- new releases stay blocked until they exist")
        self._tag_and_push(version, bump_commit)
        self._summary(f"finish (resume): tagged {version} on {bump_commit}")
        return EXIT_OK

    # ------------------------------------------------------------------ cicd

    def _watch_cicd(self, sha):
        workflow = self.args.cicd_workflow
        if not workflow:
            raise ReleaseAbort("--cicd-workflow is required to verify the cicd run")
        run = None
        for attempt in range(CICD_APPEAR_POLL_ATTEMPTS):
            runs = self._gh_json([
                "gh", "run", "list", "--commit", sha, "--workflow", workflow,
                "--json", "databaseId,conclusion,status"])
            if runs:
                run = runs[0]
                break
            if attempt < CICD_APPEAR_POLL_ATTEMPTS - 1:
                self.sleep(CICD_APPEAR_POLL_SLEEP_SECONDS)
        if run is None:
            raise ReleaseAbort(
                f"no cicd run appeared for {sha} in workflow {workflow!r} "
                f"after {CICD_APPEAR_POLL_ATTEMPTS} polls - failing without tagging")
        if run.get("status") != "completed" or not run.get("conclusion"):
            watched = self.runner.run(
                ["gh", "run", "watch", str(run["databaseId"]), "--exit-status"])
            if watched.returncode == 0:
                return "success"
            return self._requery_cicd(sha)
        return str(run.get("conclusion")).lower()

    def _requery_cicd(self, sha):
        """Re-read the run once after a failed watch before calling it a failure.

        ``gh run watch --exit-status`` also exits nonzero on transport
        failures (network blips, rate limits), and a false "failure" would
        open a failure issue whose version-keyed dedupe marker then
        suppresses the accurate report of a later run. The API re-query is
        the source of truth: only a completed failure-class conclusion
        confirms the failure; an unfinished run or a failed re-query leaves
        the outcome "unknown", which callers must treat as NOT a confirmed
        failure (no failure issue; the next scheduled run re-checks).
        """
        try:
            runs = self._gh_json([
                "gh", "run", "list", "--commit", sha, "--workflow",
                self.args.cicd_workflow, "--json", "conclusion,status"])
        except ReleaseAbort:
            return "unknown"
        if not runs:
            return "unknown"
        run = runs[0]
        if str(run.get("status") or "").lower() != "completed":
            return "unknown"
        conclusion = str(run.get("conclusion") or "").lower()
        if conclusion == "success":
            return "success"
        if conclusion in CICD_FAILURE_CONCLUSIONS:
            return conclusion
        return "unknown"

    # ----------------------------------------------------------------- images

    def _image_refs(self, config_text):
        image = None
        archs = None
        in_arch = False
        for line in config_text.splitlines():
            arch_key = _ARCH_KEY_RE.match(line)
            if arch_key:
                value = (arch_key.group(1) or "").strip()
                if not value:
                    in_arch = True
                    archs = []
                elif value.startswith("[") and value.endswith("]"):
                    archs = [item.strip().strip("\"'")
                             for item in value[1:-1].split(",") if item.strip()]
                    if not archs:
                        raise ReleaseAbort(
                            f"arch: flow list in {self.config_rel} is empty")
                else:
                    raise ReleaseAbort(
                        f"cannot parse arch: value {value!r} in "
                        f"{self.config_rel} - expected a block or flow list")
                continue
            if in_arch:
                item = _ARCH_ITEM_RE.match(line)
                if item:
                    archs.append(item.group(1).strip("\"'"))
                    continue
                in_arch = False
                if not archs:
                    raise ReleaseAbort(
                        f"arch: key in {self.config_rel} has no list items")
            if not line.startswith((" ", "\t")):
                match = _IMAGE_LINE_RE.match(line)
                if match:
                    image = match.group(1)
        if in_arch and not archs:
            raise ReleaseAbort(
                f"arch: key in {self.config_rel} has no list items")
        if not image:
            raise ReleaseAbort(f"no top-level image: key in {self.config_rel}")
        if "{arch}" in image:
            return [image.replace("{arch}", arch)
                    for arch in (archs or ["amd64"])]
        return [image]

    def _image_tag_exists(self, ref, tag):
        host, _, rest = ref.partition("/")
        if host != "ghcr.io":
            raise ReleaseAbort(
                f"cannot verify image host {host!r} for {ref} - only ghcr.io "
                f"tags can be checked from CI")
        owner, _, name = rest.partition("/")
        name = name.partition(":")[0]
        for kind in ("orgs", "users"):
            result = self.runner.run(
                ["gh", "api", f"{kind}/{owner}/packages/container/{name}/versions",
                 "--paginate"])
            if result.returncode == 0:
                return tag in _collect_package_tags(result.stdout)
        return False

    def _verify_images(self, version, source_rev=None):
        refs = self._image_refs(self._read_config(source_rev))
        return [ref for ref in refs if not self._image_tag_exists(ref, version)]

    # -------------------------------------------------------------- loud path

    def _failure_marker(self, version):
        return (f"<!-- ha-addon-auto-release:failure:{self.args.addon}:"
                f"{version} -->")

    def _failure_title_token(self, version):
        """Searchable issue-title token.

        GitHub search tokenizes and strips markup-like text, so the HTML
        body marker is not reliably findable via --search; the plain-text
        title token is what deduplicates the hourly re-runs. The identity is
        the add-on plus the version: the dedupe search is repo-wide and a
        repo may host several add-ons whose failures must not collide, while
        candidate head OIDs must stay out of the identity - the publish path
        reports with its candidate PRs and the resume path reports the same
        version with none (the PRs are already merged), so keying on them
        would mint a second issue on the next scheduled run.
        """
        return f"ha-addon-auto-release failure {self.args.addon} {version}"

    def _candidate_numbers(self):
        return [c.get("number") for c in (self.decision.get("candidates") or [])
                if c.get("number") is not None]

    def report_failure(self, version, title, detail):
        """Open the failure issue and comment on each merged PR, deduplicated.

        The hourly schedule must not re-spam: both the issue and the PR
        comments carry an HTML marker keyed on the add-on and the version, and
        anything already carrying it is skipped.
        """
        marker = self._failure_marker(version)
        token = self._failure_title_token(version)
        body = f"{marker}\n\n{detail}\n"
        existing = self._gh_json(
            ["gh", "issue", "list", "--state", "open",
             "--search", f"{token} in:title", "--json", "number"])
        if not existing:
            path = self._write_body("failure-issue", body)
            self.runner.run(["gh", "issue", "create",
                             "--title", f"{token} - {title}",
                             "--body-file", path])
        for number in self._candidate_numbers():
            comments = self._gh_json(
                ["gh", "pr", "view", str(number), "--json", "comments"]
            ).get("comments") or []
            if any(marker in str(c.get("body") or "") for c in comments):
                continue
            path = self._write_body(f"failure-pr-{number}", body)
            self.runner.run(["gh", "pr", "comment", str(number),
                             "--body-file", path])
        self._summary(f"FAILURE reported for {version}: {title}")

    # ---------------------------------------------------------------- publish

    def publish(self):
        self._load_decision()
        self._require_push_token()
        handoff = self._load_json(self._handoff_path("release-handoff.json"),
                                  "release handoff JSON")
        bundle = self._handoff_path("release.bundle")
        if not os.path.exists(bundle):
            raise ReleaseAbort(f"handoff bundle missing: {bundle}")

        self.git.run(self.args.repo,
                     ["fetch", "origin", self.args.base, "+refs/tags/*:refs/tags/*"])
        origin_base = self.git.out(
            self.args.repo, ["rev-parse", f"origin/{self.args.base}"])
        if origin_base != handoff.get("base_sha_at_prepare"):
            raise ReleaseAbort(
                f"base {self.args.base} moved since prepare "
                f"({handoff.get('base_sha_at_prepare')} -> {origin_base}) - "
                f"aborting; the next scheduled run re-gates from scratch")

        self.git.run(self.args.repo,
                     ["fetch", bundle, handoff.get("branch") or RELEASE_BRANCH])
        tip = self.git.out(self.args.repo, ["rev-parse", "FETCH_HEAD"])
        if tip != handoff.get("bump_commit"):
            raise ReleaseAbort(
                f"bundle tip {tip} is not the prepared bump commit "
                f"{handoff.get('bump_commit')} - aborting")
        self._verify_chain(handoff)

        shown = self.git.out(
            self.args.repo,
            ["show", "--format=", "--name-only", handoff["bump_commit"]])
        touched = [line.strip() for line in shown.splitlines() if line.strip()]
        if touched != [self.config_rel]:
            raise ReleaseAbort(
                f"bump commit touches {touched}, expected only {self.config_rel} "
                f"- aborting before push")

        self.git.run(self.args.repo, ["checkout", "-B", RELEASE_BRANCH, tip])
        pushed = self.git.run(
            self.args.repo,
            ["push", "origin", f"{RELEASE_BRANCH}:refs/heads/{self.args.base}"],
            check=False)
        if pushed.returncode != 0:
            raise ReleaseAbort(
                f"push rejected: {pushed.stderr.strip()} - aborting without "
                f"rebase (a rebase would rewrite the merge commits, unmark the "
                f"PRs and invalidate the tested tree); the next scheduled run "
                f"re-gates from scratch")
        self._output("pushed_sha", tip)

        version = handoff.get("version") or self._version(rev=tip)
        conclusion = self._watch_cicd(tip)
        if conclusion == "unknown":
            raise ReleaseAbort(
                f"cicd run on pushed SHA {tip[:8]} could not be confirmed "
                f"after a failed watch - nothing tagged; the next scheduled "
                f"run re-checks")
        if conclusion != "success":
            self.report_failure(
                version,
                f"Release {version} failed: cicd run on the pushed SHA is {conclusion}",
                f"The release push landed {tip} on {self.args.base}, so the "
                f"default branch now advertises {version}, but its cicd run "
                f"concluded **{conclusion}** and no image was published. "
                f"Propose a revert PR per the failure playbook.")
            raise ReleaseAbort(
                f"cicd run on pushed SHA {tip[:8]} concluded {conclusion} - "
                f"nothing tagged")
        missing = self._verify_images(version, source_rev=tip)
        if missing:
            self.report_failure(
                version,
                f"Release {version} failed: published images missing",
                f"The cicd run on {tip} is green but these image tags are "
                f"missing: {', '.join(missing)}. The default branch advertises "
                f"{version} without a published image - propose a revert PR "
                f"per the failure playbook.")
            raise ReleaseAbort(
                f"published images missing for {version}: {', '.join(missing)} "
                f"- nothing tagged")
        self._summary(f"publish: pushed {version} as {tip}, cicd green, images verified")
        return EXIT_OK

    def _verify_chain(self, handoff):
        approved = {str(k): str(v) for k, v in
                    (handoff.get("approved_head_oids") or {}).items()}
        approved_oids = set(approved.values())
        current = handoff.get("base_sha_at_prepare")
        used = set()
        for merge in handoff.get("merge_commit_oids") or []:
            parents = self.git.out(
                self.args.repo, ["rev-parse", f"{merge}^@"]).split()
            if len(parents) != 2:
                raise ReleaseAbort(f"{merge} is not a merge commit - aborting")
            if parents[0] != current:
                raise ReleaseAbort(
                    f"merge commit {merge} first parent {parents[0]} does not "
                    f"continue the chain from {current} - aborting")
            if parents[1] not in approved_oids:
                raise ReleaseAbort(
                    f"merge commit {merge} second parent {parents[1]} is not an "
                    f"approved head OID - aborting")
            used.add(parents[1])
            current = merge
        unused = approved_oids - used
        if unused:
            raise ReleaseAbort(
                f"approved head OIDs never merged: {', '.join(sorted(unused))} "
                f"- aborting")
        bump_parents = self.git.out(
            self.args.repo, ["rev-parse", f"{handoff['bump_commit']}^@"]).split()
        if bump_parents[0] != current:
            raise ReleaseAbort(
                "bump commit does not follow the merge chain - aborting")

    # ----------------------------------------------------------------- finish

    def _tag_exists(self, version):
        check = self.git.run(
            self.args.repo, ["rev-parse", "-q", "--verify", f"refs/tags/{version}"],
            check=False)
        return check.returncode == 0

    def _tag_and_push(self, version, sha):
        if self._tag_exists(version):
            return
        self.git.run(self.args.repo, ["tag", "-a", version, "-m",
                                      f"Finish {version}", sha])
        self.git.run(self.args.repo, ["push", "origin", version])

    def finish(self):
        self._load_decision()
        self.git.run(self.args.repo,
                     ["fetch", "origin", self.args.base, "+refs/tags/*:refs/tags/*"])
        if self.args.pushed_sha:
            version = self._version(rev=self.args.pushed_sha)
            self._tag_and_push(version, self.args.pushed_sha)
            outcome = f"released and tagged {version} on {self.args.pushed_sha}"
        else:
            version = self._version()
            if self.args.stop_point == "prepare":
                outcome = (f"{version} not tagged: prepare did not complete, "
                           f"nothing was pushed, reporting only")
            elif self.args.stop_point == "e2e":
                outcome = (f"{version} not tagged: the e2e suite did not pass, "
                           f"nothing was pushed, reporting only")
            else:
                outcome = (f"{version} not tagged: publish did not succeed, "
                           f"reporting only")
        marker = f"<!-- ha-addon-auto-release:summary:{version} -->"
        body = f"{marker}\n\nAuto-release: {outcome}.\n"
        for number in self._candidate_numbers():
            comments = self._gh_json(
                ["gh", "pr", "view", str(number), "--json", "comments"]
            ).get("comments") or []
            if any(marker in str(c.get("body") or "") for c in comments):
                continue
            path = self._write_body(f"summary-pr-{number}", body)
            self.runner.run(["gh", "pr", "comment", str(number),
                             "--body-file", path])
        self._summary(f"finish: {outcome}")
        return EXIT_OK

    # ------------------------------------------------------------- verify-e2e

    def verify_e2e(self):
        e2e_dir = self.args.e2e_dir
        if not os.path.isabs(e2e_dir):
            e2e_dir = os.path.join(self.args.repo, e2e_dir)
        if not os.path.isdir(e2e_dir):
            raise ReleaseAbort(
                f"e2e suite missing at {e2e_dir} - implement the e2e suite "
                f"first; the release cannot be verified without it")
        junit = self.args.junit_xml
        parent = os.path.dirname(junit)
        if parent:
            os.makedirs(parent, exist_ok=True)
        pytest_result = self.runner.run(
            [sys.executable, "-m", "pytest", e2e_dir, f"--junitxml={junit}"])
        if not os.path.exists(junit):
            raise ReleaseAbort(f"pytest produced no junit report at {junit}")
        stats = parse_junit(junit)
        if pytest_result.returncode != 0:
            raise ReleaseAbort(
                f"e2e suite failed (pytest exit {pytest_result.returncode})")
        if stats["tests"] < 1:
            raise ReleaseAbort("e2e suite collected zero tests - nothing verified")
        if stats["skipped"] > 0:
            raise ReleaseAbort(
                f"e2e suite skipped {stats['skipped']} test(s) - a skipped "
                f"test is not verification (check HA_APP_E2E is set to 1)")
        if self.args.manifest:
            manifest = self._load_json(self.args.manifest, "e2e manifest")
            required = set(manifest.get("features") or []) | set(
                manifest.get("external_deps") or [])
            uncovered = sorted(required - stats["covered"])
            if uncovered:
                raise ReleaseAbort(
                    "no passed e2e test covers: " + ", ".join(uncovered))
        self._summary(
            f"verify-e2e: {stats['tests']} passed test(s), "
            f"{len(stats['covered'])} manifest key(s) covered")
        return EXIT_OK


def _collect_package_tags(stdout):
    """Collect container tags from ``gh api --paginate`` output.

    gh applies --jq per page, so a filtered multi-page response arrives as
    concatenated JSON arrays; without --jq each page is one array. Parsing
    every JSON value in the stream and flattening client-side keeps
    packages with more than one page of versions from looking tag-less.
    """
    decoder = json.JSONDecoder()
    text = stdout.strip()
    idx = 0
    tags = set()
    while idx < len(text):
        try:
            page, idx = decoder.raw_decode(text, idx)
        except ValueError as exc:
            raise ReleaseAbort(
                f"cannot parse gh api package versions output: {exc}")
        entries = page if isinstance(page, list) else [page]
        for entry in entries:
            if isinstance(entry, dict):
                container = (entry.get("metadata") or {}).get("container") or {}
                for value in container.get("tags") or []:
                    tags.add(str(value))
        while idx < len(text) and text[idx].isspace():
            idx += 1
    return tags


def parse_junit(path):
    """Count tests/skips and collect feature/external_dep properties of passes.

    The suite's conftest writes coverage markers as junit properties via
    record_property; xfail and skipped testcases never count as coverage.
    """
    root = ElementTree.parse(path).getroot()
    tests = 0
    skipped = 0
    covered = set()
    for case in root.iter("testcase"):
        tests += 1
        children = {child.tag for child in case}
        if "skipped" in children:
            skipped += 1
            continue
        if children & {"failure", "error"}:
            continue
        for prop in case.iter("property"):
            if prop.get("name") in ("feature", "external_dep"):
                covered.add(prop.get("value"))
    return {"tests": tests, "skipped": skipped, "covered": covered}


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m scripts.release_runner",
        description="Orchestrate the Renovate-triggered auto-release.")
    parser.add_argument("command",
                        choices=("prepare", "publish", "finish", "verify-e2e"))
    parser.add_argument("--repo", required=True, help="repository working copy")
    parser.add_argument("--addon", required=True,
                        help="add-on directory name inside the repo")
    parser.add_argument("--decision", help="release_gate decision JSON path")
    parser.add_argument("--base", default="main", help="release base branch")
    parser.add_argument("--bump", default=DEFAULT_BUMP,
                        choices=("patch", "minor", "major"))
    parser.add_argument("--e2e-dir", default=DEFAULT_E2E_DIR)
    parser.add_argument("--cicd-workflow", help="name of the repo's cicd workflow")
    parser.add_argument("--manifest", help="e2e manifest JSON for verify-e2e")
    parser.add_argument("--pushed-sha",
                        help="SHA publish pushed; finish tags only when given")
    parser.add_argument("--stop-point", choices=("prepare", "e2e", "publish"),
                        default="publish",
                        help="last stage that could have succeeded before the "
                             "release stopped; selects the report-only wording")
    parser.add_argument("--author-name", default=DEFAULT_AUTHOR_NAME)
    parser.add_argument("--author-email", default=DEFAULT_AUTHOR_EMAIL)
    parser.add_argument("--handoff-dir",
                        help="directory for release.bundle / release-handoff.json")
    parser.add_argument("--junit-xml", help="junit report path for verify-e2e")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.handoff_dir:
        args.handoff_dir = os.path.join(args.repo, ".release-handoff")
    if not args.junit_xml:
        args.junit_xml = os.path.join(args.handoff_dir, "e2e-junit.xml")
    runner = ReleaseRunner(args)
    actions = {
        "prepare": runner.prepare,
        "publish": runner.publish,
        "finish": runner.finish,
        "verify-e2e": runner.verify_e2e,
    }
    try:
        actions[args.command]()
    except ReleaseAbort as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ABORT
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
