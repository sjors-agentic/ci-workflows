# ci-gate.yml

The single required check. The caller's gate job calls it with `if: always()`:

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
jobs:
  ci-gate:
    if: ${{ always() }}
    needs: [changes, lint, test]
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate.yml@<sha> # vX.Y.Z
    permissions: {}
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.changes.outputs.plan }}
```

The required status context is `ci-gate / verdict`.

With `plan-adapter: booleans` (the default), the gate passes only when all of these hold:

- the planner job succeeded with a JSON object of booleans;
- every job the plan selected succeeded;
- every job it did not select was skipped;
- the plan keys equal the gated jobs.

`matrix` also accepts arrays, where a non-empty array means selected. `none` requires every
gated job to succeed. A PR that is not ready for review fails with "Mark the PR ready for review",
unless [draft-verdict](#draft-prs) is `skip`.

## Draft PRs

`draft-verdict: fail` (the default) fails the verdict of a draft PR. `draft-verdict: skip` passes an open
draft with the notice that CI did not run. A draft closed without a merge still fails, because it can reopen
at the same head. The gate then reads no `needs`, plan or title, and ci-gate.yml skips its
folded pr-title and heavy-gate steps. So a job that ran on the draft and failed does not fail the gate.

With actions/ci-gate, `draft` says whether the PR is a draft, and `draft-verdict` says what a draft's
verdict is.

Use `skip` only where both hold:

- a merge queue runs CI again, with the caller's `merge_group` trigger;
- the caller's `pull_request` types include `ready_for_review`, so the ready PR gets a new verdict.
  Without it, the draft's pass stays on the ready PR.

The draft's pass can stand on the head commit until the `ready_for_review` run reports its verdict. If
you enqueue the PR in that time, only the merge group's run checks it. Checks that run on `pull_request`
alone do not run for it: the folded [pr-title](#pr-title) and the release-PR rules of
[heavy-gate](#heavy-gate). Keep `fail` where that matters. [ci-gate-carry.yml](ci-gate-carry.md) and the `lane` input of
[actions/plan](plan.md#single-lane-fast-path) fail a draft whatever `draft-verdict` says.

## Merged pull requests

On a `pull_request` run of a merged PR, plan.yml turns [every lane off](plan.md#merged-pull-requests), and
the gate passes when every gated job was skipped. A merged PR cannot merge again, so the gate asks two
things less of it: its draft flag fails nothing, and a merged release PR may skip the heavy tier under
[heavy-gate](#heavy-gate). A job that ran and failed still fails the verdict. A PR closed without a merge is
judged as an open one. The planner job must still succeed, so do not skip it with a job-level `if:` on the
PR state.

## Stages

A staged caller runs its fast jobs first and its slow jobs after them
([test-tiers.md](test-tiers.md#stages)). It calls ci-gate.yml twice:

- **The fast gate**, a job `fast-gate`, passes `stage: fast` and plan.yml's `stages`. It `needs:`
  the planner and the fast jobs only. It judges the lanes that `stages` marks fast, and ignores
  whether a PR is ready for review. Its `verdict` output is `pass` or `fail`. A slow job runs on
  `needs.fast-gate.outputs.verdict == 'pass'`.
- **The required gate** `needs:` every job, `fast-gate` included. It passes
  `stage-gate: fast-gate` and `stages`. That job is no lane and must succeed. A slow job that
  the plan selected and that the failed fast stage skipped is reported as
  `<job>: selected, skipped because the fast stage failed`. Without `stages`, the report is the
  plain `<job>: selected, result skipped`.

The fast gate fails with a message when:

- `stages` is empty, is not a JSON object, holds a value other than fast or slow, or has keys
  other than the plan keys;
- a slow job is in its `needs`;
- its fast jobs differ from the fast plan keys.

The required gate fails when `needs` lacks the `stage-gate` job, when that job did not succeed, or
when it is a plan key. A call fails at once when it passes both `stage: fast` and `stage-gate`,
or `stage` or `stages` with `plan-adapter: none`. With `none`, `stage-gate` works as above.

A private repository on GitHub Free has no rulesets, so the gate there is a signal only (owner
decision 3).

### Without a fast gate job

A fast gate is one more hosted job on the critical path. A caller can drop it: each slow job `needs:`
the fast jobs directly and runs on
`!cancelled() && !contains(needs.*.result, 'failure') && !contains(needs.*.result, 'cancelled') && <its own condition>`.
The required gate then passes `stages` and no `stage-gate`. When a fast job failed, it reports each slow job
the plan selected and the failed stage skipped as `<job>: selected, skipped because the fast stage failed`.
The verdict is the same as with a fast gate. The one loss: a fast job that skipped by mistake no longer
stops the slow stage. That costs runner time, and the required gate still fails the run.

## Retries

A test job that retries what an infrastructure failure stopped needs a verdict over the first run and the
retry. `retries` folds them into one plan key, so the caller needs no aggregator job:

```yaml
with:
  needs: ${{ toJSON(needs) }}
  plan: ${{ needs.changes.outputs.plan }}
  retries: '{"tests":{"job":"test-shard","plan":"test-retry-plan","retry":"test-retry"}}'
