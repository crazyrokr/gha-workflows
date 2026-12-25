"""Tests for scripts.release_gate - the Renovate auto-release decision gate.

Fixtures mirror real shapes observed in ha-obsidian: Renovate-as-GitHub-App
author (app/renovate), suffix image tags (v1.15.1-ls154), docker-lock.json
keys, CheckRun/StatusContext rollup entries and the 4-column Renovate body
table with markdown-linked Package cells.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

from scripts.release_gate import decide, main

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

GREEN_CHECK = {
    "__typename": "CheckRun",
    "name": "Pin Docker Images",
    "status": "COMPLETED",
    "conclusion": "SUCCESS",
    "workflowName": "CI/CD",
}

OBSIDIAN = "lscr.io/linuxserver/obsidian"
JELLYFIN = "lscr.io/linuxserver/jellyfin"
OLD_REF = f"{OBSIDIAN}:v1.15.1-ls154@sha256:aaaa"
NEW_REF = f"{OBSIDIAN}:v1.15.1-ls156@sha256:bbbb"
J_OLD_REF = f"{JELLYFIN}:v1.2.3-ls4@sha256:dddd"
J_NEW_REF = f"{JELLYFIN}:v1.2.4-ls5@sha256:eeee"


def dockerfile_diff(old_ref, new_ref, path="obsidian/Dockerfile"):
    return (
        f"diff --git a/{path} b/{path}\n"
        "index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1,3 +1,3 @@\n"
        " # syntax=docker/dockerfile:1\n"
        f"-FROM {old_ref}\n"
        f"+FROM {new_ref}\n"
        " RUN echo hello\n"
    )


def lock_diff(old_refs, new_refs):
    removed = "".join(f'-  "{r}": "sha256:{r.rsplit("sha256:", 1)[1]}"\n' for r in old_refs)
    added = "".join(f'+  "{r}": "sha256:{r.rsplit("sha256:", 1)[1]}"\n' for r in new_refs)
    return (
        "diff --git a/.github/docker-lock.json b/.github/docker-lock.json\n"
        "index 3333333..4444444 100644\n"
        "--- a/.github/docker-lock.json\n"
        "+++ b/.github/docker-lock.json\n"
        "@@ -1,4 +1,4 @@\n"
        " {\n"
        f"{removed}{added}"
        " }\n"
    )


def default_diff():
    return dockerfile_diff(OLD_REF, NEW_REF) + lock_diff([OLD_REF], [NEW_REF])


def real_lock_diff(removed_lines, added_lines):
    """Lock hunk in the real docker-lock.json shape: 'image:tag' keys, digest values."""
    removed = "".join(f"-{line}\n" for line in removed_lines)
    added = "".join(f"+{line}\n" for line in added_lines)
    return (
        "diff --git a/.github/docker-lock.json b/.github/docker-lock.json\n"
        "index 77e848f..194ac79 100644\n"
        "--- a/.github/docker-lock.json\n"
        "+++ b/.github/docker-lock.json\n"
        "@@ -1,4 +1,5 @@\n"
        " {\n"
        f"{removed}{added}"
        " }\n"
    )


# Verbatim lock+Dockerfile hunks from `gh pr diff 36 --repo crazyrokr/ha-obsidian`:
# the tag bump re-adds the v154 line (only delta: trailing comma) and adds v156,
# so one logical change yields one removed and two added ref lines for one repo.
REAL_PR36_DIFF = (
    "diff --git a/.github/docker-lock.json b/.github/docker-lock.json\n"
    "index 77e848f..194ac79 100644\n"
    "--- a/.github/docker-lock.json\n"
    "+++ b/.github/docker-lock.json\n"
    "@@ -1,4 +1,5 @@\n"
    " {\n"
    '   "lscr.io/linuxserver/obsidian:v1.15.1-ls153": "sha256:de6f29048621ee475bf14a7554eabf4799d83b2181566a4fdc9f58c009d6a1dc",\n'
    '-  "lscr.io/linuxserver/obsidian:v1.15.1-ls154": "sha256:b46ff12bcb8a63900700265bb995f0e2e17f618a1afecabf6c217da13c6e9a84"\n'
    '+  "lscr.io/linuxserver/obsidian:v1.15.1-ls154": "sha256:b46ff12bcb8a63900700265bb995f0e2e17f618a1afecabf6c217da13c6e9a84",\n'
    '+  "lscr.io/linuxserver/obsidian:v1.15.1-ls156": "sha256:de893836695a2233d2902c110dfff5980ca3d981f67c9425e901257135677803"\n'
    " }\n"
    "\\ No newline at end of file\n"
    "diff --git a/obsidian/Dockerfile b/obsidian/Dockerfile\n"
    "index 373ad71..278b26f 100644\n"
    "--- a/obsidian/Dockerfile\n"
    "+++ b/obsidian/Dockerfile\n"
    "@@ -1,4 +1,4 @@\n"
    "-FROM lscr.io/linuxserver/obsidian:v1.15.1-ls154@sha256:b46ff12bcb8a63900700265bb995f0e2e17f618a1afecabf6c217da13c6e9a84\n"
    "+FROM lscr.io/linuxserver/obsidian:v1.15.1-ls156@sha256:de893836695a2233d2902c110dfff5980ca3d981f67c9425e901257135677803\n"
    " \n"
    " RUN mkdir /share\n"
    " COPY root /\n"
)


def renovate_body(packages):
    rows = "".join(
        f"| [{p}](https://redirect.github.com/linuxserver/example) | final | patch "
        f"| `v1.15.1-ls154` -> `v1.15.1-ls156` |\n"
        for p in packages
    )
    return (
        "This PR contains the following updates:\n\n"
        "| Package | Type | Update | Change |\n"
        "|---|---|---|---|\n"
        f"{rows}"
    )


def make_pr(**overrides):
    pr = {
        "number": 1,
        "author": {"is_bot": True, "login": "app/renovate"},
        "title": "Update dependency lscr.io/linuxserver/obsidian to v1.15.1-ls156",
        "body": renovate_body([OBSIDIAN]),
        "baseRefName": "main",
        "headRefName": "renovate/linuxserver-obsidian-1.x",
        "headRefOid": "0" * 40,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [dict(GREEN_CHECK)],
        "files": ["obsidian/Dockerfile", ".github/docker-lock.json"],
        "diff": default_diff(),
        "createdAt": "2026-12-01T00:00:00Z",
    }
    pr.update(overrides)
    return pr


def run_decide(prs, **overrides):
    kwargs = {
        "regex": r"^lscr\.io/linuxserver/obsidian$",
        "min_count": 1,
        "addon": "obsidian",
        "base_branch": "main",
        "current_version": "1.0.1",
        "tag_exists": True,
    }
    kwargs.update(overrides)
    return decide(prs, **kwargs)


def class_of(result, number):
    for entry in result["classification"]:
        if entry["number"] == number:
            return entry["class"]
    raise AssertionError(f"PR {number} missing from classification")


class ActionDecisionTests(unittest.TestCase):
    def test_release_when_candidates_meet_min_count(self):
        # Given two green eligible PRs and min-count 2
        prs = [make_pr(number=1), make_pr(number=2, headRefOid="1" * 40)]
        # When the gate decides
        result = run_decide(prs, min_count=2)
        # Then it releases with both candidates
        self.assertEqual(result["action"], "release")
        self.assertEqual([c["number"] for c in result["candidates"]], [1, 2])

    def test_none_when_candidates_below_min_count(self):
        # Given one green eligible PR and min-count 2
        # When the gate decides
        result = run_decide([make_pr()], min_count=2)
        # Then nothing happens
        self.assertEqual(result["action"], "none")
        self.assertEqual(len(result["candidates"]), 1)

    def test_blocked_eligible_pr_prevents_release(self):
        # Given one candidate and one eligible-but-red PR, min-count already met
        prs = [
            make_pr(number=1),
            make_pr(number=2, statusCheckRollup=[
                {"__typename": "CheckRun", "name": "CI", "status": "COMPLETED",
                 "conclusion": "FAILURE"}]),
        ]
        # When the gate decides
        result = run_decide(prs, min_count=1)
        # Then the red eligible PR blocks the release
        self.assertEqual(result["action"], "none")
        self.assertEqual(class_of(result, 2), "blocked")

    def test_ineligible_red_pr_does_not_block(self):
        # Given one candidate and one red PR that is ineligible (major update)
        prs = [
            make_pr(number=1),
            make_pr(
                number=2,
                diff=dockerfile_diff(
                    f"{OBSIDIAN}:v1.15.1-ls154@sha256:aaaa",
                    f"{OBSIDIAN}:v2.0.0-ls200@sha256:cccc"),
                statusCheckRollup=[
                    {"__typename": "CheckRun", "name": "CI", "status": "COMPLETED",
                     "conclusion": "FAILURE"}],
            ),
        ]
        # When the gate decides
        result = run_decide(prs, min_count=1)
        # Then the ineligible PR does not block and the release proceeds
        self.assertEqual(class_of(result, 2), "ineligible")
        self.assertEqual(result["action"], "release")

    def test_conflicting_mergeable_blocks(self):
        # Given a PR GitHub reports as CONFLICTING
        prs = [make_pr(number=1), make_pr(number=2, mergeable="CONFLICTING")]
        # When the gate decides
        result = run_decide(prs, min_count=1)
        # Then the release is blocked
        self.assertEqual(class_of(result, 2), "blocked")
        self.assertEqual(result["action"], "none")

    def test_unknown_mergeable_blocks(self):
        # Given a PR GitHub has not computed mergeability for
        prs = [make_pr(number=1), make_pr(number=2, mergeable="UNKNOWN")]
        # When the gate decides
        result = run_decide(prs, min_count=1)
        # Then the release is blocked
        self.assertEqual(class_of(result, 2), "blocked")
        self.assertEqual(result["action"], "none")

    def test_candidates_sorted_oldest_first(self):
        # Given two candidates where the lower number is newer
        prs = [
            make_pr(number=1, createdAt="2026-12-05T00:00:00Z", headRefOid="1" * 40),
            make_pr(number=2, createdAt="2026-12-01T00:00:00Z", headRefOid="2" * 40),
        ]
        # When the gate decides
        result = run_decide(prs, min_count=2)
        # Then candidates are ordered by createdAt ascending
        self.assertEqual([c["number"] for c in result["candidates"]], [2, 1])
        self.assertEqual(result["candidates"][0]["headOid"], "2" * 40)

    def test_finish_when_tag_absent_with_zero_candidates(self):
        # Given no open PRs at all and the current version has no tag
        # (the post-failed-publish state)
        # When the gate decides
        result = run_decide([], tag_exists=False)
        # Then it resumes by finishing
        self.assertEqual(result["action"], "finish")
        self.assertEqual(result["candidates"], [])

    def test_finish_precedes_release_when_tag_absent(self):
        # Given enough candidates but the current version tag is missing
        # When the gate decides
        result = run_decide([make_pr()], tag_exists=False)
        # Then finish wins over release
        self.assertEqual(result["action"], "finish")


class ScopeTests(unittest.TestCase):
    def test_author_app_form_matches_default_bot_form(self):
        # Given a Renovate-as-GitHub-App author and the default --author
        # When the gate decides with default author renovate[bot]
        result = run_decide([make_pr(author={"is_bot": True, "login": "app/renovate"})])
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_author_plain_string_accepted(self):
        # Given a plain-string author value
        # When the gate decides
        result = run_decide([make_pr(author="renovate[bot]")])
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_author_mismatch_out_of_scope(self):
        # Given a PR authored by a human
        # When the gate decides
        result = run_decide([make_pr(author={"login": "someone"})])
        # Then it is out of scope and nothing releases
        self.assertEqual(class_of(result, 1), "out_of_scope")
        self.assertEqual(result["action"], "none")

    def test_base_branch_develop_excluded(self):
        # Given a Renovate PR targeting develop instead of main
        # When the gate decides
        result = run_decide([make_pr(baseRefName="develop")])
        # Then it is out of scope
        self.assertEqual(class_of(result, 1), "out_of_scope")


class IneligibleTests(unittest.TestCase):
    def test_files_list_truncated_at_100(self):
        # Given a PR whose files list hits the gh 100-entry cap
        files = ["obsidian/Dockerfile"] + [f"obsidian/f{i}.txt" for i in range(99)]
        # When the gate decides
        result = run_decide([make_pr(files=files)])
        # Then the PR is ineligible (unknown full file set) and not a candidate
        self.assertEqual(class_of(result, 1), "ineligible")
        self.assertEqual(result["action"], "none")

    def test_partial_match_grouped_pr_ineligible_not_blocking(self):
        # Given a grouped PR where one dependency matches the regex and one does not
        grouped = make_pr(
            number=2,
            diff=dockerfile_diff(OLD_REF, NEW_REF)
            + lock_diff([OLD_REF, J_OLD_REF], [NEW_REF, J_NEW_REF]),
            body=renovate_body([OBSIDIAN, JELLYFIN]),
        )
        # When the gate decides alongside a clean candidate
        result = run_decide([make_pr(number=1), grouped], min_count=1)
        # Then the grouped PR is ineligible and does not block the candidate
        self.assertEqual(class_of(result, 2), "ineligible")
        self.assertEqual(result["action"], "release")

    def test_major_update_excluded_by_default_types(self):
        # Given a major upstream bump and the default allowed update types
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:aaaa",
            f"{OBSIDIAN}:v2.0.0-ls200@sha256:cccc"))
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is ineligible
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_major_update_allowed_when_configured(self):
        # Given the same major bump with major explicitly allowed
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:aaaa",
            f"{OBSIDIAN}:v2.0.0-ls200@sha256:cccc"))
        # When the gate decides
        result = run_decide([pr], allowed_update_types=("digest", "patch", "minor", "major"))
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_non_image_ref_change_in_dockerfile_ineligible(self):
        # Given a Dockerfile change that is not an image reference change
        pr = make_pr(diff=(
            "diff --git a/obsidian/Dockerfile b/obsidian/Dockerfile\n"
            "index 1111111..2222222 100644\n"
            "--- a/obsidian/Dockerfile\n"
            "+++ b/obsidian/Dockerfile\n"
            "@@ -1 +1 @@\n"
            "-RUN echo old\n"
            "+RUN echo new\n"
        ))
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is ineligible
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_table_diff_disagreement_ineligible(self):
        # Given a body table naming a package the diff does not change
        pr = make_pr(body=renovate_body([JELLYFIN]))
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is ineligible
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_table_inside_details_ignored(self):
        # Given a body whose only table sits inside a <details> block
        pr = make_pr(body=(
            "Updates available.\n\n"
            "<details>\n<summary>More</summary>\n\n"
            f"{renovate_body([OBSIDIAN])}"
            "</details>\n"
        ))
        # When the gate decides
        result = run_decide([pr])
        # Then the details table is ignored and the PR is ineligible (no table)
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_first_table_only_used_when_details_hold_decoy(self):
        # Given a real table before <details> and a decoy table inside it
        pr = make_pr(body=(
            renovate_body([OBSIDIAN])
            + "\n<details>\n<summary>Notes</summary>\n\n"
            + renovate_body([JELLYFIN])
            + "</details>\n"
        ))
        # When the gate decides
        result = run_decide([pr])
        # Then only the first table counts and the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_real_renovate_arrow_in_table_accepted(self):
        # Given a table whose Change column uses the real U+2192 arrow
        arrow = "\u2192"
        pr = make_pr(body=(
            "| Package | Type | Update | Change |\n"
            "|---|---|---|---|\n"
            f"| [{OBSIDIAN}](https://redirect.github.com/linuxserver/example) "
            f"| final | patch | `v1.15.1-ls154` {arrow} `v1.15.1-ls156` |\n"))
        # When the gate decides
        result = run_decide([pr])
        # Then the non-ASCII arrow in the body does not break table parsing
        self.assertEqual(class_of(result, 1), "candidate")

    def test_package_cell_with_source_link_suffix_accepted(self):
        # Given a Package cell in the verbatim real PR crazyrokr/ha-obsidian#36
        # form: the package link followed by a "([source](...))" link
        arrow = "\u2192"
        pr = make_pr(body=(
            "| Package | Type | Update | Change |\n"
            "|---|---|---|---|\n"
            f"| [{OBSIDIAN}](https://redirect.github.com/linuxserver/docker-obsidian/packages) "
            f"([source](https://redirect.github.com/linuxserver/docker-obsidian)) "
            f"| final | patch | `v1.15.1-ls154` {arrow} `v1.15.1-ls156` |\n"))
        # When the gate decides
        result = run_decide([pr])
        # Then only the first link's text is the package name (R15)
        self.assertEqual(class_of(result, 1), "candidate")

    def test_plain_text_package_cell_stripped_and_matched(self):
        # Given a table whose Package cell is plain text (no markdown link)
        pr = make_pr(body=(
            "| Package | Type | Update | Change |\n"
            "|---|---|---|---|\n"
            f"| {OBSIDIAN} | final | patch | `v1.15.1-ls154` -> `v1.15.1-ls156` |\n"
        ))
        # When the gate decides
        result = run_decide([pr])
        # Then the markdown-link stripping does not break matching
        self.assertEqual(class_of(result, 1), "candidate")

    def test_allowlist_tests_dockerfile_excluded(self):
        # Given a change to tests/Dockerfile (outside the allowlist)
        pr = make_pr(diff=dockerfile_diff(OLD_REF, NEW_REF, path="tests/Dockerfile"),
                     files=["tests/Dockerfile"])
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is ineligible
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_allowlist_other_addon_config_excluded(self):
        # Given a change to another add-on's config.yaml
        pr = make_pr(diff=(
            "diff --git a/other-addon/config.yaml b/other-addon/config.yaml\n"
            "index 1111111..2222222 100644\n"
            "--- a/other-addon/config.yaml\n"
            "+++ b/other-addon/config.yaml\n"
            "@@ -1 +1 @@\n"
            "-image: ghcr.io/owner/other:1.0.0\n"
            "+image: ghcr.io/owner/other:1.0.1\n"
        ), files=["other-addon/config.yaml"])
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is ineligible
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_unparseable_version_ineligible(self):
        # Given an image tag whose numeric prefix cannot be parsed
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:nightly-2024@sha256:aaaa",
            f"{OBSIDIAN}:nightly-2025@sha256:bbbb"))
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is ineligible (fail closed)
        self.assertEqual(class_of(result, 1), "ineligible")


class DockerLockNetChangeTests(unittest.TestCase):
    """R14: docker-lock.json hunks pair per repo by net change, not per line."""

    def test_real_pr36_comma_churn_pair_is_candidate(self):
        # Given the verbatim PR crazyrokr/ha-obsidian#36 diff: the lock hunk
        # re-adds the v154 line (comma-only delta) and adds v156; the Dockerfile
        # bumps v154 -> v156 with the same digests
        pr = make_pr(diff=REAL_PR36_DIFF, body=renovate_body([OBSIDIAN]))
        # When the gate decides
        result = run_decide([pr])
        # Then the comma churn cancels and the net pair makes it a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_lock_comma_only_churn_contributes_no_dependency(self):
        # Given a lock hunk whose only change is a moved trailing comma
        churn = real_lock_diff(
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa"'],
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa",'])
        pr = make_pr(diff=churn, files=[".github/docker-lock.json"])
        # When the gate decides
        result = run_decide([pr])
        # Then nothing net changed: no dependency contributed (not ineligible)
        self.assertEqual(class_of(result, 1), "out_of_scope")

    def test_lock_churn_alongside_dockerfile_pair_is_candidate(self):
        # Given the comma-only lock churn plus a real Dockerfile bump
        churn = real_lock_diff(
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa"'],
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa",'])
        pr = make_pr(diff=dockerfile_diff(OLD_REF, NEW_REF) + churn)
        # When the gate decides
        result = run_decide([pr])
        # Then the Dockerfile pair carries the dependency and churn cancels
        self.assertEqual(class_of(result, 1), "candidate")

    def test_lock_net_pair_agrees_with_dockerfile_pair(self):
        # Given a lock hunk replacing v154 with v156 (digests in JSON values)
        # and the identical pair in the Dockerfile
        lock = real_lock_diff(
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa"'],
            [f'  "{OBSIDIAN}:v1.15.1-ls156": "sha256:bbbb"'])
        pr = make_pr(diff=dockerfile_diff(OLD_REF, NEW_REF) + lock)
        # When the gate decides
        result = run_decide([pr])
        # Then the net lock pair agrees with the Dockerfile pair: candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_lock_net_pair_contradicts_dockerfile_pair_ineligible(self):
        # Given the Dockerfile bumps v154 -> v156 but the lock's net pair is v154 -> v157
        lock = real_lock_diff(
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa"'],
            [f'  "{OBSIDIAN}:v1.15.1-ls157": "sha256:cccc"'])
        pr = make_pr(diff=dockerfile_diff(OLD_REF, NEW_REF) + lock)
        # When the gate decides
        result = run_decide([pr])
        # Then the cross-file conflict fails closed
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_lock_two_net_changes_one_repo_ineligible(self):
        # Given one removed line and two genuinely new lines for the same repo
        lock = real_lock_diff(
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa"'],
            [f'  "{OBSIDIAN}:v1.15.1-ls155": "sha256:cccc"',
             f'  "{OBSIDIAN}:v1.15.1-ls156": "sha256:bbbb"'])
        pr = make_pr(diff=lock, files=[".github/docker-lock.json"])
        # When the gate decides
        result = run_decide([pr])
        # Then the ambiguous net change fails closed
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_lock_added_line_without_removal_ineligible(self):
        # Given a net added line with no net removal (ambiguous pairing)
        lock = real_lock_diff([], [f'  "{JELLYFIN}:v1.2.3-ls4": "sha256:dddd"'])
        pr = make_pr(diff=lock, files=[".github/docker-lock.json"])
        # When the gate decides
        result = run_decide([pr])
        # Then the unpaired net addition fails closed
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_lock_digest_only_change_pairs_as_digest_update(self):
        # Given the same key with a changed digest value: (repo, tag, digest)
        # identity means this does NOT cancel to a no-op
        lock = real_lock_diff(
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:aaaa"'],
            [f'  "{OBSIDIAN}:v1.15.1-ls154": "sha256:bbbb"'])
        pr = make_pr(diff=lock, files=[".github/docker-lock.json"])
        # When the gate decides with only digest allowed
        result = run_decide([pr], allowed_update_types=("digest",))
        # Then it pairs as a digest update
        self.assertEqual(class_of(result, 1), "candidate")


class UpdateTypeTests(unittest.TestCase):
    def test_digest_update_same_tag_new_digest(self):
        # Given a same-tag digest-only bump
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:aaaa",
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:bbbb"))
        # When the gate decides with digest allowed (default)
        result = run_decide([pr])
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_digest_update_excluded_when_not_allowed(self):
        # Given a digest-only bump with digest not in the allowed types
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:aaaa",
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:bbbb"))
        # When the gate decides
        result = run_decide([pr], allowed_update_types=("patch", "minor"))
        # Then the PR is ineligible
        self.assertEqual(class_of(result, 1), "ineligible")

    def test_suffix_only_bump_is_patch(self):
        # Given v1.15.1-ls153 -> v1.15.1-ls154 (same numeric prefix, new suffix)
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:v1.15.1-ls153@sha256:aaaa",
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:bbbb"))
        # When the gate decides with patch allowed
        result = run_decide([pr], allowed_update_types=("patch",))
        # Then it classifies as patch and is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_minor_bump_with_suffix(self):
        # Given v1.15.1-ls154 -> v1.16.0-ls160
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:v1.15.1-ls154@sha256:aaaa",
            f"{OBSIDIAN}:v1.16.0-ls160@sha256:cccc"))
        # When the gate decides with minor allowed
        result = run_decide([pr], allowed_update_types=("minor",))
        # Then it classifies as minor and is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_dockerhub_official_minor_bump(self):
        # Given a Docker Hub official image bump python:3.12 -> python:3.13
        pr = make_pr(diff=dockerfile_diff("python:3.12", "python:3.13"),
                     body=renovate_body(["python"]))
        # When the gate decides with only minor allowed
        result = run_decide([pr], regex=r"^python$", allowed_update_types=("minor",))
        # Then it classifies as minor and releases
        self.assertEqual(class_of(result, 1), "candidate")
        self.assertEqual(result["action"], "release")

    def test_dockerhub_official_digest_only_bump(self):
        # Given alpine:3.19 with a digest-only change
        pr = make_pr(diff=dockerfile_diff("alpine:3.19@sha256:aaaa", "alpine:3.19@sha256:bbbb"),
                     body=renovate_body(["alpine"]))
        # When the gate decides with only digest allowed
        result = run_decide([pr], regex=r"^alpine$", allowed_update_types=("digest",))
        # Then it classifies as digest and is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_platform_flag_from_line_parsed(self):
        # Given a FROM line carrying a --platform flag
        pr = make_pr(diff=(
            "diff --git a/obsidian/Dockerfile b/obsidian/Dockerfile\n"
            "index 1111111..2222222 100644\n"
            "--- a/obsidian/Dockerfile\n"
            "+++ b/obsidian/Dockerfile\n"
            "@@ -1 +1 @@\n"
            f"-FROM --platform=$BUILDPLATFORM {OLD_REF}\n"
            f"+FROM --platform=$BUILDPLATFORM {NEW_REF}\n"))
        # When the gate decides
        result = run_decide([pr])
        # Then the flag token is skipped and the image ref parsed
        self.assertEqual(class_of(result, 1), "candidate")

    def test_patch_component_bump(self):
        # Given v1.15.1 -> v1.15.2 (numeric patch component up)
        pr = make_pr(diff=dockerfile_diff(
            f"{OBSIDIAN}:v1.15.1@sha256:aaaa",
            f"{OBSIDIAN}:v1.15.2@sha256:bbbb"))
        # When the gate decides with patch allowed
        result = run_decide([pr], allowed_update_types=("patch",))
        # Then it classifies as patch
        self.assertEqual(class_of(result, 1), "candidate")


class ChecksTests(unittest.TestCase):
    def test_status_context_success_is_green(self):
        # Given a rollup with a successful StatusContext
        pr = make_pr(statusCheckRollup=[
            {"__typename": "StatusContext", "context": "renovate/stability-days",
             "state": "SUCCESS"}])
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_status_context_pending_blocks(self):
        # Given a pending renovate/stability-days StatusContext and no ignores
        pr = make_pr(number=2, statusCheckRollup=[
            {"__typename": "StatusContext", "context": "renovate/stability-days",
             "state": "PENDING"}])
        # When the gate decides
        result = run_decide([make_pr(number=1), pr], min_count=1)
        # Then the PR is blocked and the release does not proceed
        self.assertEqual(class_of(result, 2), "blocked")
        self.assertEqual(result["action"], "none")

    def test_ignored_checks_prefix_allows_pending(self):
        # Given the same pending context covered by --ignored-checks
        pr = make_pr(statusCheckRollup=[
            {"__typename": "StatusContext", "context": "renovate/stability-days",
             "state": "PENDING"}])
        # When the gate decides with the prefix ignored
        result = run_decide([pr], ignored_checks=("renovate/stability-days",))
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_skipped_and_neutral_checkruns_are_green(self):
        # Given CheckRuns concluding SKIPPED and NEUTRAL
        pr = make_pr(statusCheckRollup=[
            {"__typename": "CheckRun", "name": "A", "status": "COMPLETED",
             "conclusion": "SKIPPED"},
            {"__typename": "CheckRun", "name": "B", "status": "COMPLETED",
             "conclusion": "NEUTRAL"},
        ])
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")

    def test_in_progress_checkrun_blocks(self):
        # Given a still-running CheckRun
        pr = make_pr(statusCheckRollup=[
            {"__typename": "CheckRun", "name": "CI", "status": "IN_PROGRESS",
             "conclusion": None}])
        # When the gate decides
        result = run_decide([pr])
        # Then the PR is blocked
        self.assertEqual(class_of(result, 1), "blocked")

    def test_empty_rollup_blocks_by_default(self):
        # Given a PR with no checks reported and no --allow-empty-checks
        # When the gate decides
        result = run_decide([make_pr(statusCheckRollup=[])])
        # Then the PR is blocked (fail closed)
        self.assertEqual(class_of(result, 1), "blocked")

    def test_empty_rollup_allowed_with_flag(self):
        # Given the same PR with --allow-empty-checks
        # When the gate decides
        result = run_decide([make_pr(statusCheckRollup=[])], allow_empty_checks=True)
        # Then the PR is a candidate
        self.assertEqual(class_of(result, 1), "candidate")


class OutputContractTests(unittest.TestCase):
    def test_classification_lists_every_open_pr(self):
        # Given one PR of each class
        prs = [
            make_pr(number=1),
            make_pr(number=2, mergeable="CONFLICTING"),
            make_pr(number=3, body=renovate_body([JELLYFIN])),
            make_pr(number=4, author={"login": "someone"}),
        ]
        # When the gate decides
        result = run_decide(prs)
        # Then every open PR is classified
        self.assertEqual(
            {e["number"]: e["class"] for e in result["classification"]},
            {1: "candidate", 2: "blocked", 3: "ineligible", 4: "out_of_scope"},
        )
        for entry in result["classification"]:
            self.assertTrue(entry["reason"])
            self.assertIn("author", entry)

    def test_policy_echoed_in_output(self):
        # Given a gate run with a non-default policy
        # When the gate decides
        result = run_decide([make_pr()], ignored_checks=("renovate/stability-days",),
                            allow_empty_checks=True)
        # Then the decision echoes the re-verification policy
        self.assertEqual(
            result["policy"],
            {"ignored_checks": ["renovate/stability-days"], "allow_empty_checks": True},
        )

    def test_candidates_carry_number_and_head_oid(self):
        # Given a candidate PR
        # When the gate decides
        result = run_decide([make_pr(headRefOid="ab" * 20)])
        # Then the candidate exposes exactly its number and pinned head OID
        self.assertEqual(result["candidates"], [{"number": 1, "headOid": "ab" * 20}])

    def test_reason_is_non_empty_string(self):
        # Given any computed decision
        result = run_decide([make_pr()])
        # Then a human-readable reason is present
        self.assertIsInstance(result["reason"], str)
        self.assertTrue(result["reason"])


class ValidationTests(unittest.TestCase):
    def test_min_count_zero_rejected(self):
        # Given min-count 0
        # When the gate decides
        # Then it raises (CLI maps this to exit 2)
        with self.assertRaises(ValueError):
            run_decide([make_pr()], min_count=0)

    def test_negative_min_count_rejected(self):
        with self.assertRaises(ValueError):
            run_decide([make_pr()], min_count=-1)

    def test_invalid_regex_rejected(self):
        with self.assertRaises(ValueError):
            run_decide([make_pr()], regex="^([unclosed")

    def test_unknown_update_type_rejected(self):
        with self.assertRaises(ValueError):
            run_decide([make_pr()], allowed_update_types=("patched",))

    def test_non_object_pr_entry_rejected(self):
        # Given a PR list containing a non-object entry
        # When the gate decides
        # Then it raises (CLI maps this to exit 2)
        with self.assertRaises(ValueError):
            run_decide(["not-a-dict"])


class CliTests(unittest.TestCase):
    def write_pr_list(self, prs):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(prs, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def base_args(self, path):
        return [
            "--pr-list", path,
            "--regex", r"^lscr\.io/linuxserver/obsidian$",
            "--min-count", "1",
            "--addon", "obsidian",
            "--base-branch", "main",
            "--current-version", "1.0.1",
            "--tag-exists", "true",
        ]

    def run_main(self, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(args)
        return code, out.getvalue()

    def test_cli_valid_run_exits_zero_with_json(self):
        # Given a valid PR list on disk
        path = self.write_pr_list([make_pr()])
        # When the CLI runs
        code, stdout = self.run_main(self.base_args(path))
        # Then it exits 0 and prints the decision object
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["action"], "release")

    def test_cli_min_count_zero_exits_two(self):
        # Given min-count 0
        path = self.write_pr_list([make_pr()])
        args = self.base_args(path)
        args[args.index("--min-count") + 1] = "0"
        # When the CLI runs
        code, _ = self.run_main(args)
        # Then it exits 2
        self.assertEqual(code, 2)

    def test_cli_bad_tag_exists_exits_two(self):
        # Given --tag-exists with a non-boolean value
        path = self.write_pr_list([make_pr()])
        args = self.base_args(path)
        args[args.index("--tag-exists") + 1] = "maybe"
        # When the CLI runs
        code, _ = self.run_main(args)
        # Then it exits 2
        self.assertEqual(code, 2)

    def test_cli_missing_pr_list_exits_two(self):
        # Given a nonexistent --pr-list path
        args = self.base_args("/nonexistent/pr-list.json")
        # When the CLI runs
        code, _ = self.run_main(args)
        # Then it exits 2
        self.assertEqual(code, 2)

    def test_cli_non_object_pr_entry_exits_two(self):
        # Given a JSON array whose entries are not objects
        path = self.write_pr_list(["not-a-dict"])
        # When the CLI runs
        code, _ = self.run_main(self.base_args(path))
        # Then it exits 2 (bad input), not 1
        self.assertEqual(code, 2)

    def test_cli_bad_regex_exits_two(self):
        # Given an uncompilable regex
        path = self.write_pr_list([make_pr()])
        args = self.base_args(path)
        args[args.index("--regex") + 1] = "^([unclosed"
        # When the CLI runs
        code, _ = self.run_main(args)
        # Then it exits 2
        self.assertEqual(code, 2)

    def test_cli_module_invocation_emits_json(self):
        # Given a valid PR list on disk
        path = self.write_pr_list([make_pr()])
        # When the CLI runs as a module from the repo root
        proc = subprocess.run(
            [sys.executable, "-m", "scripts.release_gate", *self.base_args(path)],
            cwd=REPO_ROOT, capture_output=True, text=True)
        # Then it exits 0 and stdout is the decision JSON
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["action"], "release")


if __name__ == "__main__":
    unittest.main()
