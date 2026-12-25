"""Tests for scripts.release_runner - prepare / publish / finish / verify-e2e.

Git runs for real against temp repos with a local bare remote: merge
conflicts, reachability, push rejection and tag placement cannot be tested
through a stub. Only gh and pytest go through injected CommandRunner fakes.
PR heads are simulated the way GitHub does it: a branch plus a
refs/pull/<n>/head ref on the bare remote.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.release_runner import (
    CICD_APPEAR_POLL_ATTEMPTS,
    MERGEABLE_POLL_ATTEMPTS,
    RELEASE_BRANCH,
    CommandResult,
    GitRunner,
    ReleaseRunner,
    main,
)

EXIT_ABORT = 20

GREEN_CHECK = {
    "__typename": "CheckRun",
    "name": "CI/CD",
    "status": "COMPLETED",
    "conclusion": "SUCCESS",
}


def green_rollup():
    return [dict(GREEN_CHECK)]


def git(*args, cwd=None, check=True):
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


class FakeGh:
    """Stub CommandRunner for gh only. Records argv, serves canned JSON."""

    def __init__(self):
        self.calls = []
        self.push_perm = "true"
        self.pr_views = {}
        self.pr_comments = {}
        self.issue_titles = []
        self.created_issues = []
        self.run_list_pages = []
        self.run_watch_rc = 0
        self.run_list_error_after = None
        self.run_list_calls = 0
        self.package_tags = {}

    def view(self, number, state="OPEN", mergeable="MERGEABLE", oid=None, rollup=None):
        self.pr_views.setdefault(number, []).append({
            "state": state,
            "mergeable": mergeable,
            "headRefOid": oid or "",
            "statusCheckRollup": rollup if rollup is not None else green_rollup(),
        })

    def calls_for(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]

    def run(self, argv, cwd=None, env=None):
        argv = list(argv)
        self.calls.append(argv)
        area = argv[1] if len(argv) > 1 else ""
        if area == "api" and argv[2].startswith("repos/"):
            return CommandResult(0, self.push_perm + "\n", "")
        if area == "api" and "/packages/container/" in argv[2]:
            parts = argv[2].split("/")
            key = (parts[1], parts[4])
            if key not in self.package_tags:
                return CommandResult(1, "", "gh: Not Found (HTTP 404)")
            pages = self.package_tags[key]
            if pages and not isinstance(pages[0], list):
                pages = [pages]
            # gh --paginate emits one JSON array per page, concatenated
            body = "".join(json.dumps(
                [{"metadata": {"container": {"tags": page}}}]) for page in pages)
            return CommandResult(0, body, "")
        if area == "pr" and argv[2] == "view":
            number = int(argv[3])
            fields = argv[argv.index("--json") + 1]
            if fields == "comments":
                bodies = self.pr_comments.get(number, [])
                return CommandResult(0, json.dumps(
                    {"comments": [{"body": b} for b in bodies]}), "")
            queue = self.pr_views.get(number)
            if not queue:
                return CommandResult(1, "", f"could not find PR {number}")
            entry = queue.pop(0) if len(queue) > 1 else queue[0]
            return CommandResult(0, json.dumps(entry), "")
        if area == "pr" and argv[2] == "comment":
            number = int(argv[3])
            with open(argv[argv.index("--body-file") + 1], encoding="utf-8") as handle:
                body = handle.read()
            self.pr_comments.setdefault(number, []).append(body)
            return CommandResult(0, "ok\n", "")
        if area == "issue" and argv[2] == "list":
            search = argv[argv.index("--search") + 1]
            token = search.replace(" in:title", "").strip()
            found = [{"number": 1}] if any(token in t for t in self.issue_titles) else []
            return CommandResult(0, json.dumps(found), "")
        if area == "issue" and argv[2] == "create":
            title = argv[argv.index("--title") + 1]
            with open(argv[argv.index("--body-file") + 1], encoding="utf-8") as handle:
                body = handle.read()
            self.issue_titles.append(title)
            self.created_issues.append({"title": title, "body": body})
            return CommandResult(0, "https://github.com/acme/repo/issues/1\n", "")
        if area == "run" and argv[2] == "list":
            self.run_list_calls += 1
            if (self.run_list_error_after is not None
                    and self.run_list_calls > self.run_list_error_after):
                return CommandResult(1, "", "HTTP 403: rate limit exceeded")
            if not self.run_list_pages:
                page = []
            else:
                page = self.run_list_pages.pop(0) if len(self.run_list_pages) > 1 \
                    else self.run_list_pages[0]
            return CommandResult(0, json.dumps(page), "")
        if area == "run" and argv[2] == "watch":
            return CommandResult(self.run_watch_rc, "", "")
        raise AssertionError(f"unexpected gh invocation: {argv}")


class FakePytest:
    """Stub CommandRunner for pytest: writes a canned junit report."""

    def __init__(self, junit_xml, rc=0):
        self.junit_xml = junit_xml
        self.rc = rc
        self.calls = []

    def run(self, argv, cwd=None, env=None):
        self.calls.append(list(argv))
        for arg in argv:
            if arg.startswith("--junitxml="):
                with open(arg.split("=", 1)[1], "w", encoding="utf-8") as handle:
                    handle.write(self.junit_xml)
        return CommandResult(self.rc, "", "")


def junit_xml(cases):
    """cases: list of (name, kind, props) with kind in passed|skipped|failure|xfail."""
    parts = ['<testsuites><testsuite name="pytest" tests="%d" errors="0" '
             'failures="0" skipped="0">' % len(cases)]
    for name, kind, props in cases:
        parts.append(f'<testcase classname="e2e.t" name="{name}">')
        if props:
            parts.append("<properties>")
            for pname, pvalue in props:
                parts.append(f'<property name="{pname}" value="{pvalue}"/>')
            parts.append("</properties>")
        if kind == "skipped":
            parts.append('<skipped message="skipped"/>')
        elif kind == "xfail":
            parts.append('<skipped type="pytest.xfail" message="expected fail"/>')
        elif kind == "failure":
            parts.append('<failure message="boom"/>')
        parts.append("</testcase>")
    parts.append("</testsuite></testsuites>")
    return "".join(parts)


class RunnerFixture:
    """Real git repo + bare remote + decision JSON + injected fakes."""

    def make_repo(self, version="1.0.0", config_extra="",
                  image="ghcr.io/acme/obsidian", tag=True):
        self.tmp = tempfile.mkdtemp(prefix="release-runner-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.remote = os.path.join(self.tmp, "remote.git")
        git("init", "--bare", self.remote)
        self.repo = os.path.join(self.tmp, "work")
        git("clone", self.remote, self.repo)
        git("config", "user.name", "Local Tester", cwd=self.repo)
        git("config", "user.email", "tester@example.invalid", cwd=self.repo)
        addon = os.path.join(self.repo, "obsidian")
        os.makedirs(addon)
        self.write_config(version, config_extra, image)
        git("checkout", "-B", "main", cwd=self.repo)
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "initial", cwd=self.repo)
        git("push", "-u", "origin", "main", cwd=self.repo)
        self.base_sha = git("rev-parse", "HEAD", cwd=self.repo)
        if tag:
            git("tag", version, cwd=self.repo)
            git("push", "origin", version, cwd=self.repo)
        self.handoff_dir = os.path.join(self.tmp, "handoff")
        self.summary_path = os.path.join(self.tmp, "step-summary.md")
        self.output_path = os.path.join(self.tmp, "github-output.txt")
        self.env = {
            "GITHUB_REPOSITORY": "acme/obsidian-repo",
            "GITHUB_STEP_SUMMARY": self.summary_path,
            "GITHUB_OUTPUT": self.output_path,
        }
        self.sleeps = []

    def write_config(self, version, extra="", image="ghcr.io/acme/obsidian"):
        path = os.path.join(self.repo, "obsidian", "config.yaml")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                f"name: Obsidian\nversion: {version}\nimage: {image}\n{extra}")
        return path

    def add_pr(self, number, content=None, path=None):
        if path is None:
            path = f"deps/dep-{number}.txt"
        branch = f"pr-{number}"
        git("checkout", "-B", branch, self.base_sha, cwd=self.repo)
        target = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(content if content is not None else f"FROM base:{number}\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", f"update dependency {number}", cwd=self.repo)
        sha = git("rev-parse", "HEAD", cwd=self.repo)
        git("push", "origin", f"{sha}:refs/heads/{branch}", cwd=self.repo)
        git("--git-dir=" + self.remote, "update-ref", f"refs/pull/{number}/head", sha)
        git("checkout", "-B", "main", "origin/main", cwd=self.repo)
        return sha

    def write_decision(self, action, candidates, policy=None):
        path = os.path.join(self.tmp, "decision.json")
        payload = {
            "action": action,
            "candidates": candidates,
            "policy": policy or {"ignored_checks": [], "allow_empty_checks": False},
            "reason": "test fixture",
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        self.decision_path = path
        return path

    def make_args(self, command, **overrides):
        args = argparse.Namespace(
            command=command,
            repo=self.repo,
            addon="obsidian",
            decision=getattr(self, "decision_path", None),
            base="main",
            bump="patch",
            e2e_dir="tests/e2e",
            cicd_workflow="CI/CD",
            manifest=None,
            pushed_sha=None,
            author_name="ha-app-release[bot]",
            author_email="ha-app-release[bot]@users.noreply.github.com",
            stop_point="publish",
            handoff_dir=self.handoff_dir,
            junit_xml=os.path.join(self.tmp, "junit.xml"),
        )
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def make_runner(self, command, gh=None, git_runner=None, **overrides):
        args = self.make_args(command, **overrides)
        return ReleaseRunner(
            args,
            runner=gh if gh is not None else FakeGh(),
            git=git_runner if git_runner is not None else GitRunner(),
            sleep=self.sleeps.append,
            env=self.env,
        )

    def remote_ref(self, ref):
        listing = git("ls-remote", self.remote, ref)
        return listing.split("\t")[0] if listing else ""

    def local_branch_exists(self, branch):
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", branch],
            cwd=self.repo, capture_output=True, text=True)
        return proc.returncode == 0

    def run_subcommand(self, runner):
        methods = {
            "prepare": runner.prepare,
            "publish": runner.publish,
            "finish": runner.finish,
            "verify-e2e": runner.verify_e2e,
        }
        from scripts.release_runner import ReleaseAbort
        try:
            methods[runner.args.command]()
            return 0, ""
        except ReleaseAbort as exc:
            return EXIT_ABORT, str(exc)

    def prepare_release(self, gh=None, prs=(1, 2)):
        """Run a green prepare for prs and return (gh, handoff dict)."""
        gh = gh or FakeGh()
        candidates = []
        for number in prs:
            oid = self.pr_oids[number]
            gh.view(number, oid=oid)
            candidates.append({"number": number, "headOid": oid})
        self.write_decision("release", candidates)
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        assert code == 0, f"prepare failed: {err}"
        with open(os.path.join(self.handoff_dir, "release-handoff.json"),
                  encoding="utf-8") as handle:
            handoff = json.load(handle)
        return gh, handoff


class PrepareTests(RunnerFixture, unittest.TestCase):
    def setUp(self):
        self.make_repo()
        self.pr_oids = {1: self.add_pr(1), 2: self.add_pr(2)}

    def test_release_merges_bumps_and_writes_handoff(self):
        # Given two green open candidate PRs on top of the tagged base
        gh = FakeGh()
        for number in (1, 2):
            gh.view(number, oid=self.pr_oids[number])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare runs
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then both PRs are merged with --no-ff, the version is bumped by the
        # bypass identity, and the bundle + handoff JSON are written
        self.assertEqual(code, 0, err)
        tip = git("rev-parse", RELEASE_BRANCH, cwd=self.repo)
        self.assertEqual(git("log", "-1", "--format=%s", tip, cwd=self.repo),
                         "chore: bump version up")
        self.assertEqual(git("log", "-1", "--format=%an <%ae>", tip, cwd=self.repo),
                         "ha-app-release[bot] <ha-app-release[bot]@users.noreply.github.com>")
        self.assertEqual(len(git("rev-list", "--merges", RELEASE_BRANCH,
                                  cwd=self.repo).splitlines()), 2)
        self.assertIn("version: 1.0.1",
                      git("show", f"{RELEASE_BRANCH}:obsidian/config.yaml", cwd=self.repo))
        self.assertTrue(os.path.exists(os.path.join(self.handoff_dir, "release.bundle")))
        with open(os.path.join(self.handoff_dir, "release-handoff.json"),
                  encoding="utf-8") as handle:
            handoff = json.load(handle)
        self.assertEqual(handoff["base_sha_at_prepare"], self.base_sha)
        self.assertEqual(handoff["approved_head_oids"],
                         {"1": self.pr_oids[1], "2": self.pr_oids[2]})
        self.assertEqual(len(handoff["merge_commit_oids"]), 2)
        self.assertEqual(handoff["bump_commit"], tip)
        self.assertEqual(handoff["version"], "1.0.1")
        self.assertEqual(handoff["branch"], RELEASE_BRANCH)
        # and nothing was pushed
        self.assertEqual(self.remote_ref("refs/heads/main"), self.base_sha)

    def test_merge_conflict_at_pr_k_aborts_nothing_pushed(self):
        # Given two PRs that edit the same line differently (PR 4 conflicts)
        self.pr_oids[3] = self.add_pr(3, content="FROM conflict-a\n",
                                      path="obsidian/Dockerfile")
        conflict_oid = self.add_pr(4, content="FROM conflict-b\n",
                                   path="obsidian/Dockerfile")
        self.pr_oids[4] = conflict_oid
        gh = FakeGh()
        for number in (3, 4):
            gh.view(number, oid=self.pr_oids[number])
        self.write_decision("release", [
            {"number": 3, "headOid": self.pr_oids[3]},
            {"number": 4, "headOid": conflict_oid},
        ])
        # When prepare merges oldest-first and hits the conflict at PR 4
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it aborts naming PR 4, nothing is pushed and no bundle exists
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("4", err)
        self.assertEqual(self.remote_ref("refs/heads/main"), self.base_sha)
        self.assertFalse(os.path.exists(os.path.join(self.handoff_dir, "release.bundle")))

    def test_checks_flip_red_at_reverify_aborts_before_merge(self):
        # Given a candidate whose checks are red at re-verification time
        gh = FakeGh()
        gh.view(1, oid=self.pr_oids[1], rollup=[{
            "__typename": "CheckRun", "name": "CI/CD",
            "status": "COMPLETED", "conclusion": "FAILURE"}])
        gh.view(2, oid=self.pr_oids[2])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare re-verifies
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it aborts pre-merge with no local release branch
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("1", err)
        self.assertFalse(self.local_branch_exists(RELEASE_BRANCH))

    def test_unknown_then_mergeable_proceeds(self):
        # Given a candidate whose mergeable flips UNKNOWN -> MERGEABLE
        gh = FakeGh()
        gh.pr_views[1] = [
            {"state": "OPEN", "mergeable": "UNKNOWN",
             "headRefOid": self.pr_oids[1], "statusCheckRollup": green_rollup()},
            {"state": "OPEN", "mergeable": "MERGEABLE",
             "headRefOid": self.pr_oids[1], "statusCheckRollup": green_rollup()},
        ]
        gh.view(2, oid=self.pr_oids[2])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare polls mergeable
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it proceeds after one bounded sleep and releases
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.sleeps), 1)
        self.assertEqual(len(gh.calls_for("gh", "pr", "view", "1")), 2)

    def test_unknown_past_bound_aborts(self):
        # Given a candidate stuck at mergeable UNKNOWN
        gh = FakeGh()
        gh.pr_views[1] = [{"state": "OPEN", "mergeable": "UNKNOWN",
                           "headRefOid": self.pr_oids[1],
                           "statusCheckRollup": green_rollup()}]
        gh.view(2, oid=self.pr_oids[2])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare polls mergeable past the bound
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it fails closed after exactly the bounded number of polls
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("UNKNOWN", err)
        self.assertEqual(len(gh.calls_for("gh", "pr", "view", "1")),
                         MERGEABLE_POLL_ATTEMPTS)

    def test_already_merged_candidate_skipped_as_done(self):
        # Given PR 1 already MERGED and PR 2 still open and green
        gh = FakeGh()
        gh.view(1, state="MERGED", oid=self.pr_oids[1])
        gh.view(2, oid=self.pr_oids[2])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare re-verifies
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then only PR 2 is merged and approved in the handoff
        self.assertEqual(code, 0, err)
        with open(os.path.join(self.handoff_dir, "release-handoff.json"),
                  encoding="utf-8") as handle:
            handoff = json.load(handle)
        self.assertEqual(handoff["approved_head_oids"], {"2": self.pr_oids[2]})
        self.assertEqual(len(handoff["merge_commit_oids"]), 1)

    def test_head_oid_mismatch_aborts(self):
        # Given the auto-locker moved PR 1's head after the gate pinned it
        gh = FakeGh()
        gh.view(1, oid="f" * 40)
        gh.view(2, oid=self.pr_oids[2])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare pins the verified head
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then the OID mismatch aborts before any merge
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("1", err)
        self.assertFalse(self.local_branch_exists(RELEASE_BRANCH))

    def test_token_probe_failure_zero_mutations(self):
        # Given a token without push permission
        gh = FakeGh()
        gh.push_perm = "false"
        gh.view(1, oid=self.pr_oids[1])
        self.write_decision("release", [{"number": 1, "headOid": self.pr_oids[1]}])
        # When prepare probes the token first
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it aborts before any PR view or merge
        self.assertEqual(code, EXIT_ABORT)
        self.assertEqual(gh.calls_for("gh", "pr", "view"), [])
        self.assertEqual(self.remote_ref("refs/heads/main"), self.base_sha)

    def test_resume_tag_equals_head_still_releases(self):
        # Given the previous release completed: tag V sits exactly on HEAD
        # (make_repo already tagged 1.0.0 on the base commit)
        gh = FakeGh()
        for number in (1, 2):
            gh.view(number, oid=self.pr_oids[number])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare runs the full release path
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it releases anyway (state is keyed on the tag, not HEAD equality)
        self.assertEqual(code, 0, err)
        self.assertIn("version: 1.0.1",
                      git("show", f"{RELEASE_BRANCH}:obsidian/config.yaml", cwd=self.repo))

    def test_all_candidates_merged_goes_to_finish_without_bump(self):
        # Given a stale decision whose PRs were all merged by a previous run
        # (the bump commit is already on base, version 1.0.1, untagged)
        git("checkout", "-B", "main", cwd=self.repo)
        self.write_config("1.0.1")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "chore: bump version up", cwd=self.repo)
        bump_sha = git("rev-parse", "HEAD", cwd=self.repo)
        git("push", "origin", "main", cwd=self.repo)
        gh = FakeGh()
        for number in (1, 2):
            gh.view(number, state="MERGED", oid=self.pr_oids[number])
        gh.run_list_pages = [[{"databaseId": 9, "status": "completed",
                               "conclusion": "success"}]]
        gh.package_tags = {("acme", "obsidian"): ["1.0.1"]}
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare re-verifies and finds everything already merged
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it never bumps and finishes by tagging the existing bump commit
        self.assertEqual(code, 0, err)
        self.assertEqual(git("rev-parse", "main", cwd=self.repo), bump_sha)
        self.assertEqual(git("rev-parse", "1.0.1^{commit}", cwd=self.repo), bump_sha)
        self.assertIn("refs/tags/1.0.1", git("ls-remote", self.remote))

    def test_release_action_with_missing_tag_routes_to_finish(self):
        # Given a stale decision: action release, but the current version
        # 1.0.1 is already on base without its tag (a previous publish pushed
        # but never tagged)
        self.write_config("1.0.1")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "chore: bump version up", cwd=self.repo)
        bump_sha = git("rev-parse", "HEAD", cwd=self.repo)
        git("push", "origin", "main", cwd=self.repo)
        gh = FakeGh()
        for number in (1, 2):
            gh.view(number, oid=self.pr_oids[number])
        gh.run_list_pages = [[{"databaseId": 5, "status": "completed",
                               "conclusion": "success"}]]
        gh.package_tags = {("acme", "obsidian"): ["1.0.1"]}
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare cross-checks the tag before bumping
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it finishes the pending release instead of burying it under a
        # new bump: base unchanged, tag lands on the existing bump commit
        self.assertEqual(code, 0, err)
        self.assertEqual(git("rev-parse", "main", cwd=self.repo), bump_sha)
        self.assertEqual(git("rev-parse", "1.0.1^{commit}", cwd=self.repo), bump_sha)

    def test_step_summary_written(self):
        # Given a green prepare
        gh = FakeGh()
        for number in (1, 2):
            gh.view(number, oid=self.pr_oids[number])
        self.write_decision("release", [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]},
        ])
        # When prepare succeeds
        runner = self.make_runner("prepare", gh=gh)
        code, _ = self.run_subcommand(runner)
        # Then the step summary file received a line
        self.assertEqual(code, 0)
        with open(self.summary_path, encoding="utf-8") as handle:
            self.assertIn("prepare", handle.read())


class FinishPathTests(RunnerFixture, unittest.TestCase):
    def setUp(self):
        # Given version 1.0.1 on base with its bump commit NOT at HEAD
        # (the auto-locker pushed a non-version config edit on top)
        self.make_repo(version="1.0.0")  # tags 1.0.0 on the base commit
        self.write_config("1.0.1")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "chore: bump version up", cwd=self.repo)
        self.bump_sha = git("rev-parse", "HEAD", cwd=self.repo)
        self.write_config("1.0.1", extra="description: locker touched this\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "chore(locker): touch config without version", cwd=self.repo)
        self.head_sha = git("rev-parse", "HEAD", cwd=self.repo)
        git("push", "-u", "origin", "main", cwd=self.repo)

    def green_finish_gh(self):
        gh = FakeGh()
        gh.run_list_pages = [[{"databaseId": 7, "status": "completed",
                               "conclusion": "success"}]]
        gh.package_tags = {("acme", "obsidian"): ["1.0.1"]}
        return gh

    def test_finish_tags_introducing_commit_not_head(self):
        # Given the gate says finish (tag 1.0.1 absent, bump already on base)
        self.write_decision("finish", [])
        gh = self.green_finish_gh()
        # When prepare runs the finish path
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then the bump commit that introduced 1.0.1 is tagged, not HEAD,
        # despite the newer non-version config edit on top
        self.assertEqual(code, 0, err)
        self.assertEqual(git("rev-parse", "1.0.1^{commit}", cwd=self.repo),
                         self.bump_sha)
        self.assertNotEqual(self.bump_sha, self.head_sha)
        self.assertIn("refs/tags/1.0.1", git("ls-remote", self.remote))
        self.assertEqual(git("tag", "-l", "--format=%(contents)", "1.0.1",
                             cwd=self.repo).strip(), "Finish 1.0.1")

    def test_finish_missing_images_aborts_loud_and_blocks(self):
        # Given the cicd run is green but the published image is missing
        self.write_decision("finish", [])
        gh = self.green_finish_gh()
        gh.package_tags = {}
        # When the finish path verifies images
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it aborts with a deduplicated failure issue and no tag
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("image", err.lower())
        self.assertEqual(len(gh.created_issues), 1)
        self.assertIn("<!-- ha-addon-auto-release:failure:obsidian:1.0.1 -->",
                      gh.created_issues[0]["body"])
        self.assertEqual(git("tag", "-l", "1.0.1", cwd=self.repo), "")

    def test_finish_red_cicd_aborts_loud(self):
        # Given the cicd run on the untagged bump commit is red
        self.write_decision("finish", [])
        gh = self.green_finish_gh()
        gh.run_list_pages = [[{"databaseId": 7, "status": "completed",
                               "conclusion": "failure"}]]
        # When the finish path verifies the run
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it aborts loudly and does not tag
        self.assertEqual(code, EXIT_ABORT)
        self.assertEqual(len(gh.created_issues), 1)
        self.assertEqual(git("tag", "-l", "1.0.1", cwd=self.repo), "")

    def test_finish_watch_unconfirmed_opens_no_issue(self):
        # Given the watch exits nonzero and the re-query still shows the run
        # in progress: unconfirmed is not a confirmed failure
        self.write_decision("finish", [])
        gh = self.green_finish_gh()
        gh.run_list_pages = [[{"databaseId": 7, "status": "in_progress",
                               "conclusion": None}]]
        gh.run_watch_rc = 1
        # When the finish path verifies the run
        runner = self.make_runner("prepare", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then it aborts without a failure issue and without tagging; the
        # next scheduled run re-checks
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("could not be confirmed", err)
        self.assertEqual(gh.created_issues, [])
        self.assertEqual(git("tag", "-l", "1.0.1", cwd=self.repo), "")


class PublishTests(RunnerFixture, unittest.TestCase):
    def setUp(self):
        self.make_repo()
        self.pr_oids = {1: self.add_pr(1), 2: self.add_pr(2)}
        self.gh, self.handoff = self.prepare_release()
        self.handoff_path = os.path.join(self.handoff_dir, "release-handoff.json")

    def rewrite_handoff(self, **overrides):
        self.handoff.update(overrides)
        with open(self.handoff_path, "w", encoding="utf-8") as handle:
            json.dump(self.handoff, handle)

    def move_origin_base(self):
        git("checkout", "-B", "main", "origin/main", cwd=self.repo)
        with open(os.path.join(self.repo, "locker.txt"), "w", encoding="utf-8") as h:
            h.write("locker raced\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "chore(locker): race", cwd=self.repo)
        git("push", "origin", "main", cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def green_publish_gh(self):
        gh = FakeGh()
        gh.run_list_pages = [[{"databaseId": 42, "status": "in_progress",
                               "conclusion": None}]]
        gh.package_tags = {("acme", "obsidian"): ["1.0.1"]}
        return gh

    def test_publish_pushes_once_watches_and_verifies_images(self):
        # Given a prepared bundle on a fresh runner
        gh = self.green_publish_gh()
        git_runner = GitRunner()
        # When publish runs
        runner = self.make_runner("publish", gh=gh, git_runner=git_runner)
        code, err = self.run_subcommand(runner)
        # Then exactly one push lands merges + bump, the cicd run is watched,
        # the image is verified and the pushed SHA is exported
        self.assertEqual(code, 0, err)
        pushes = [c for c in git_runner.calls if "push" in c]
        self.assertEqual(len(pushes), 1)
        self.assertEqual(self.remote_ref("refs/heads/main"), self.handoff["bump_commit"])
        self.assertEqual(gh.calls_for("gh", "run", "watch"),
                         [["gh", "run", "watch", "42", "--exit-status"]])
        api = gh.calls_for("gh", "api", "orgs/acme/packages/container/obsidian/versions")
        self.assertEqual(len(api), 1)
        with open(self.output_path, encoding="utf-8") as handle:
            self.assertIn(f"pushed_sha={self.handoff['bump_commit']}", handle.read())

    def test_base_moved_aborts_before_push(self):
        # Given the auto-locker moved origin/base after prepare
        self.move_origin_base()
        gh = self.green_publish_gh()
        git_runner = GitRunner()
        # When publish pre-verifies the bundle
        runner = self.make_runner("publish", gh=gh, git_runner=git_runner)
        code, err = self.run_subcommand(runner)
        # Then it aborts without pushing (next scheduled run re-gates)
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("moved", err)
        self.assertEqual([c for c in git_runner.calls if "push" in c], [])

    def test_push_rejection_aborts_without_rebase(self):
        # Given the remote refuses pushes to the base branch (a ruleset race
        # the pre-push checks cannot see), so the push itself is rejected
        hook = os.path.join(self.remote, "hooks", "pre-receive")
        with open(hook, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/bin/sh\n"
                "while read old new ref; do\n"
                "  if [ \"$ref\" = \"refs/heads/main\" ]; then\n"
                "    echo 'remote: base branch is protected' >&2\n"
                "    exit 1\n"
                "  fi\n"
                "done\n"
                "exit 0\n")
        os.chmod(hook, 0o755)
        gh = self.green_publish_gh()
        git_runner = GitRunner()
        # When publish pushes
        runner = self.make_runner("publish", gh=gh, git_runner=git_runner)
        code, err = self.run_subcommand(runner)
        # Then it aborts, never rebases, and origin/base is untouched
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("rejected", err.lower())
        self.assertEqual([c for c in git_runner.calls if "rebase" in c], [])
        self.assertEqual(self.remote_ref("refs/heads/main"), self.base_sha)

    def test_merge_parent_mismatch_aborts(self):
        # Given the handoff approves a head OID that is not a merge parent
        self.rewrite_handoff(approved_head_oids={
            "1": "e" * 40, "2": self.pr_oids[2]})
        gh = self.green_publish_gh()
        git_runner = GitRunner()
        # When publish verifies merge parents
        runner = self.make_runner("publish", gh=gh, git_runner=git_runner)
        code, err = self.run_subcommand(runner)
        # Then it aborts before pushing
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("approved", err)
        self.assertEqual([c for c in git_runner.calls if "push" in c], [])

    def test_bump_touching_second_file_aborts(self):
        # Given a bundle whose bump commit also touches a second file
        last_merge = self.handoff["merge_commit_oids"][-1]
        git("checkout", "-B", RELEASE_BRANCH, last_merge, cwd=self.repo)
        with open(os.path.join(self.repo, "obsidian", "config.yaml"),
                  "a", encoding="utf-8") as handle:
            handle.write("# extra\n")
        with open(os.path.join(self.repo, "notes.txt"), "w", encoding="utf-8") as handle:
            handle.write("smuggled\n")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "chore: bump version up", cwd=self.repo)
        bad_bump = git("rev-parse", "HEAD", cwd=self.repo)
        git("bundle", "create", os.path.join(self.handoff_dir, "release.bundle"),
            RELEASE_BRANCH, cwd=self.repo)
        self.rewrite_handoff(bump_commit=bad_bump)
        gh = self.green_publish_gh()
        git_runner = GitRunner()
        # When publish verifies the bump commit's file list
        runner = self.make_runner("publish", gh=gh, git_runner=git_runner)
        code, err = self.run_subcommand(runner)
        # Then it aborts before pushing
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("config.yaml", err)
        self.assertEqual([c for c in git_runner.calls if "push" in c], [])

    def test_cicd_run_never_appears_fails_without_tag(self):
        # Given no cicd run ever shows up for the pushed SHA
        gh = self.green_publish_gh()
        gh.run_list_pages = [[]]
        # When publish watches cicd
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then it fails after the bounded poll and tags nothing
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("no cicd run", err.lower())
        self.assertEqual(len(self.sleeps), CICD_APPEAR_POLL_ATTEMPTS - 1)
        self.assertEqual(git("tag", "-l", "1.0.1", cwd=self.repo), "")

    def test_red_cicd_triggers_loud_path(self):
        # Given the cicd run on the pushed SHA is red
        gh = self.green_publish_gh()
        gh.run_list_pages = [[{"databaseId": 42, "status": "completed",
                               "conclusion": "failure"}]]
        # When publish watches cicd
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then the loud path fires: failure issue + comment on each merged PR
        self.assertEqual(code, EXIT_ABORT)
        self.assertEqual(len(gh.created_issues), 1)
        marker = "<!-- ha-addon-auto-release:failure:obsidian:1.0.1 -->"
        self.assertIn(marker, gh.created_issues[0]["body"])
        self.assertIn("ha-addon-auto-release failure obsidian 1.0.1",
                      gh.created_issues[0]["title"])
        self.assertEqual(len(gh.pr_comments.get(1, [])), 1)
        self.assertEqual(len(gh.pr_comments.get(2, [])), 1)
        self.assertIn(marker, gh.pr_comments[1][0])

    def test_watch_nonzero_requery_confirms_failure_reports_loud(self):
        # Given the watch exits nonzero and the API re-query shows the run
        # really concluded in a failure class
        gh = self.green_publish_gh()
        gh.run_list_pages = [
            [{"databaseId": 42, "status": "in_progress", "conclusion": None}],
            [{"databaseId": 42, "status": "completed", "conclusion": "failure"}],
        ]
        gh.run_watch_rc = 1
        # When publish watches cicd
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then the re-query confirms the failure and the loud path fires
        self.assertEqual(code, EXIT_ABORT)
        self.assertEqual(len(gh.created_issues), 1)
        self.assertIn("<!-- ha-addon-auto-release:failure:obsidian:1.0.1 -->",
                      gh.created_issues[0]["body"])

    def test_watch_nonzero_requery_in_progress_opens_no_issue(self):
        # Given the watch exits nonzero (e.g. a network blip) and the re-query
        # still shows the run in progress: the outcome is unconfirmed
        gh = self.green_publish_gh()
        gh.run_watch_rc = 1
        # When publish watches cicd
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then it aborts without a failure report: the version-keyed dedupe
        # marker must stay free for the next run's accurate report
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("could not be confirmed", err)
        self.assertEqual(gh.created_issues, [])
        self.assertEqual(gh.pr_comments, {})

    def test_watch_nonzero_requery_error_opens_no_issue(self):
        # Given the watch exits nonzero and the re-query itself fails (rate
        # limit): the outcome stays unconfirmed
        gh = self.green_publish_gh()
        gh.run_watch_rc = 1
        gh.run_list_error_after = 1
        # When publish watches cicd
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then it aborts without a failure report
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("could not be confirmed", err)
        self.assertEqual(gh.created_issues, [])

    def test_watch_nonzero_requery_success_proceeds(self):
        # Given the watch exits nonzero but the re-query shows the run
        # actually succeeded: the API is the source of truth
        gh = self.green_publish_gh()
        gh.run_list_pages = [
            [{"databaseId": 42, "status": "in_progress", "conclusion": None}],
            [{"databaseId": 42, "status": "completed", "conclusion": "success"}],
        ]
        gh.run_watch_rc = 1
        # When publish watches cicd
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then publish proceeds to image verification and succeeds
        self.assertEqual(code, 0, err)

    def test_image_check_handles_multi_page_package_versions(self):
        # Given a package whose versions span two gh api --paginate pages
        # (gh applies --jq per page, so the raw stream is concatenated arrays)
        gh = self.green_publish_gh()
        gh.package_tags = {("acme", "obsidian"): [["0.9.0"], ["1.0.1"]]}
        # When publish verifies the image tag
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then the tag on the second page is found and publish succeeds
        self.assertEqual(code, 0, err)

    def test_arch_expansion_checks_every_arch(self):
        # Given a base whose image carries {arch} plus an arch list, so the
        # expansion is visible from the bundle tip publish verifies against
        self.make_repo(image="ghcr.io/acme/obsidian-{arch}",
                       config_extra="arch:\n  - amd64\n  - aarch64\n")
        self.pr_oids = {1: self.add_pr(1), 2: self.add_pr(2)}
        self.gh, self.handoff = self.prepare_release()
        gh = self.green_publish_gh()
        gh.package_tags = {("acme", "obsidian-amd64"): ["1.0.1"],
                           ("acme", "obsidian-aarch64"): ["1.0.1"]}
        # When publish verifies images
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then one gh api call per expanded arch
        self.assertEqual(code, 0, err)
        names = [c[2] for c in gh.calls if c[1] == "api" and "/packages/" in c[2]]
        self.assertIn("orgs/acme/packages/container/obsidian-amd64/versions", names)
        self.assertIn("orgs/acme/packages/container/obsidian-aarch64/versions", names)

    def test_arch_inline_flow_list_expands(self):
        # Given the arch list written inline: arch: [amd64, aarch64]
        self.make_repo(image="ghcr.io/acme/obsidian-{arch}",
                       config_extra="arch: [amd64, aarch64]\n")
        self.pr_oids = {1: self.add_pr(1), 2: self.add_pr(2)}
        self.gh, self.handoff = self.prepare_release()
        gh = self.green_publish_gh()
        gh.package_tags = {("acme", "obsidian-amd64"): ["1.0.1"],
                           ("acme", "obsidian-aarch64"): ["1.0.1"]}
        # When publish expands {arch}
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then the flow list is parsed and both arches are checked
        self.assertEqual(code, 0, err)
        names = [c[2] for c in gh.calls if c[1] == "api" and "/packages/" in c[2]]
        self.assertIn("orgs/acme/packages/container/obsidian-amd64/versions", names)
        self.assertIn("orgs/acme/packages/container/obsidian-aarch64/versions", names)

    def test_unparseable_arch_list_fails_closed(self):
        # Given an arch: value that is neither a block nor a flow list
        self.make_repo(image="ghcr.io/acme/obsidian-{arch}",
                       config_extra="arch: amd64\n")
        self.pr_oids = {1: self.add_pr(1), 2: self.add_pr(2)}
        self.gh, self.handoff = self.prepare_release()
        gh = self.green_publish_gh()
        # When publish verifies images
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        code, err = self.run_subcommand(runner)
        # Then it fails closed instead of silently checking amd64 only
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("arch", err)

    def test_loud_path_dedupes_across_publish_and_resume_paths(self):
        # Given the publish path reported the failure while its candidate PRs
        # were still in the gate decision
        gh = self.green_publish_gh()
        publish_runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        publish_runner.decision = {"candidates": [
            {"number": 1, "headOid": self.pr_oids[1]}]}
        publish_runner.report_failure("1.0.1", "Release 1.0.1 failed", "cicd is red")
        # When the next scheduled run resumes (action finish: the PRs already
        # merged, so the decision carries no candidates) and reports again
        resume_runner = self.make_runner("prepare", gh=gh, git_runner=GitRunner())
        resume_runner.decision = {"candidates": []}
        resume_runner.report_failure("1.0.1", "Release 1.0.1 blocked", "cicd is red")
        # Then the identity is add-on+version-stable and the issue is still
        # created exactly once (candidate OIDs must not key the identity)
        self.assertEqual(len(gh.created_issues), 1)
        self.assertIn("<!-- ha-addon-auto-release:failure:obsidian:1.0.1 -->",
                      gh.created_issues[0]["body"])

    def test_loud_path_dedupes_per_addon(self):
        # Given one add-on's failure was already reported for this version
        gh = self.green_publish_gh()
        runner_a = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        runner_a.decision = {"candidates": []}
        runner_a.report_failure("1.0.1", "Release 1.0.1 failed", "cicd is red")
        # When a second add-on in the same repo fails at the same version
        runner_b = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        runner_b.args.addon = "other"
        runner_b.decision = {"candidates": []}
        runner_b.report_failure("1.0.1", "Release 1.0.1 failed", "cicd is red")
        # Then each add-on's failure gets its own issue (no cross-addon
        # collision on the repo-wide dedupe search)
        self.assertEqual(len(gh.created_issues), 2)
        self.assertIn("failure obsidian 1.0.1", gh.created_issues[0]["title"])
        self.assertIn("failure other 1.0.1", gh.created_issues[1]["title"])

    def test_loud_path_run_twice_creates_issue_once(self):
        # Given a failure report already exists for this add-on + version
        gh = self.green_publish_gh()
        runner = self.make_runner("publish", gh=gh, git_runner=GitRunner())
        runner.decision = {"candidates": [
            {"number": 1, "headOid": self.pr_oids[1]},
            {"number": 2, "headOid": self.pr_oids[2]}]}
        # When the loud path runs twice (hourly schedule must not re-spam)
        runner.report_failure("1.0.1", "Release 1.0.1 failed", "cicd is red")
        runner.report_failure("1.0.1", "Release 1.0.1 failed", "cicd is red")
        # Then the issue is created once and each PR is commented once
        self.assertEqual(len(gh.created_issues), 1)
        self.assertEqual(len(gh.pr_comments.get(1, [])), 1)
        self.assertEqual(len(gh.pr_comments.get(2, [])), 1)
        # and dedupe searched on the searchable title token, not the HTML marker
        searches = [c for c in gh.calls if c[:3] == ["gh", "issue", "list"]]
        self.assertEqual(len(searches), 2)
        for call in searches:
            search = call[call.index("--search") + 1]
            self.assertIn("in:title", search)
            self.assertIn("ha-addon-auto-release failure obsidian 1.0.1", search)
            self.assertNotIn("<!--", search)


class FinishTests(RunnerFixture, unittest.TestCase):
    def setUp(self):
        self.make_repo(tag=False)
        self.pr_oids = {1: self.add_pr(1)}
        self.write_decision("release", [{"number": 1, "headOid": self.pr_oids[1]}])

    def test_finish_with_pushed_sha_tags_and_pushes(self):
        # Given publish succeeded and passes the pushed SHA
        pushed = self.base_sha
        # When finish runs
        runner = self.make_runner("finish", gh=FakeGh(), pushed_sha=pushed)
        code, err = self.run_subcommand(runner)
        # Then an annotated tag "Finish 1.0.0" lands on the pushed SHA and is pushed
        self.assertEqual(code, 0, err)
        self.assertEqual(git("rev-parse", "1.0.0^{commit}", cwd=self.repo), pushed)
        self.assertEqual(git("tag", "-l", "--format=%(contents)", "1.0.0",
                             cwd=self.repo).strip(), "Finish 1.0.0")
        self.assertIn("refs/tags/1.0.0", git("ls-remote", self.remote))

    def test_finish_without_pushed_sha_never_tags(self):
        # Given publish failed so the workflow passes no --pushed-sha
        git_runner = GitRunner()
        # When finish runs
        runner = self.make_runner("finish", gh=FakeGh(), git_runner=git_runner)
        code, err = self.run_subcommand(runner)
        # Then no tag argv is produced and the summary still reports
        self.assertEqual(code, 0, err)
        self.assertEqual([c for c in git_runner.calls if "tag" in c], [])
        with open(self.summary_path, encoding="utf-8") as handle:
            self.assertIn("1.0.0", handle.read())

    def test_finish_report_only_after_prepare_failure_says_prepare(self):
        # Given prepare failed (nothing was ever pushed) and finish reports
        # only, flagged by the workflow
        gh = FakeGh()
        # When finish runs with the prepare stop point
        runner = self.make_runner("finish", gh=gh, stop_point="prepare")
        code, err = self.run_subcommand(runner)
        # Then the PR comment blames prepare, not publish
        self.assertEqual(code, 0, err)
        body = gh.pr_comments[1][0]
        self.assertIn("prepare did not complete", body)
        self.assertNotIn("publish did not succeed", body)

    def test_finish_report_only_after_e2e_failure_says_e2e(self):
        # Given the e2e suite failed so publish never ran (nothing pushed)
        gh = FakeGh()
        # When finish runs with the e2e stop point
        runner = self.make_runner("finish", gh=gh, stop_point="e2e")
        code, err = self.run_subcommand(runner)
        # Then the PR comment names the e2e suite, not publish or prepare
        self.assertEqual(code, 0, err)
        body = gh.pr_comments[1][0]
        self.assertIn("e2e suite did not pass", body)
        self.assertNotIn("publish did not succeed", body)
        self.assertNotIn("prepare did not complete", body)

    def test_finish_report_only_after_publish_failure_says_publish(self):
        # Given prepare and e2e succeeded but publish failed, so finish
        # reports only
        gh = FakeGh()
        # When finish runs with the default publish stop point
        runner = self.make_runner("finish", gh=gh)
        code, err = self.run_subcommand(runner)
        # Then the PR comment blames publish
        self.assertEqual(code, 0, err)
        body = gh.pr_comments[1][0]
        self.assertIn("publish did not succeed", body)
        self.assertNotIn("prepare did not complete", body)

    def test_finish_sees_tags_that_exist_only_on_the_remote(self):
        # Given the version's tag exists only on the remote (fresh runner)
        git("--git-dir=" + self.remote, "update-ref", "refs/tags/1.0.0",
            self.base_sha)
        git_runner = GitRunner()
        # When finish runs
        runner = self.make_runner("finish", gh=FakeGh(), git_runner=git_runner,
                                  pushed_sha=self.base_sha)
        code, err = self.run_subcommand(runner)
        # Then the fetch surfaces the remote tag and it is never recreated
        self.assertEqual(code, 0, err)
        self.assertTrue(any("fetch" in call for call in git_runner.calls))
        self.assertEqual([c for c in git_runner.calls if "tag" in c], [])
        self.assertEqual(git("rev-parse", "1.0.0^{commit}", cwd=self.repo),
                         self.base_sha)

    def test_finish_existing_tag_is_never_moved(self):
        # Given the version's tag already exists on another commit
        git("tag", "1.0.0", cwd=self.repo)
        original = git("rev-parse", "1.0.0^{commit}", cwd=self.repo)
        # When finish runs with a different pushed SHA
        runner = self.make_runner("finish", gh=FakeGh(), pushed_sha=self.pr_oids[1])
        code, _ = self.run_subcommand(runner)
        # Then the existing tag is left exactly where it is
        self.assertEqual(code, 0)
        self.assertEqual(git("rev-parse", "1.0.0^{commit}", cwd=self.repo), original)


class VerifyE2eTests(RunnerFixture, unittest.TestCase):
    def setUp(self):
        self.make_repo()

    def write_manifest(self, features=("ingress",), deps=("mysql",)):
        path = os.path.join(self.tmp, "manifest.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"features": list(features), "external_deps": list(deps)},
                      handle)
        return path

    def run_verify(self, junit, manifest=None, e2e_dir="tests/e2e", rc=0,
                   junit_xml=None):
        if e2e_dir is not None:
            os.makedirs(os.path.join(self.repo, e2e_dir), exist_ok=True)
        pytest_stub = FakePytest(junit, rc=rc)
        args = self.make_args("verify-e2e", manifest=manifest,
                              e2e_dir=e2e_dir if e2e_dir else "tests/e2e",
                              junit_xml=junit_xml or os.path.join(self.tmp,
                                                                   "junit.xml"))
        runner = ReleaseRunner(args, runner=pytest_stub, git=GitRunner(),
                               sleep=self.sleeps.append, env=self.env)
        from scripts.release_runner import ReleaseAbort
        try:
            runner.verify_e2e()
            return 0, ""
        except ReleaseAbort as exc:
            return EXIT_ABORT, str(exc)

    def test_e2e_dir_missing_exits_20(self):
        # Given the add-on has no e2e suite at all
        # When verify-e2e runs
        code, err = self.run_verify("<testsuites/>", e2e_dir=None)
        # Then it fails closed demanding the suite be implemented first
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("implement the e2e suite first", err)

    def test_all_passed_proceeds(self):
        # Given a junit report where every test passed and covers the manifest
        junit = junit_xml([
            ("test_ingress", "passed", [("feature", "ingress")]),
            ("test_mysql", "passed", [("external_dep", "mysql")]),
        ])
        # When verify-e2e parses it
        code, err = self.run_verify(junit, manifest=self.write_manifest())
        # Then verification passes
        self.assertEqual(code, 0, err)

    def test_one_skipped_fails(self):
        # Given one skipped test (e.g. HA_APP_E2E unset silently skipping)
        junit = junit_xml([
            ("test_ingress", "passed", [("feature", "ingress")]),
            ("test_mysql", "skipped", [("external_dep", "mysql")]),
        ])
        # When verify-e2e parses it
        code, err = self.run_verify(junit, manifest=self.write_manifest())
        # Then skipped tests are never verification
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("skip", err.lower())

    def test_zero_collected_fails(self):
        # Given a junit report with no tests at all
        # When verify-e2e parses it
        code, err = self.run_verify("<testsuites><testsuite name=\"pytest\" "
                                    "tests=\"0\"/></testsuites>")
        # Then zero collected is a failure
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("zero", err.lower())

    def test_manifest_key_uncovered_fails(self):
        # Given a manifest key no passed test covers
        junit = junit_xml([
            ("test_ingress", "passed", [("feature", "ingress")]),
        ])
        # When verify-e2e matches properties against the manifest
        code, err = self.run_verify(junit, manifest=self.write_manifest(deps=("mysql",)))
        # Then the uncovered key aborts
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("mysql", err)

    def test_key_covered_only_by_skipped_test_fails(self):
        # Given the only test carrying a manifest key is an xfail (skipped)
        junit = junit_xml([
            ("test_ingress", "passed", [("feature", "ingress")]),
            ("test_mysql", "xfail", [("external_dep", "mysql")]),
        ])
        # When verify-e2e counts coverage
        code, err = self.run_verify(junit, manifest=self.write_manifest(deps=("mysql",)))
        # Then xfail/skipped never counts as a covering pass
        self.assertEqual(code, EXIT_ABORT)

    def test_junit_parent_dir_is_created(self):
        # Given the junit report path lives in a directory that does not exist
        # on the e2e runner (e.g. the default under the handoff dir)
        junit = junit_xml([("test_ingress", "passed", [("feature", "ingress")])])
        path = os.path.join(self.tmp, "no-such-dir", "junit.xml")
        # When verify-e2e runs
        code, err = self.run_verify(junit, junit_xml=path)
        # Then the parent directory is created and verification proceeds
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.exists(path))

    def test_pytest_failure_fails(self):
        # Given pytest itself exits nonzero
        junit = junit_xml([("test_ingress", "failure", [("feature", "ingress")])])
        # When verify-e2e runs
        code, err = self.run_verify(junit, rc=1)
        # Then the real failure aborts
        self.assertEqual(code, EXIT_ABORT)
        self.assertIn("failed", err.lower())


class CliTests(RunnerFixture, unittest.TestCase):
    def test_missing_decision_aborts_with_20(self):
        # Given prepare is invoked without a decision file
        self.make_repo()
        # When the CLI runs
        code = main(["prepare", "--repo", self.repo, "--addon", "obsidian",
                     "--base", "main"])
        # Then it exits 20 with the stop point on stderr
        self.assertEqual(code, EXIT_ABORT)


if __name__ == "__main__":
    unittest.main()
