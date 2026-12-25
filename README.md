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

## ha-addon-auto-release

`.github/workflows/ha-addon-auto-release.yaml` is a reusable (`workflow_call`)
workflow that releases a Home Assistant add-on end to end when its Renovate
PRs go green. It is the CI-side equivalent of the auto-publish conditions in
the `ha-addon-release` skill and shares that skill's version scheme (`X.Y.Z`
in `config.yaml`), tag convention (no `v` prefix, annotated, message
`Finish <version>`), breaking-change gate and failure playbook.

The flow is `gate -> prepare -> e2e -> publish -> finish`:

- **gate** classifies every open PR (candidate / blocked / out of scope) and
  decides `release`, `finish` (resume an interrupted release whose version is
  on the base branch but untagged) or `none`. A candidate is an open PR by
  `author` against `base-branch` whose diff changes an image reference
  matching `dependency-regex`, with green checks and an update level inside
  `allowed-update-types`. In-scope PRs that are not green block the release;
  ones older than `blocker-notify-days` get one issue per week. Blocked PRs
  are not re-notified while `action: finish` resume runs happen; that gap
  self-resolves once the pending version's tag exists.
- **prepare** merges every candidate locally with `--no-ff`, bumps the
  add-on's `config.yaml` version by `bump`, and hands the result to the next
  jobs as a git-bundle artifact (jobs run on fresh runners).
- **e2e** checks the bundle out and runs the add-on's own e2e suite through
  `release_runner verify-e2e`. This job holds no token and no secrets — it is
  the containment boundary.
- **publish** re-verifies the bundle (base unmoved, merge parents match the
  verified heads, the bump commit touches only `config.yaml`), pushes the
  batch once, watches the cicd workflow, and verifies the published image
  tags.
- **finish** tags the pushed commit and comments on the merged PRs.

### Calling it

```yaml
jobs:
  auto-release:
    if: >-
      vars.RELEASE_APP_ID != ''
      && (github.event_name != 'workflow_run'
          || (github.event.workflow_run.conclusion == 'success'
              && github.event.workflow_run.event == 'pull_request'))
    uses: crazyrokr/gha-workflows/.github/workflows/ha-addon-auto-release.yaml@<40-char-commit-sha>
    with:
      addon: obsidian
      dependency-regex: '^lscr\.io/linuxserver/|^ghcr\.io/hassio-addons/'
      min-pr-count: 1
      base-branch: master
      cicd-workflow: "CI/CD"
      app-id: ${{ vars.RELEASE_APP_ID }}
    permissions:
      contents: read
      checks: read
      statuses: read
    secrets:
      RELEASE_APP_PRIVATE_KEY: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

`ha-obsidian`'s `.github/workflows/renovate-release.yaml` is a working
example. The triggers live in the caller: `workflow_run` on the repo's CI
workflow (success on a PR run), an hourly `schedule`, and
`workflow_dispatch`. The schedule is load-bearing, not a backstop: Renovate's
own status-context flips (e.g. `renovate/stability-days` pending to green)
fire no `workflow_run`, so without the schedule a fully green batch could go
unreleased. The real caller also carries a one-line
`# zizmor: ignore[dangerous-triggers]` suppression on the `workflow_run`
trigger — justified there (the triggering CI only runs on the repo's own
branches and the callee mints its own App token); copy it if you run zizmor.

The `vars.RELEASE_APP_ID != ''` guard keeps the job skipped — green, not red —
while the `RELEASE_APP_ID` variable is unset, so the hourly schedule stays
inert before onboarding instead of posting failing runs.

GitHub only evaluates `workflow_run` and `schedule` triggers from workflow
files present on the repository's **default branch**. The caller file must
live there — for a repo whose default branch is `develop`, that means
`develop` — even when the release itself targets a different branch via
`base-branch`: the branch whose pushes the cicd workflow publishes
(ha-obsidian: caller on `develop`, releases to `master`).

### Inputs

