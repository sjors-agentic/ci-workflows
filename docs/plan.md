# plan.yml

Decides what runs on this event and where. It replaces a repository's own `changes` job and its
`select-runner` calls.

```yaml
jobs:
  plan:
    uses: sjors-agentic/ci-workflows/.github/workflows/plan.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}
      blacksmith-enabled: ${{ vars.BLACKSMITH_ENABLED }}
    secrets:
      RUNNER_SELECT_APP_KEY: ${{ secrets.RUNNER_SELECT_APP_KEY }}

  rust:
    needs: plan
    if: ${{ !cancelled() && needs.plan.result == 'success' && fromJSON(needs.plan.outputs.lanes).rust }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      runner: nextest
      shards: 3
      runs-on: ${{ needs.plan.outputs.runs-on-heavy }}

  ci-gate:
    if: ${{ always() }}
    needs: [plan, rust]
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate.yml@<40-hex> # vX.Y.Z
    permissions: {}
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.plan.outputs.lanes }}
      planner: plan
```

A job in the caller decodes a route with
`runs-on: ${{ fromJSON(needs.plan.outputs.runs-on-heavy || '"ubuntu-latest"') }}`, and keeps its
own conditions behind `!cancelled() &&`. The required gate needs `plan` only, never a selector.
Routing is best-effort: when the pool has too few idle runners, or a selector fails, the job runs
on the fallback.

## Jobs

| Job | Runner and grants | What it does |
|---|---|---|
| `plan` | `ubuntu-latest`, `contents: read`, 5 minutes | reads the lane file at the head and the base commit, diffs them, and writes every output below |
| `select-light`, `select-heavy` | `ubuntu-latest`, `permissions: {}`, 5 minutes | one `meabed/select-runner` v3.0.0 step with `continue-on-error: true` (below) |

The selector step gets these inputs:

- the class labels, and `min-idle` 1, so one idle runner sends the class to the pool;
- the plan's fallback label;
- `app-client-id: Iv23liL0O77mmlrJuQgw` and `app-private-key: ${{ secrets.RUNNER_SELECT_APP_KEY }}`;
- `untrusted` at its default, and no `force`.

A selector job runs only under four conditions. Its class has jobs this run. The count is within
the cap of [presets/pool/capacity.yml](../presets/pool/capacity.yml) (table T7: 6 heavy and 6
light runners registered per org). The run is trusted and not on a merge queue branch. Otherwise
the job is skipped, needs no runner, and its class gets the fallback. A class above its cap gets
the notice `pool-cap: <class> needs <n>, <cap> registered per org`. With `routing: inline`, a private
organization repository sends both classes to the pool-x86-large runners (unless POOL_FORCE is set). Its
light jobs then count against the heavy cap, alone and together with the heavy jobs; when they do not fit,
light runs hosted with a `pool-cap` notice. The selectors keep separate pools and separate caps.
A trusted merge group, and
any other trusted run on a `gh-readonly-queue/*` branch, gets the notice
`merge-queue: <class> runs hosted; plan checks no queue trust`. An untrusted run routes hosted
before that check, with no notice. A queue commit can hold a fork
PR, and plan does not read the queue. To route merge groups to the pool, call
[select-runner.yml](select-runner.md), which checks the queue. Untrusted runs are these:

- `pull_request_target` runs and fork PRs;
- runs whose actor or PR author is `dependabot[bot]`;
- `workflow_dispatch` runs on a ref other than the default branch.

## Base and head

| Event | Base | Head |
|---|---|---|
| `pull_request` | the merge commit's first parent (checked out at depth 2) | the merge commit |
| `merge_group` | `merge_group.base_sha`, checked out beside the head into `.ciwf-base/` | the queue's commit |
| `push` | `before`, the same way; none for a new branch (`before` all zeros) or a forced push | the pushed commit |
| `schedule`, `workflow_dispatch`, others | none | the checked-out commit |