```

The plan key `tests` is judged on `test-shard`. It counts as passed when `test-shard` succeeded, or when
`test-retry-plan` succeeded with its `retry` output `true` and `test-retry` succeeded. The three jobs leave the
gated set, so the plan has the key `tests` and no `test-shard`, `test-retry-plan` or `test-retry`. A failed
retry, and a failure with no retry planned, fail the gate under the key `tests`. A failed retry planner cannot
authorize a recovery; a first run that succeeded needs none.

Each mapping must name three different jobs, all in `needs`, under a non-empty plan key, and no job may appear in two mappings. The plan
key is the first job's own id or an id no other need has, and no mapping may name the planner or the
stage-gate job. Anything else fails the gate before it folds, so a missing job, a fold over an unrelated job or
a folded control job never passes.

## Folded checks

Two opt-in inputs move a short job into the verdict job, so a run starts one job fewer. Both are off by
default. Neither is in `actions/ci-gate`.

### pr-title

`pr-title: true` checks `github.event.pull_request.title` on the events pr-title.yml checks. The rules and the code are
pr-title.yml's (`ciwf.pr_title`). Each pr-title.yml input has a `pr-title-` twin with the same default:

- `pr-title-types`;
- `pr-title-scope-pattern`;
- `pr-title-require-scope`;
- `pr-title-allow-breaking`;
- `pr-title-max-length`.

The checked events are `pull_request`, `pull_request_target`, and any event with a pull request payload,
such as `pull_request_review`. A bad title fails the verdict, and so does a title step that did not
finish, such as one with a bad `pr-title-scope-pattern`. `merge_group`, `push`, `schedule` and
`workflow_dispatch` carry no title. They skip the check and pass without it, as pr-title.yml does.

`pr-title-test-override` exists only for this repository's self-test. Callers must not set it. It
replaces the title only with `dry-run: true`. Without `dry-run` it fails the verdict. The title step and
its Python setup run on the checked events, or in a dry-run self-test with the override.

To adopt it, make these changes in one PR:

1. Pass `pr-title: true`, plus any `pr-title-*` inputs the old `pr-title` job passed.
2. Delete the `pr-title` job or the `pr-title.yml` workflow. Remove the job from the gate's `needs` and
   from the plan.
3. Keep `edited` in the `pull_request` types of the workflow that calls ci-gate. A retitled PR then
   re-runs the check: `types: [opened, edited, synchronize, reopened]`. A caller that skips its jobs on a
   body edit reports the verdict there with [ci-gate-carry.yml](ci-gate-carry.md), which re-checks the
   title and carries the newest real run's verdict forward.
4. Remove `pr-title / check` from the ruleset's required status checks, in the same change. Otherwise
   the PR waits for a check that no longer runs. `ci-gate / verdict` now carries the title.

### heavy-gate

`heavy-gate: true` judges the heavy tier in the verdict job's step `heavy-gate`. It applies heavy.yml's
`heavy-gate` rule, and the release-PR rules that some callers keep in their own heavy gate:

- The job `heavy-job` (default `heavy`) must be in `needs`.
- A heavy job that ran must succeed. heavy.yml's caller job succeeds only when every shard succeeds.
- Each job in `release-pr-needs` must be in `needs`. The gate checks this, and that `heavy-job` is in
  `needs`, on every run, even when the heavy job was skipped.
- On a release PR, each job in `release-pr-needs` must succeed. Name the supply-chain job and the
  exact-head fuzz job there, for example `release-pr-needs: supply-chain exact-head-fuzz`.
- On a release PR, a skipped heavy job fails the verdict.

A release PR follows plan.yml's rule, with the same code (`ciwf.release_pr`). It is a `pull_request` whose head branch matches
`release-pr-head-ref` (default `release-please--*`, where `*` never crosses `/`), and whose author is
`bot-login`. With `bot-login` empty, no PR counts as a release PR, so pass
`bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}`.

The step trims both inputs, and a blank `release-pr-head-ref` takes the default. Only a `pull_request`
event can be a release PR: a review or a merge group never is. On a `pull_request` event, a payload
without the head ref or the author login of the PR fails the step, and so does the verdict.

The step `heavy-gate` runs only when the heavy job ran. On a release PR, rc-gate reads that step in
place of `heavy / heavy-gate` ([rc-gate.md](rc-gate.md#the-heavy-tier)). A skipped or missing step fails
there, just as a skipped gate job does. With `dry-run: true` the step takes the name `heavy-gate (dry run)`. A
dry run exits 0 on a failure, so rc-gate never reads it.

To adopt it, make these changes in one PR:

1. Call heavy.yml with `gate: false`, which skips its `heavy-gate` job. A repository with its own
   heavy.yml deletes its `heavy-gate` job. A check such as exact-head fuzz becomes a job in the caller,
   listed in the gate's `needs`.
2. Pass `heavy-gate: true`, `bot-login` and `release-pr-needs` to ci-gate.
3. If the verdict job is not `ci-gate / verdict`, name it in the families file's `heavy.fold-job`.
   A families file whose `heavy.job` is `ci-gate / verdict` already has no fold job, and parses as before.
4. Leave `heavy / heavy-gate` in release.yml: the RC run (`require-rc: true`) still certifies on that
   job, so keep `gate: true` there.
5. Use a ci-workflows version with this change in both ci.yml and rc-gate.yml. An older rc-gate reads
   only `heavy / heavy-gate`, and fails the release PR.

## Composite action

A repository whose CI is one job needs no gate job at all: that job is its own required check
([plan.md, single-lane fast path](plan.md#single-lane-fast-path)).

A reusable workflow always reports as `<caller job> / verdict`. `actions/ci-gate`
([README](../actions/ci-gate/README.md)) runs the same script as a step, so it reports under the caller
job's own name. A repository whose ruleset requires `check` or `Tests gate` keeps that context while the
gate moves into the caller's terminal job, and the aggregator, the chained gate and the mirror jobs go away:

```yaml
jobs:
  check:
    if: ${{ always() }}
    needs: [changes, lint, test-shard, test-retry-plan, test-retry]
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions: {}
    steps:
      - uses: sjors-agentic/ci-workflows/actions/ci-gate@<sha> # vX.Y.Z
        with:
          needs: ${{ toJSON(needs) }}
          plan: ${{ needs.changes.outputs.plan }}
          retries: '{"tests":{"job":"test-shard","plan":"test-retry-plan","retry":"test-retry"}}'
