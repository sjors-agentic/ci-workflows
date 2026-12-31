# Test tiers

The shared standard splits the tests of each repository into three tiers. Each tier has its
own triggers and its own time budget. The heavy tier blocks every release. The design record is
[design-notes.md](design-notes.md).

| Tier | Runs on | Holds | Blocks |
|---|---|---|---|
| T1, PR | `pull_request` | lint and format, type-check, build, unit tests | the PR (`ci-gate`) |
| T2, queue | `merge_group` | build, type-check, unit and integration tests on Linux x64, and the quick supply-chain, security and contract checks | the merge (`ci-gate`) |
| T3, heavy | the triggers below | the suites below | every release, and the `ci-gate` of a PR with the label |

The heavy tier holds these suites:

- suites that need real external environments: CAD kernels, real filesystems or devices,
  hardware toolchains;
- cross-OS legs;
- long fuzz or property runs;
- slow end-to-end tests.

It runs on these triggers:

- `workflow_dispatch`;
- a PR with the `ci:heavy` label;
- the nightly schedule, when the default branch has a commit since the last successful nightly;
- a release-please PR;
- the `release.yml` run of a release candidate.

Rules for all three tiers:

- Lint and format run on PRs only. A merge group runs build, type-check and the tests again, but
  not lint.
- A repository without a merge queue runs T1 and T2 together on `pull_request`.
- The heavy tier runs in full: `plan.yml` refuses a heavy-tier lane with `paths`.
- The owner accepts that the default branch can break between two nightlies. The nightly run
  names the commit range since the last green nightly. Find the culprit in that range. Fix it or
  revert it.

## Marking jobs

`plan.yml` computes the tiers of each run ([plan.md](plan.md)). A caller marks its jobs in the
lane file or with the outputs.