Without a base there is no diff, and every eligible lane runs. A `pull_request_target` run fails
the plan: its checkout is the base branch, so a diff would describe the wrong commit.

## The lane file

`lanes-file` (`.github/ci-lanes.yml`) is YAML or JSON; the plan job converts YAML with the
runner's yq. `lanes` takes the same document as inline JSON.

```yaml
lanes:
  lint: {}                     # no paths: runs on every event
  rust:
    paths: ["src/**", "Cargo.*", "!docs/**"]
    class: heavy               # light (default), heavy or hosted
    jobs: 3                    # pool jobs when selected; a map per event works too: {merge_group: 3, default: 1}
  integration:
    tier: queue                # pr, queue or heavy, or a list; default [pr, queue] (docs/test-tiers.md)
  fuzz:
    class: heavy
    tier: heavy                # only when the heavy tier runs; takes no paths
  image:
    requires: [docker]         # hosted only: docker, sudo, secrets, id-token, attestations, packages, contents-write, signing, publishing
  contracts: {}                # selected when a contract kind is required (below)
  e2e:
    stage: slow                # fast (default) or slow: runs after the fast gate (docs/test-tiers.md#stages)
force:                         # event -> all, or a list of lanes; default push, schedule and workflow_dispatch: all
  schedule: all
contracts:
  exclude: ["specs/**", ".specify/**", "research/**", "archive/**", "**/fixtures/**", "**/node_modules/**"]
  kinds:
    jsonschema: {paths: ["schemas/**/*.json"], inputs: ["scripts/gen-schemas.mjs"]}
```

- Globs follow GitHub's `paths` filters: `**/` spans directories, `*` stays inside one, `{a,b}`
  alternates, and a later `!glob` excludes. A glob without a slash matches at the root only.
- A lane that `requires` a hosted-only capability is `hosted`. Naming `light` or `heavy` for it
  fails with `lane <l> needs a hosted runner (<reason>); remove the pool override`.
- Lane names are the caller's job ids, so `lanes` is the `plan` input of ci-gate.yml.
- `tier` names the tiers a lane belongs to. A lane with `heavy: true` and another tier fails.
  `heavy: true` together with `tier: heavy` is the same as `tier: heavy`.
- A `tier: heavy` lane with `paths` fails with `a heavy-tier lane takes no paths`.
- A `heavy: true` lane without `tier` keeps the rules from before tiers. Its callers see the same
  selection as before:
  1. the release-PR lanes;
  2. `force`;
  3. the event in `heavy-events`;
  4. its `paths`.

  The label, release-PR and RC-tag triggers apply to `tier: heavy` lanes only.