| Input | Type | Default | Meaning |
|---|---|---|---|
| `addon` | string | required | Add-on directory name (contains `config.yaml`) |
| `dependency-regex` | string | required | Regex an updated dependency image repo must match; anchor it |
| `min-pr-count` | number | `1` | Minimum green candidate PRs required to release |
| `bump` | string | `patch` | Version bump level for `config.yaml` (`patch\|minor\|major`) |
| `base-branch` | string | `""` | Release base branch; empty derives the repo default branch |
| `author` | string | `renovate[bot]` | Expected PR author (`app/renovate` and `renovate[bot]` normalize equal) |
| `e2e-dir` | string | `tests/e2e` | Directory holding the add-on e2e suite |
| `cicd-workflow` | string | required | Name of the repo cicd workflow to watch after the push |
| `allowed-update-types` | string | `digest,patch,minor` | Comma list of allowed dependency update levels |
| `ignored-checks` | string | `""` | Comma list of check name prefixes to ignore in the green gate |
| `allow-empty-checks` | boolean | `false` | Treat an empty `statusCheckRollup` as green |
| `blocker-notify-days` | number | `3` | Notify once when a blocking PR stays older than this many days |
| `app-id` | string | required | GitHub App ID whose installation token performs all writes |

The one secret, `RELEASE_APP_PRIVATE_KEY` (required), is the PEM private key
of the App identified by `app-id`.

### Token model and App setup

Every write (release push, tag, PR comments, issues) goes through a GitHub
App installation token minted per job inside the callee via
`actions/create-github-app-token`. The caller's `GITHUB_TOKEN` stays
read-only — a reusable workflow's job permissions cannot exceed the caller
job's grants, and the callee only asks for read scopes on it. The gate's PR
reads rely on the add-on repo being public (Supervisor store repos are); a
private caller would additionally need `pull-requests: read` on the gate job
and on its caller.

Why not `GITHUB_TOKEN` for the push: a push made with `GITHUB_TOKEN` does not
trigger the repository's own push-triggered workflows, so the cicd publish
run would silently never start — a green release that published nothing. A
real App token is required, and the runner probes push rights against a repo
endpoint before mutating anything. There is deliberately no PAT fallback:
fine-grained PATs have incomplete Checks/Actions API support, and a second
half-working mode doubles the interface surface.

Setup, once per repository:

1. Create a GitHub App, generate a private key, install it on the repo with
   Contents read/write, Pull requests read/write, Issues read/write, Actions
   read, Packages read (Metadata read comes with every App). The green-checks
   gate reads checks through the caller's read-only `GITHUB_TOKEN`, so the
   App itself needs no Checks permission.
2. Set the repository variable `RELEASE_APP_ID` to the App ID and the
   repository secret `RELEASE_APP_PRIVATE_KEY` to the PEM key.
3. Add the App as a **ruleset bypass actor** on the ruleset protecting the
   base branch. The release is a direct push, so any ruleset requiring a PR
   rejects it; ha-obsidian's "PR to master" ruleset (id 17091508) requires a
   PR and linear history, so the bypass is mandatory. The rulesets API names
   a GitHub App `Integration`, and `actor_id` is the App's numeric ID (the
   value of `RELEASE_APP_ID`):

   ```bash
   gh api "repos/OWNER/REPO/rulesets/RULESET_ID" \
     --jq '{name, target, enforcement, conditions, rules,
            bypass_actors: ((.bypass_actors // []) +
              [{actor_type: "Integration", actor_id: APP_ID,
                bypass_mode: "always"}])}' \
     > ruleset-payload.json
   gh api -X PUT "repos/OWNER/REPO/rulesets/RULESET_ID" \
     --input ruleset-payload.json
   ```

The bump commit's default git identity is
`ha-app-release[bot] <ha-app-release[bot]@users.noreply.github.com>`. It
assumes the App is named `ha-app-release`, and it lacks the `<app-id>+`
prefix GitHub uses to link a bot commit to the App's account (GitHub links
`123456+ha-app-release[bot]@users.noreply.github.com`, not the bare form).
The push and the tag are made by the App token regardless of the commit
author; override the identity with the runner's `--author-name` and
`--author-email` flags if the App is named differently or the commits must
link to the App account.

### Single-push design and the republish hazard

Any push to the base branch that touches the add-on's `config.yaml`,
`Dockerfile` (or `rootfs`) republishes the *current* version with new
content — that is how the cicd workflow works. Merging N Renovate PRs one at
a time would therefore republish the current image N times. The workflow
instead merges all candidates locally with `--no-ff`, bumps the version, and
pushes exactly once: one cicd run, one published version. A rejected push
aborts without rebasing (a rebase would rewrite the merge commits, unmark the
PRs and invalidate the tested tree); the next scheduled run re-gates from
scratch.

### Exposure window and the loud failure path