```

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `needs` | string | required | toJSON(needs) of the calling job. |
| `plan` | string | `""` | The planner's JSON plan (one boolean, or one matrix list, per gated job). Empty means no plan. |
| `planner` | string | `changes` | Job id of the planner inside `needs`; it must succeed and is not itself in the plan. Ignored with plan-adapter none. |
| `plan-adapter` | string | `booleans` | booleans: a plan of booleans. matrix: booleans or lists (non-empty means selected). none: no plan; every gated job must succeed. |
| `advisory` | string | `""` | Space-separated job ids in `needs` the gate reports but never fails on. |
| `stage` | string | `""` | Empty: every gated job. fast: the fast gate, fast lanes only (docs/ci-gate.md#stages). |
| `stages` | string | `""` | plan.yml's stages output. Required with stage fast. |
| `stage-gate` | string | `""` | The required gate's fast gate job id in `needs`. It must succeed. |
| `retries` | string | `""` | JSON object, plan key to {"job", "plan", "retry"}: the job counts as passed when the plan job says retry and the retry job passed. The three jobs fold into the plan key (docs/ci-gate.md#retries). |
| `draft-verdict` | string | `fail` | The verdict of a draft PR. fail: the gate fails. skip: an open draft passes with a notice and reads no needs, plan or title. Use skip only with a merge queue that runs CI again and a ready_for_review trigger (docs/ci-gate.md#draft-prs). |
| `pr-title` | boolean | `false` | Check the PR title as pr-title.yml does, on the events it checks (pull_request, pull_request_target and any event with a pull request payload; merge_group, push and schedule skip it); a bad title fails the verdict. Drop `pr-title / check` from the ruleset in the same change, and keep `edited` in the PR types (docs/ci-gate.md#pr-title). |
| `pr-title-types` | string | `feat fix perf refactor docs chore test ci build style revert` | With pr-title, pr-title.yml's types. |
| `pr-title-scope-pattern` | string | `[a-z0-9._/-]+` | With pr-title, pr-title.yml's scope-pattern. |
| `pr-title-require-scope` | boolean | `false` | With pr-title, pr-title.yml's require-scope. |
| `pr-title-allow-breaking` | boolean | `true` | With pr-title, pr-title.yml's allow-breaking. |
| `pr-title-max-length` | number | `0` | With pr-title, pr-title.yml's max-length. |
| `pr-title-test-override` | string | `""` | Self-test only, and callers must not set it. With dry-run it replaces the event's title on every event. Without dry-run it fails the verdict. |
| `heavy-gate` | boolean | `false` | Judge the heavy tier as heavy.yml's heavy-gate job does, plus the release-PR rules, in the step `heavy-gate` that rc-gate reads. Pass heavy.yml gate false (docs/ci-gate.md#heavy-gate). |
| `heavy-job` | string | `heavy` | With heavy-gate, the job id in `needs` that calls heavy.yml. |
| `release-pr-needs` | string | `""` | With heavy-gate, space-separated job ids in `needs` that must succeed on a release PR (for example `supply-chain exact-head-fuzz`). |
| `release-pr-head-ref` | string | `release-please--*` | With heavy-gate, glob of a release PR's head branch, as plan.yml's. |
| `bot-login` | string | `""` | With heavy-gate, the release App's login, as plan.yml's; a release PR must be authored by it. Callers pass vars.RELEASE_APP_BOT_LOGIN. |
| `dry-run` | boolean | `false` | Self-test only. Report the verdict in the `verdict` output and always exit 0. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `5` | Job timeout. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass or fail. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