- `stage` is `fast` (the default) or `slow`. Another value fails with
  `lanes.<l>.stage must be fast or slow`. The `stages` output maps every lane to its stage, and
  `staged` is `true` when a lane is slow. The stage changes no selection: a slow lane runs on the
  same events, tiers and paths as a fast one. Only the caller's `needs:` order it after the fast
  gate ([test-tiers.md](test-tiers.md#stages)).
- The `contracts` lane follows its `events` and `tier`. Within them, the contracts plan decides
  whether it runs.

## Tiers and the heavy tier

Each run covers a set of tiers, written to the `tiers` output ([test-tiers.md](test-tiers.md)):

| Event | Tiers |
|---|---|
| `pull_request` | `pr`, plus `queue` in a repository without a merge queue |
| `merge_group` | `queue` |
| any other event | `pr` and `queue` |

`heavy` joins the set when the `heavy` output is true. That happens on these runs, checked in
this order:

1. A `schedule` run, when `schedule` is in `heavy-events`. `nightly-changed: false` turns the
   heavy tier off. `true` or empty keeps it on. A failed or skipped `nightly-since.yml` job
   therefore runs the heavy tier.
2. An event listed in `heavy-events` (`schedule`, `workflow_dispatch`). Add `merge_group` to run
   the heavy tier in the queue too. Without a merge queue, a listed `merge_group` becomes
   `pull_request`.
3. A PR with the `heavy-label` label (`ci:heavy`). The caller's `pull_request` trigger needs the
   `labeled` type.
4. A release-please PR (branch `release-pr-head-ref`, author `bot-login`), unless
   `release-pr-heavy` is false. Pass `bot-login`: without it, no PR counts as a release PR.
5. A tag push whose tag matches `heavy-tags` (`**-rc.*`, release candidates). With the default
   inputs, a stable tag runs no heavy tier. A caller that lists `push` in `heavy-events` turns it
   on for every push, tags included.

`heavy-reason` says which rule decided.

## Which lanes run

For each lane, in this order:

1. A lane with `events` that does not list this event is off.
2. A lane outside this run's tiers is off. `merge-queue: auto` assumes a
   merge queue in public organization repositories only. `false` or `true` states it.
3. A heavy-tier lane without `paths` runs when the heavy tier is on.
4. On a release-please PR that changed only `release-pr-files`, only `release-pr-lanes` (`lint`)
   run, with the heavy-tier lanes of rule 3. A release PR's branch matches
   `release-pr-head-ref` (`release-please--*`), and its author is `bot-login`. With `bot-login` empty, no PR counts as a
   release PR. An unknown lane in `release-pr-lanes` fails the plan.
5. A lane in this event's `force` entry runs. `force` overrides paths, never tiers.
6. A lane without `paths` runs. A lane with `paths` runs when a changed path at the base or the
   head matches, or when there is no diff.

`n-light` and `n-heavy` sum the `jobs` of the selected light and heavy lanes.

## Routing inline

By default the `select-light` and `select-heavy` jobs run the pinned selector (an idle check) after `plan`.
Each is one more hosted job on the critical path. With `routing: inline`, `plan` answers `runs-on-light` and
`runs-on-heavy` itself, with the same fixed split as select-runner.yml ([select-runner.md](select-runner.md#routing)):
POOL_OFF, POOL_FORCE, POOL_SHARE and POOL_SHARE_LIGHT, and the same trust rules. No selector job runs, the
outputs keep their names, and a consumer reads them as before:

```yaml
runs-on: ${{ fromJSON(needs.plan.outputs.runs-on-heavy || '"ubuntu-latest"') }}
```

Inline mode differs from the selectors in three ways:

- The idle check is gone (since v1.7.0 select-runner.yml has none either). A class that routes to the pool
  waits for a slot.
- A merge group stays hosted, as before: plan reads no queue. A caller that wants the pool in the queue
  routes in a job of its own with [`actions/route`](../actions/route/README.md).
- `route-light` and `route-heavy` read `pool` only for a class that took the pool. With selectors they read
  `pool` when the class's selector job runs, and that job may still choose the fallback (POOL_OFF, the split).

The default stays `selectors` until a v2.

## Contracts

The contract kinds come from the lane file's `contracts.kinds` at the base and the head, unioned.
A repository without that section gets the default globs for `typespec`, `jsonschema`, `openapi`
and `proto`. `contracts: none` turns detection off.

- `contracts-present`: kinds with a matching file at the base or the head, minus `exclude`. A
  deleted last schema still counts, from the base.
- `contracts-required`: when `typespec` is present, `typespec` and the present `jsonschema` and
  `openapi` kinds, on every event. Every present kind joins them in four cases. The cases are a
  changed path that matches a kind's `paths` or `inputs`, a merge group, a release PR, and an
  event without a diff.
- `contracts-skippable`: true when nothing is required.
- `contracts-plan-digest`: the SHA-256 of the sorted `{kind, status, base_path, head_path}`
  pairs from `git diff --name-status --find-renames`, for actions/contracts to recompute.

## Profile, capabilities and the fallback

- `profile` is `private-free` for a private repository with `github-plan: free`, else `public`.
- `capabilities` is the JSON of design §17.4: `merge_queue`, `rulesets`, `environments`,
  `required_reviewers`, `pages`, `attestations`, `code_scanning`, `dependency_review`,
  `org_secrets`, `org_variables`, `npm_trusted_publishing`, `npm_provenance`.
- The fallback is Blacksmith on an odd run number when the rule holds. The rule needs an
  organization owner, `blacksmith-enabled: true`, and a private repository (or
  `blacksmith-public`). Light gets `blacksmith-2vcpu-ubuntu-2404` and heavy gets
  `blacksmith-4vcpu-ubuntu-2404`. Otherwise the fallback is `ubuntu-latest`. An empty `blacksmith-enabled` counts as false, with a notice.
- The fallback is one hosted label, because a skipped selector hands it to the job as is. A
  `fallback` input is a GitHub-hosted image name or a `blacksmith-<n>vcpu-ubuntu-<yymm>` label.
  Image names include `ubuntu-24.04`, `windows-2025`, `macos-15`, and the `-latest` and `-arm`
  forms. Anything else fails the plan.
- A `fallback` input with a `blacksmith-*` label fails the plan while the rule is false. While
  the rule holds, it applies on odd run numbers only, like the computed label.
- The selector's `min-idle` is 1. When the selector sees one idle runner, the jobs of the class
  share the pool. A job that finds no free slot waits for one. `min-idle-light` and
  `min-idle-heavy` override it. A value above the cap fails the plan with the T7 message. A heavy
  job that needs its own idle check calls
  [select-runner.yml](select-runner.md) once per job instead.

## Self-test

`self-test-blocks-e.yml` calls plan.yml on its own event with
[fixtures/plan/ci-lanes-live.yml](../fixtures/plan/ci-lanes-live.yml). It passes no App key, so
both selectors run, fail, and fall back. A consumer job then runs on the decoded route.

`scripts/selftest_plan.py` builds a git history per scenario and runs the planner on it. The
`plan-events` job and `tests/test_plan.py` run it. The scenarios cover `pull_request`,
`merge_group`, `push` and `schedule`, and these cases:

- path selection and a deleted schema;
- the heavy tier per event:
  - a dispatch, and a schedule with and without new commits;
  - the label, and release PRs with `release-pr-heavy` on and off;
  - RC and stable tags, and a listed `merge_group`;
- the tiers of a PR, a merge group and a forced schedule, and the refused tier settings;
- release PRs, with the right and the wrong author;
- forks, Dependabot and a repository without a merge queue;
- Blacksmith on odd and even runs, and a personal owner;
- the pool cap, the refused fallbacks and a hosted-only lane with a pool class.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `lanes-file` | string | `.github/ci-lanes.yml` | Lane file (YAML or JSON) read at the head and the base commit. |
| `lanes` | string | `""` | Inline lane file as JSON, instead of lanes-file (read at the head only). |
| `heavy-events` | string | `["schedule","workflow_dispatch"]` | JSON list of events that run T3. Without a merge queue, merge_group becomes pull_request. |
| `heavy-label` | string | `ci:heavy` | A PR with this label runs the heavy tier. Add `labeled` to the caller's pull_request types. |
| `heavy-tags` | string | `["**-rc.*"]` | JSON list of tag globs whose push runs the heavy tier. The default matches release candidates only. |
| `release-pr-heavy` | boolean | `true` | A release-please PR runs the heavy tier. Set false when every component has require-rc true, so the RC run alone carries it. |
| `nightly-changed` | string | `""` | The changed output of nightly-since.yml. On a schedule, false skips the heavy tier; empty (the job failed or was skipped) runs it. |
| `merge-queue` | string | `auto` | auto: assume a queue in public organization repositories only. true or false: state it. |
| `release-pr-lanes` | string | `["lint"]` | JSON list of the lanes a release-please PR runs when it changes only release-pr-files. |
| `release-pr-files` | string | `["CHANGELOG.md","**/CHANGELOG.md",".release-please-manifest.json"]` | JSON list of globs a release-please PR may change and still run only release-pr-lanes. |
| `release-pr-head-ref` | string | `release-please--*` | Glob of a release PR's head branch, as the families file's release-pr.head-ref. |
| `bot-login` | string | `""` | The release App's login; a release PR must be authored by it. Callers pass vars.RELEASE_APP_BOT_LOGIN. |
| `contracts` | string | `auto` | auto: the lane file's contracts section, or the default kind globs. none: no contracts. |
| `github-plan` | string | `free` | free, team or enterprise. GITHUB_TOKEN cannot read the account plan. |
| `blacksmith-enabled` | string | `""` | Callers pass vars.BLACKSMITH_ENABLED. Empty is false. |
| `blacksmith-public` | boolean | `false` | Also use Blacksmith in a public organization repository. |
| `fallback` | string | `""` | Fallback runner label for both classes. Empty computes it (design §17.1). |
| `routing` | string | `selectors` | selectors: select-light and select-heavy jobs run the pinned selector (an idle check). inline: plan answers runs-on itself with the fixed split of select-runner.yml (POOL_OFF, POOL_FORCE, POOL_SHARE, POOL_SHARE_LIGHT), no selector job runs and the idle check is gone (docs/plan.md#routing-inline). |
| `min-idle-light` | number | `0` | The light selector's min-idle. 0 means 1; a nonzero value must stay within the T7 cap. |
| `min-idle-heavy` | number | `0` | The heavy selector's min-idle. 0 means 1; a nonzero value must stay within the T7 cap. |

#### Outputs

| Output | Description |
|---|---|
| `lanes` | JSON object, one boolean per lane. Pass it to ci-gate.yml as plan. |
| `lane-class` | JSON object, lane to light, heavy or hosted. |
| `stages` | JSON object, lane to fast or slow (lane key stage, default fast). Pass it to ci-gate.yml as stages. |
| `staged` | true when a lane is slow, so the caller runs a fast gate before the slow jobs. |
| `heavy` | true when the heavy tier (T3) runs: dispatch, a schedule with new commits, the heavy label, a release PR, an RC tag. |
| `heavy-reason` | Why heavy is true or false. |
| `tiers` | JSON list of the tiers this run covers, of pr, queue and heavy. Gate a job with contains(fromJSON(needs.plan.outputs.tiers), 'queue'). |
| `release-pr` | true on a release-please PR that changed only release files. |
| `runs-on-light` | JSON runs-on for light lanes. |
| `runs-on-heavy` | JSON runs-on for heavy lanes. |
| `route-light` | selectors: pool when the light selector ran, else hosted. inline: pool when light lanes took the pool, else hosted. |
| `route-heavy` | selectors: pool when the heavy selector ran, else hosted. inline: pool when heavy lanes took the pool, else hosted. |
| `route-reason` | Why each class was routed as it was. |
| `n-light` | Light pool jobs this run. |
| `n-heavy` | Heavy pool jobs this run. |
| `trusted` | false for forks, Dependabot, pull_request_target and a workflow_dispatch off the default branch; such runs never reach the pool. |
| `profile` | public or private-free. |
| `capabilities` | JSON object of the capabilities in design §17.4. |
| `blacksmith` | true when the Blacksmith rule holds (§17.1). |
| `base-sha` | The base commit of the diff; empty on events without a diff. |
| `head-sha` | The head commit. |
| `contracts` | JSON list of the contract kinds present at the base or the head (same as contracts-present). |
| `contracts-present` | JSON list of the contract kinds present at the base or the head. |
| `contracts-required` | JSON list of the contract kinds required this run. |
| `contracts-skippable` | true when no contract kind is required, so ci-gate may accept a skipped contracts job. |
| `contracts-plan-digest` | SHA-256 of the contracts path pairs, for actions/contracts to check. |

#### Secrets

| Secret | Required | Description |
|---|---|---|
| `RUNNER_SELECT_APP_KEY` | no | Private key of the runner-select App. Without it every class falls back. |

<!-- interface:end -->