The Supervisor offers the new version from the base branch's `config.yaml` at
push time — before the image finishes building. No tag ordering closes that
window; the mitigations are the pre-push e2e gate and a loud failure path
after the push. If the cicd run on the pushed SHA fails or the image tags
are missing, the workflow opens a failure issue and comments on every merged
PR — both deduplicated by a marker keyed on the version and the candidate
head OIDs, so the hourly schedule cannot spam — stating that the default
branch advertises a version without a published image and proposing a revert
PR per the failure playbook. New releases stay blocked until the broken
version is fixed or reverted.

### Choosing `dependency-regex`

Matching runs on diff-derived image-reference changes, cross-checked against
Renovate's package table — never on PR body prose. Anchor the regex: a loose
prefix like `lscr.io/` over-matches every linuxserver image, so an unrelated
Renovate PR becomes a release candidate. Use `^`-anchored namespace prefixes
at minimum (`^lscr\.io/linuxserver/`), and full anchoring
(`^lscr\.io/linuxserver/obsidian$`) when only one image should trigger
releases.

### Onboarding checklist

- [ ] Add the caller workflow to the repo's **default branch** — the
      `workflow_run` and `schedule` triggers only fire from files present
      there. The release targets `base-branch`, which may be a different
      branch (ha-obsidian: caller on `develop`, releases to `master`).
- [ ] Create and install the GitHub App; set the `RELEASE_APP_ID` variable
      and the `RELEASE_APP_PRIVATE_KEY` secret. The job's skip keys only on
      the `RELEASE_APP_ID` variable — until it is set the job stays skipped,
      so the caller file can land before the App exists; set the secret
      before the variable, because a set variable with a missing secret makes
      the job run and fail red at the token mint.
- [ ] Add the App as a ruleset bypass actor on the base branch's ruleset
      (sketch above). Without it the release push is rejected.
- [ ] Set `dependency-regex`, anchored to the images that should trigger
      releases.
- [ ] Set `min-pr-count` — how many green candidate PRs must accumulate
      before a release fires.
- [ ] Set `base-branch` to the branch the cicd workflow publishes from.
- [ ] Point Renovate's `baseBranches` at `base-branch` — the gate only counts
      PRs whose base equals `base-branch`; misaligned Renovate PRs are
      silently classified out of scope and the workflow stays green with
      `action: none` forever (ha-obsidian today: Renovate PRs target
      `develop`, the gate counts `master`).
- [ ] Set `cicd-workflow` to the exact `name:` of the cicd workflow.
- [ ] Implement the `tests/e2e` suite (or `e2e-dir`) covering every function
      the add-on declares — a **hard prerequisite**. `verify-e2e` fails
      closed: the suite must exist, collect at least one test, skip nothing,
      and every feature and external dependency declared in
      `coverage-manifest.json` must be covered by a passed test.
- [ ] Provide `tests/requirements.txt` — the e2e job pip-installs that fixed
      path regardless of `e2e-dir`, and a missing file fails the job. Set
      `junit_family = xunit1` in the suite's pytest config: the coverage
      check reads junit properties, which pytest only emits under xunit1
      (xunit2 drops properties, so coverage would always fail). Both fail
      closed.
- [ ] If the ruleset enforces "require linear history", the bypass actor
      covers it (bypass actors skip all ruleset rules); otherwise relax the
      ruleset — the `--no-ff` merge design cannot land on a
      linear-history-only branch without a bypass.
- [ ] Keep the hourly `schedule` in the caller: it is load-bearing, not a
      backstop.
- [ ] **Landing condition:** the first real run must be a manually watched
      `workflow_dispatch` run, observed gate→finish end to end, with the
      hourly `schedule` disabled in the caller. Only after that run
      completes cleanly may the schedule be enabled. This is a requirement,
      not advice: an unattended first run can push a broken version to the
      default branch before anyone is watching.

### SHA pinning

Pin the `uses:` line to a full commit SHA, never a branch or tag: the
workflow runs with your repository's permissions and a SHA is what makes the
call un-spoofable. The pin is deliberate and must be updated whenever the
reusable workflow changes — and re-pinned if the branch the pin's comment
names lands via squash-merge, which drops the old SHA from the branch.

### Manual fallback

The `ha-addon-release` skill stays the interactive path: run it by hand for
anything the automated gate declines to release. It shares the version
scheme, tag convention, breaking-change gate, resume logic and failure
playbook with this workflow.