- **In the lane file:** give a lane `tier: pr`, `tier: queue` or `tier: heavy`, or a list. A lane
  without `tier` runs in T1 and T2. A `heavy: true` lane without `tier` keeps its old selection
  rules ([plan.md](plan.md#the-lane-file)), so use `tier: heavy` for the triggers on this page.

  ```yaml
  lanes:
    lint: {tier: pr}
    unit: {}                    # T1 and T2
    integration: {tier: queue}
    fuzz: {tier: heavy, class: heavy}
  ```

- **With the outputs:** gate a job on `needs.plan.outputs.heavy == 'true'`, or on
  `contains(fromJSON(needs.plan.outputs.tiers), 'queue')`.

`force` in the lane file overrides path filters, tiers and `events` for the lanes it names
([plan.md](plan.md#which-lanes-run)). Two rules still apply. A schedule skips a heavy lane when
the nightly found no new commits, also a `heavy: true` lane. And `all` on `merge_group` or `push`
never forces a heavy lane.

The merge queue runs the full suite of its tiers:

- plan selects every lane that the queue's tiers and the lane's `events` allow, whatever the diff
  touched;
- `actions/affected` with `mode: auto` selects every package there ([affected.md](affected.md#modes)).

The nightly run and a release candidate run the full suite too.

## Stages

Inside one run, the fast jobs run first. A fast gate judges them, and the slow jobs start only
when it passes. When a fast job fails, the slow jobs are skipped and `ci-gate` reports within
minutes, not after the slowest job. The design and its measurements are in
[design-notes.md](design-notes.md#revision-10-staged-gates-fast-jobs-first-2026-12-20).

| Stage | Holds | Budget |
|---|---|---|
| fast | lint and format, type-check, build, unit tests, quick drift and supply-chain checks | ends within about 5 minutes of the run's start, at the median |
| slow | integration tests, test shards, end-to-end tests, the heavy tier | none beyond the tier's |

Rules:

- A repository stages only when its slow stage runs 10 minutes or more. The slow stage must also
  run at least three times as long as the fast stage. Smaller repositories keep one stage.
- A job that does not fit the fast budget is slow. Each minute of the fast stage delays every
  green run by that minute.
- A staged workflow is staged on every event it runs on. GitHub waits for a job's `needs:` before
  it reads the job's `if:`, so no event can skip the wait.
- The heavy lane (`tier: heavy`) is `stage: slow`. It runs beside the other slow jobs, not after
  them.
- test.yml's `fail-fast-events` defaults to `["merge_group"]`. One failed shard already
  ejects the group, so the other shards stop. The setting covers the whole OS by shard matrix of
  the call. A caller that needs every OS or version result passes `fail-fast-events: '[]'` for
  that call.
- Agents and people waiting on a PR use `gh pr checks --watch --fail-fast`. Each fast job is its
  own check and reports as soon as it ends.

Mark the slow lanes in the lane file, and wire the caller:

```yaml
# .github/ci-lanes.yml
lanes:
  lint: {tier: pr}
  unit: {}
  integration: {stage: slow, class: heavy, jobs: 3}
  heavy: {tier: heavy, stage: slow, class: heavy, jobs: 1}
```

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
jobs:
  plan:
    uses: sjors-agentic/ci-workflows/.github/workflows/plan.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
    with:
      bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}

  lint:
    needs: plan
    if: ${{ !cancelled() && fromJSON(needs.plan.outputs.lanes).lint }}
    uses: sjors-agentic/ci-workflows/.github/workflows/lint.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}

  unit:
    needs: plan
    if: ${{ !cancelled() && fromJSON(needs.plan.outputs.lanes).unit }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
    with:
      runner: nextest
      args: --lib

  fast-gate:
    if: ${{ always() }}
    needs: [plan, lint, unit]
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate.yml@<40-hex> # vX.Y.Z
    permissions: {}
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.plan.outputs.lanes }}
      planner: plan
      stage: fast
      stages: ${{ needs.plan.outputs.stages }}

  integration: # slow
    needs: [plan, fast-gate]
    if: ${{ !cancelled() && needs.fast-gate.outputs.verdict == 'pass' && fromJSON(needs.plan.outputs.lanes).integration }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
    with:
      runner: nextest
      shards: 3
      fail-fast-events: '["merge_group"]'

  heavy: # slow; the repository's heavy.yml (below)
    needs: [plan, fast-gate]
    if: ${{ !cancelled() && needs.fast-gate.outputs.verdict == 'pass' && fromJSON(needs.plan.outputs.lanes).heavy }}
    uses: ./.github/workflows/heavy.yml
    permissions: {contents: read}

  ci-gate:
    if: ${{ always() }}
    needs: [plan, fast-gate, lint, unit, integration, heavy]
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate.yml@<40-hex> # vX.Y.Z
    permissions: {}
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.plan.outputs.lanes }}
      planner: plan
      stage-gate: fast-gate
      stages: ${{ needs.plan.outputs.stages }}
```

- The fast gate `needs:` the planner and the fast jobs only. It is not a required check. It
  passes a PR that is not ready for review when its fast jobs pass. The required gate fails that
  PR.
- A slow job tests `needs.fast-gate.outputs.verdict == 'pass'` behind `!cancelled() &&`, next to
  its lane.
- The required gate needs every job, names the fast gate in `stage-gate` and passes `stages`. It
  needs no other control job. After a failed fast stage it lists each skipped slow job as
  `skipped because the fast stage failed`, and fails.
- A caller without `stage` in its lane file, `stage-gate` and a fast gate keeps the behavior from
  before stages.

## Triggers and concurrency

A caller's triggers decide which events start code CI and which runs cancel each other. The shared
workflows take `workflow_call` only, so the caller sets both. Code CI and the title check are two
caller workflows:

```yaml
# .github/workflows/ci.yml: code CI
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  merge_group:
    types: [checks_requested]
  workflow_dispatch:
concurrency:
  group: ${{ github.event_name == 'pull_request' && format('ci-pr-{0}', github.event.pull_request.number) || format('ci-{0}-{1}-{2}', github.event_name, github.sha, github.run_id) }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
```

```yaml
# .github/workflows/pr-title.yml: the title check
on:
  pull_request:
    types: [opened, edited, synchronize, reopened, ready_for_review]
  merge_group:
    types: [checks_requested]
concurrency:
  group: ${{ github.event_name == 'pull_request' && format('title-pr-{0}', github.event.pull_request.number) || format('title-{0}-{1}', github.sha, github.run_id) }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  pr-title:
    if: ${{ github.event.pull_request.draft != true }}
    uses: sjors-agentic/ci-workflows/.github/workflows/pr-title.yml@<40-hex> # vX.Y.Z
    permissions: {}
```

- **Code CI** starts on a new head (`opened`, `synchronize`, `reopened`) and when a draft is
  marked ready (`ready_for_review`). A title or body edit (`edited`), a label (`labeled`) and a
  closed PR start no code run. Each such event would also cancel the code run in flight, because
  it shares the PR's concurrency group.
- **The title check:** the workflow starts on every edit and on every new head. Its job skips a
  draft, and `ready_for_review` checks the title once the draft is ready, without another push. It
  needs no checkout and ends in seconds. On `merge_group` it passes at once ([pr-title.md](pr-title.md)).
- **Concurrency:** a PR run cancels the older run of the same PR in the same workflow only
  (`ci-pr-<number>`, `title-pr-<number>`). A merge-group, push, schedule or dispatch run gets a
  group of its own, with the commit and the run ID, so no run cancels it. Concurrency groups are
  repository-wide: give each workflow its own prefix. A copied `ci-pr-` stanza in a second workflow
  would cancel the PR runs of `ci.yml`.
- **The required checks:** the ruleset requires the code gate and `pr-title / check`.
  - A caller job that calls ci-gate.yml reports as `<caller job> / verdict`, for example
    `ci-gate / verdict`. A job that runs actions/ci-gate reports under its own name
    ([ci-gate.md](ci-gate.md#composite-action)).
  - The caller job `pr-title` gives `pr-title / check`, the same name a `pr-title` job inside code
    CI gave.
- **Moving the title check out of code CI:** add `pr-title / check` to the ruleset first. Then
  make one change that removes:
  - the `pr-title` lane from the lane file and from every explicit lane list (`release-pr-lanes`,
    `force`);
  - the `pr-title` job from `ci.yml`, and from every `needs` list that names it (the gate, and
    `fast-gate` in a staged caller).
- **A base retarget** is an `edited` event, and it changes the merge tree without a new head.
  Without `edited`, no code run tests the new tree. A merge queue tests it only for the lanes the
  queue runs, and PR-tier lanes such as lint do not run there. When the repository's PRs get
  retargeted, for example stacked PRs, keep `edited` in the code CI types. Every title edit then
  runs code CI again.
- **Metadata-only events:** a caller with `edited` and `labeled` in its code CI types skips every job on
  a body edit or a label other than the heavy label, so that run has no `ci-gate / verdict` and the merge
  queue refuses the PR. Add a `ci-gate-carry` job, named `ci-gate`, to carry the newest real run's
  verdict forward, with a concurrency group of its own per run that never cancels
  ([ci-gate-carry.md](ci-gate-carry.md#rules-for-the-caller)).
- **The heavy label:** `labeled` in the code CI types makes every label addition restart code CI.
  For a PR from a branch of the same repository, prefer a dispatch on the PR branch. The dispatch
  resolves the branch in the repository it runs in, so it cannot test a fork PR. Where people start
  the heavy tier with the label, or need it on fork PRs, keep `labeled`. Where no caller uses the label, pass `heavy-label: ""` to plan.

## One heavy workflow, three callers

Each repository owns one reusable workflow, `.github/workflows/heavy.yml`. It holds every T3 job
and a gate job called `heavy-gate`. A repository whose T3 tier is one sharded suite calls the shared
[heavy.yml](heavy.md) instead. Three workflows call it, each from a job with the id `heavy`.
GitHub therefore names the gate job `heavy / heavy-gate` in every run.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: heavy
on:
  workflow_call:
    inputs:
      runs-on: {type: string, default: '"ubuntu-latest"'}
permissions: {}
jobs:
  cad-kernel:
    # A private repository's callers pass runs-on: ${{ vars.CI_RUNNER || '"ubuntu-latest"' }}.
    runs-on: ${{ fromJSON(inputs.runs-on) }}
    timeout-minutes: 60
    permissions: {contents: read}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          # On a PR, test the head commit: rc-gate compares the head's tree, not the merge commit's.
          ref: ${{ github.event.pull_request.head.sha || github.sha }}
          persist-credentials: false
      - run: task test-heavy
  heavy-gate:
    if: ${{ always() }}
    needs: [cad-kernel]
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions: {}
    steps:
      - env:
          NEEDS: ${{ toJSON(needs) }}
        run: jq -e 'to_entries | all(.value.result == "success")' <<<"$NEEDS"
```

- `heavy-gate` is a plain job, not a call to `ci-gate.yml`. A nested call would add its own job
  name, `heavy / heavy-gate / verdict`, and rc-gate would not find `heavy / heavy-gate`.
- The gate fails unless every job it needs succeeded, so a skipped heavy job fails it too.
- On a PR, the heavy jobs check out the PR head. The rc-gate verdict judges the tree of the head,
  and a queue head must have the same tree.
- In a repository without a merge queue, require an up-to-date branch before a merge. A base that
  moved after the heavy run then cannot merge on the old result.

| Caller | When it calls `heavy.yml` |
|---|---|
| `ci.yml` | with `if: ${{ !cancelled() && fromJSON(needs.plan.outputs.lanes).heavy }}`, on the `ci:heavy` label, a release-please PR and a dispatch |
| `nightly.yml` | on the schedule when `nightly-since.yml` found new commits or the last nightly is a week old (`max-age-hours`), and on every dispatch ([README](../README.md#nightly)) |
| `release.yml` | on a release-candidate tag. The publish job `needs: heavy`, so a failed heavy job publishes nothing |

In `ci.yml`, the lane file holds a lane `heavy: {tier: heavy, class: heavy, jobs: <n>}`. With it,
plan selects it on the heavy tier only, and `ci-gate` accepts the skipped `heavy` job on other runs.

`ci.yml` starts a run on the `ci:heavy` label only when its `pull_request` types list `labeled`
([Triggers and concurrency](#triggers-and-concurrency) has the cost). Without it, start the heavy
tier with a dispatch on the PR branch: `gh workflow run ci.yml --ref <head branch>`. A dispatch
cannot run a fork PR's branch.

release-please updates the release PR each time the default branch moves. The heavy tier then
runs again on the new head, and the concurrency group cancels the run on the old head.

## The heavy tier blocks every release

The families file names the heavy gate ([rc-gate.md](rc-gate.md#the-heavy-tier)):

```yaml
heavy:
  job: "heavy / heavy-gate"            # the gate job's name in release.yml and in ci.yml
  workflow: .github/workflows/ci.yml    # the PR workflow that runs it on a release PR
```

ci-gate.yml can judge the heavy tier (`heavy-gate: true`, [ci-gate.md](ci-gate.md#heavy-gate)). The
caller then skips heavy.yml's gate job with `gate: false`, and rc-gate reads the step `heavy-gate` of the job named
`heavy.fold-job` (default `ci-gate / verdict`) on the release PR.

- **`require-rc: true`:** the RC run of `release.yml` calls `heavy.yml`.
  Certification needs `heavy / heavy-gate` to pass, as any gate (T3 rows 5 and 6). After a
  failed heavy job, the candidate gets no certificate. Its `release/rc-gate` stays `failure` or
  `pending`, so the release PR cannot merge.
- **`require-rc: false`:** `ci.yml` runs the heavy tier on the release PR. The `rc-gate`
  reconcile job reads the `heavy / heavy-gate` job of the newest `pull_request` run of
  `heavy.workflow` on the head of the release PR. V5 needs that job green. V6 waits while it
  runs. V7 fails when the job failed, did not run, or ended `skipped`. The heavy run tests the
  tree of the release PR head. The queue head of the release PR must have that tree (V12), so
  the tested code is the code that ships.
- **`require-rc: false` callers:** `ci.yml` passes `bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}`
  to plan, because plan treats a PR as a release PR only with it. The caller of `rc-gate.yml`
  lists `ci` in `workflow_run.workflows` next to `release`
  ([rc-gate.md](rc-gate.md)). The status then turns green when the heavy run ends.
- **Both settings:** the stable tag runs the heavy tier no second time. The one heavy run of a
  release is in the RC run, or on the release PR.
- When every component has `require-rc: true`, set plan's `release-pr-heavy: false`. The release
  PR then skips the heavy tier, and the RC run carries it.

## The nightly run

`nightly.yml` runs on a schedule and on dispatch. Its first job calls
[`nightly-since.yml`](nightly-since.md):

- the job reads the last successful scheduled run of `nightly.yml` on the default branch;
- when the head commit of that run equals the current head, `changed` is `false`, and plan skips
  the heavy tier;
- otherwise `changed` is `true`, and the heavy tier runs. A read failure also gives `true`;
- the step summary links the commit range since that run and lists its commits.

`nightly-since.yml` counts scheduled runs only, because a manual run can skip the heavy tier.
The audits and the cache-saving calls in `nightly.yml` run every night, whatever `changed` says.
New advisories appear without a commit ([caching.md](caching.md#who-saves)).

## The light profile

A private repository on GitHub Free draws its hosted minutes from the account's monthly
allowance. It can't read org secrets, and it has no rulesets, so no check is required and no merge
queue exists. The light profile keeps lint and unit tests on the pull request and drops the
scheduled and heavy runs. It changes caller parameters only.

The profile applies to a repository with code. A repository without code (X13) gets no `ci.yml`,
only a weekly `nightly.yml` with the secrets scan.

| Setting | Standard | Light profile |
|---|---|---|
| Pull request tier | lint, security, supply-chain, secrets, the test lanes, `ci-gate` | lint, security, supply-chain, secrets, the unit-test lanes, `ci-gate` |
| `pull_request` types | `opened, synchronize, reopened, ready_for_review, labeled` | the same without `labeled` |
| `ci.yml` schedule | nightly | none |
| Merge queue | a `merge_group` trigger where a queue exists | none: `merge-queue: false`, no `merge_group` |
| Heavy tier (T3) | schedule, dispatch, the `ci:heavy` label, the release flow | dispatch and the release flow only |
| plan inputs | defaults | `heavy-events: '["workflow_dispatch"]'`, `heavy-label: ""`, `merge-queue: false` |
| `nightly.yml` | a nightly cron, with the heavy tier | a weekly cron, with no `since`, `plan` or `heavy` job |
| CodeQL | nightly and on published non-prerelease releases, on public repositories | none: private repositories on Free have no code scanning (X3) |
| Runners | GitHub-hosted | `vars.CI_RUNNER` (self-hosted) in a private org repository, else GitHub-hosted |

- **Test lanes:** with `merge-queue: false`, a pull request runs T1 and T2 (`active_tiers` in
  `scripts/ciwf/plan.py`). A `tier: queue` lane then runs on every matching pull request.
  - Keep lint and unit tests in T1 or T2.
  - Move a slow integration or end-to-end suite to `tier: heavy`.
- **Timeouts:** a job with steps sets `timeout-minutes`. A job that calls a shared workflow can't
  set it, so it passes the workflow's `timeout-minutes` input, or keeps the workflow's default
  (W3).
- **Canceling:** `ci.yml` keeps `cancel-in-progress` on `pull_request`.
- **Docs-only pull requests:** each T1 and T2 test lane names its source and manifest paths, so a
  docs-only pull request skips it. For `plan.yml`, set `paths` on the lane in `ci-lanes.yml`. For a
  `changes` job, as repo-template renders it, list the paths in its filter. A T1 or T2 lane without
  `paths` runs on every pull request. A `tier: heavy` lane takes no `paths` (plan rejects them),
  and its tier already keeps it off ordinary pull requests.
- **The release flow:** the heavy tier still blocks a release ([rc-gate.md](rc-gate.md#the-heavy-tier)).
  - With `require-rc: false`, the release-please PR starts it. Keep `release-pr-heavy: true`,
    and pass `bot-login`.
  - When every component has `require-rc: true`, set `release-pr-heavy: false`. The RC run then
    carries it.
- **No heavy suite:** a repository without a heavy suite drops the `heavy` lane and job, and omits
  the `heavy` key from its families file.
- **Merging:** `ci-gate / verdict` runs on every pull request, but no ruleset requires it (X11).
  The lander enforces it with `delivery_land` and `requireGreenChecks: true`.

Name the profile in a comment at the top of `ci.yml`, so the next reader knows why `ci.yml` has no
schedule.

## The merge-queue budget

The budget of a merge group is about 10 minutes of wall time, from `checks_requested` to the last
required check.

- Read the wall time from the `merge_group` runs of `ci.yml` (run duration in the Actions tab, or
  `gh run list --event merge_group --json createdAt,updatedAt`).
- A T2 job is a heavy-tier candidate when its p95 over the last 20 groups keeps a group above
  10 minutes.
- When sharding brings the job under the budget, shard it (test.yml `shards`) and keep it in T2.
- Otherwise, move the job, or its slow part, to `tier: heavy`. When a fast subset exists, keep that
  subset in T2.
- Record the move and its reason in the repository's `docs/engineering.md`.

## Merge-queue settings

Set these in the default branch's ruleset (`merge_queue` rule parameters):

| Parameter | Setting | Why |
|---|---|---|
| `merge_method` | `SQUASH` | |
| `max_entries_to_merge` | 5 | above 1, so a busy queue merges its passing PRs in batches |
| `min_entries_to_merge` | 1 | a lone PR never waits for company |
| `min_entries_to_merge_wait_minutes` | 0 | the queue starts at once |
| `max_entries_to_build` | `max(1, min(5, floor(16 / p)))`, where p is the peak count of concurrent jobs for one queue entry. Count all the workflows that the entry starts. A peak above 16 is over the budget | build concurrency. Each building entry starts a full T2 run, and seven organizations share the pool |
| `grouping_strategy` | `HEADGREEN` | below |
| `check_response_timeout_minutes` | about twice the slowest T2 run, and at least 60 in a repository that requires `release/rc-gate` | rc-gate's deadline L2 ([rc-gate.md](rc-gate.md)) |

`grouping_strategy` decides which commits must pass.

- **`HEADGREEN`:** only the commit at the head of the group must pass. Earlier PRs of the group
  merge on the head's result, even when their own commit failed or never finished. Groups merge
  sooner and a flaky failure ejects less, but the default branch can hold commits whose own T2
  run never passed.
- **`ALLGREEN`:** the merge commit of each PR in a group must pass every required check. Every
  commit on the default branch then has a green T2 result, which keeps bisecting simple. A
  failure removes that PR and rebuilds the entries behind it.

Use `HEADGREEN`. NixOS moved the nixpkgs queue to it
([NixOS/org 83bfc4b](https://github.com/NixOS/org/commit/83bfc4bff8d8460d6cb01853254ed0983829d504)).
The head's run must then check everything that the group merges. Meet this checklist before the
switch. Record the choice in `docs/engineering.md`.

- [ ] **Every diff-based decision on `merge_group` covers the whole group.** A decision is safe in
  either case:
  - The event forces it, so it runs in full.
  - It diffs from the [queue base](plan.md#the-merge_group-diff-base), as `plan.yml` and
    `actions/changed-files` do.

  A step with its own diff reads the
  [`base-sha` output](../actions/changed-files/README.md#the-base-sha-output). Examples are a step
  for deleted files, a release-tag comparison and a dependency review.
- [ ] **No other base gates a required job on `merge_group`.** Look for these:
  - `merge_group.base_sha`
  - `HEAD^1`
  - `dorny/paths-filter` with its default base

  Under `HEADGREEN` each of them can miss the change of an entry ahead. The gate then passes
  without a check of that change.
- [ ] **Release evidence has a fallback.** An entry that is not the head of its group can lack a
  successful `merge_group` run on its own commit.
  - [release-verified-run.yml](release-verified-run.md) needs that run on the exact SHA. Queue the
    release PR alone. Add it to an empty queue, and queue nothing else until it merges.
  - A repository can have its own release candidate (RC) gate. That gate can accept a dispatched
    CI run (`workflow_dispatch`) on the exact SHA. `release-verified-run.yml` does not accept one.
- [ ] **`max_entries_to_build` follows peak parallelism**, as in the table.
- [ ] **You have a rollback JSON.** Save it before the change. One call then restores the old rules:

  ```sh
  gh api repos/OWNER/REPO/rulesets/ID --jq '{name, target, enforcement, bypass_actors, conditions, rules}' > rollback.json
  gh api --method PUT repos/OWNER/REPO/rulesets/ID --input rollback.json  # the rollback
  ```

Keep `ALLGREEN` when a repository cannot meet the checklist. Keep it too when each commit of the
default branch needs a green T2 result.

A release-please PR must sit in the queue alone (`release/rc-gate` V11), so batching never mixes
a release with other changes.
