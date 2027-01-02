# plan.yml

Decides what runs on this event. It replaces a repository's own `changes` job. It does not pick
runners; see [Runners](#runners).

```yaml
jobs:
  plan:
    uses: sjors-agentic/ci-workflows/.github/workflows/plan.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}

  rust:
    needs: plan
    if: ${{ !cancelled() && needs.plan.result == 'success' && fromJSON(needs.plan.outputs.lanes).rust }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      runner: nextest
      shards: 3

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

A job in the caller keeps its own conditions behind `!cancelled() &&`. The required gate needs
the planner and every gated job, plus the fast gate or the retry jobs when it uses those adapters.
It needs no runner-selector job.

## Runners

plan.yml routes nothing. Since v2 it has no selector jobs, no routing inputs and no runner outputs.

- A public repository runs its jobs on `ubuntu-latest` (or its OS matrix) and passes no `runs-on`
  to a reusable workflow, which then defaults to `ubuntu-latest`.
- A private repository sets the repository variable `CI_RUNNER` to a JSON label list, for example
  `["self-hosted","linux","x64","pool-x86"]`. It uses the variable on its own jobs, and passes it
  as `runs-on` to the reusable workflows that declare that input (plan.yml has none). Jobs that
  need Docker, secrets or write grants keep their hosted runner; CodeQL stays hosted.

```yaml
  build:
    runs-on: ${{ fromJSON(vars.CI_RUNNER || '"ubuntu-latest"') }}
  rust:
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    with:
      runs-on: ${{ vars.CI_RUNNER || '"ubuntu-latest"' }}
```

Every `runs-on` input in ci-workflows takes JSON, so the expression above works for all of them;
keep `CI_RUNNER` a compact JSON list. test, build, contracts and e2e take JSON only. lint,
security, secrets-scan, supply-chain, ci-gate, pr-title, codeql and docs-publish also take a bare
label; there a value that starts with `[`, `{` or `"` is decoded as JSON. ci-gate, pr-title,
codeql and docs-publish took a bare label only before v2.

Trust is the repository's job now. Before v2, select-runner sent fork pull requests, Dependabot and
`pull_request_target` runs to a hosted fallback. v2 has no such fallback: a job that reads
`CI_RUNNER` runs on the self-hosted runner for every event that starts it.

- Set `CI_RUNNER` on the repository, never on an organization that also holds public
  repositories; there it would reach public repositories' jobs, fork pull requests included.
- Keep "Run workflows from fork pull requests" off in a private repository that uses
  `CI_RUNNER`. A check in the caller workflow is no guard: a pull request can edit that workflow,
  and can name the self-hosted labels without reading `CI_RUNNER` at all.
- A repository variable is configuration, not access control. Restrict the runner group to the
  private repositories that should use it. Only a policy outside the pull request's YAML keeps
  untrusted code off the runner.

## Jobs

| Job | Runner and grants | What it does |
|---|---|---|
| `plan` | `ubuntu-latest`, `contents: read`, 5 minutes | checks out the head and ci-workflows, then runs [actions/plan](#as-a-step). paths-filter ([dorny/paths-filter](https://github.com/dorny/paths-filter)) matches the lane globs. The action writes every output below |

## As a step

`actions/plan` holds the steps of the plan job. A caller's `changes` job runs it after its checkout.
The planner and the caller's other change detection then share one job and one runner start.
The plan.yml workflow wraps the action, so both take the same inputs and give the same outputs.

```yaml
jobs:
  changes:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions:
      contents: read
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
      stages: ${{ steps.plan.outputs.stages }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
          fetch-depth: ${{ github.event_name == 'pull_request' && 2 || 1 }}
      - id: plan
        uses: sjors-agentic/ci-workflows/actions/plan@<40-hex> # vX.Y.Z
        with:
          bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}

  rust:
    needs: changes
    if: ${{ !cancelled() && needs.changes.result == 'success' && fromJSON(needs.changes.outputs.lanes).rust }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      runner: nextest

  check:
    if: ${{ always() }}
    needs: [changes, rust]
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions: {}
    steps:
      - uses: sjors-agentic/ci-workflows/actions/ci-gate@<40-hex> # vX.Y.Z
        with:
          needs: ${{ toJSON(needs) }}
          plan: ${{ needs.changes.outputs.lanes }}
          planner: changes
```

The caller checks out the repository with `persist-credentials: false`. It uses a `fetch-depth` of 2
on a pull request, where the base is the merge commit's first parent, and 1 on every other event.
A pull request keeps the default merge ref checked out. The other accepted checkout is the PR head with the full history
and its blobs (`fetch-depth: 0`, no filter; [exact-head](rc-gate.md#exact-head-checkouts)): the base is then the merge base of
the payload's `base.sha` and `HEAD`. A caller that runs actions/plan on a release-please PR and needs the exact-head
evidence plan.yml gives (`head-sha` is the PR head) must check out the PR head itself, because the action reads the checkout it finds. Any other `HEAD` that is not a merge commit fails the step instead of comparing only the last commit.
A merge group and a push with a known `before` commit have a base commit. The action checks it out
into a directory it creates in the workspace (`.ciwf-plan-base.XXXXXX`), excludes it through
`.git/info/exclude` and removes it at the end. A directory of the caller's own stays as it is.
The action finds its scripts beside itself, as actions/ci-gate does, and needs no second checkout
of ci-workflows. The job needs `contents: read` only.

## Single-lane fast path

When a repository's CI is one job, for example `fmt · clippy · test`, it needs no plan job and no
gate job:

1. The job runs actions/plan as its first step, with `lane`.
2. It does its work only when the lane runs.
3. It is the required check.

The run then starts one job instead of three.

```yaml
jobs:
  ci-gate:
    # The check name the ruleset requires; see below.
    name: ci-gate / verdict
    runs-on: ubuntu-latest
    timeout-minutes: 30
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
          fetch-depth: ${{ github.event_name == 'pull_request' && 2 || 1 }}
      - id: plan
        uses: sjors-agentic/ci-workflows/actions/plan@<40-hex> # vX.Y.Z
        with:
          lanes: '{"lanes":{"rust":{"paths":["src/**","tests/**","Cargo.*"]}}}'
          lane: rust
          bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}
          # The default, ["lint"], names a lane this file lacks: a release PR would fail the plan.
          release-pr-lanes: '["rust"]'
      - name: Test
        if: ${{ steps.plan.outputs.run == 'true' }}
        run: cargo test --locked
```

With `lane`, the plan step does the checks that the gate job did for this one job:

- On a draft PR it fails with ci-gate's message, `draft PR: CI did not run`. Keep `ready_for_review`
  in the caller's `pull_request` types, so the ready PR runs again. A [merged PR](#merged-pull-requests)
  does not fail: `run` is `false`.
- A `lane` that the lane file lacks fails the step, so a misspelt name fails the check instead of
  skipping the work.
- A lane file with a second lane fails the step. No job gates that lane, so a selected second lane
  would pass without running.
- `run` is `true` when the lane runs this event and `false` when it does not (a docs-only change, an
  event or tier outside the lane's). On `false` the job skips its work and passes, as ci-gate passes
  a lane the plan did not select.

Every other output is the same as without `lane`: a work step can still read `tiers` or `heavy`.

The check name:

- A reusable ci-gate.yml called from a job `ci-gate` reports as `ci-gate / verdict`.
- A job reports under its `name:`. Name the job `ci-gate / verdict` and the ruleset needs no change.
  Alternatively, change the ruleset's required check to the job's name.

When the one job holds the work steps itself, use the fast path. A job that calls a reusable
workflow (`jobs.<id>.uses`) cannot run a step first. A repository with two or more jobs keeps plan.yml or
[actions/plan](#as-a-step) and a gate job: a step cannot attest to the result of another job.

## Merged pull requests

A `pull_request` run whose PR is merged selects nothing. An `edited` or `labeled` event after a merge starts
such a run, and its checkout is the base branch, where no merge commit of the PR exists to diff. So plan
resolves no base, turns every lane off and reports no tier (`heavy: false`, `release-pr: false`). It requires
no contracts, and `contracts-present` still lists the kinds at the checked-out commit. With `lane`, `run` is
`false`.

[ci-gate](ci-gate.md#merged-pull-requests) then passes with every lane skipped. Only `merged: true` in the
event payload does this. A PR closed without a merge plans as an open one, because it can reopen at the same
head. A run that an open PR's event started still plans it as open, even when it starts after the merge.

## Base and head

| Event | Base | Head |
|---|---|---|
| `pull_request` | the merge commit's first parent (checked out at depth 2); on an exact-head checkout, the merge base of the PR base and the head | the merge commit; on an exact-head checkout, the PR head |
| `merge_group` | the merge base with the base branch ([below](#the-merge_group-diff-base)), checked out beside the head | the queue's commit |
| `push` | `before`, the same way; none for a new branch (`before` all zeros) or a forced push | the pushed commit |
| `schedule`, `workflow_dispatch`, others | none | the checked-out commit |

### The merge_group diff base

Every ciwf block that diffs a merge group compares its head with the merge base of that head and the tip
of `merge_group.base_ref`. The diff holds this entry and every entry ahead of it in the queue.

The payload's `merge_group.base_sha` is not used. It is the entry ahead, and under `HEADGREEN` grouping
that entry merges on the result of the group behind it. A diff from `base_sha` can then skip an area
that changes on the base branch without a green run.

The block asks the compare API for the merge base (`ciwf.changed_base queue`, or `gh api` in a
workflow), so the lookup needs no history in the checkout. It uses the job's token with
`contents: read`. It gets no merge base when the call fails or the head is already in the base
branch. The block then never falls back to `base_sha`. The table shows what it does.

| Block | Without a merge base |
|---|---|
| plan | no diff: every eligible lane runs, `base-sha` is empty, and contracts are never skippable |
| changed-files | every file of the head, with an empty `base-sha` output |
| affected | every package |
| supply-chain | every resolved auditor |
| hygiene | a `full` run |
| secrets-scan | the full history |
| contracts | the job fails |
| bench (`compare: base`) | a gated run fails; a report-only run benchmarks the head and reports `empty` |
| the release certifier | an `unresolved` failure status |

Five blocks diff in the caller's checkout: changed-files, affected, supply-chain, hygiene and
secrets-scan. For them the merge base must be in the history of `HEAD`, so check out with
`fetch-depth: 0` in the queue. A shallow checkout can lack that commit, and the block then behaves as
without a merge base. plan and contracts fetch the commit themselves.

Without a base there is no diff, and every eligible lane runs. A `pull_request_target` run fails
the plan: its checkout is the base branch, so a diff would describe the wrong commit.

plan matches no path itself. Three steps of the plan job do it:

1. `ciwf.plan render` resolves the two commits above. It writes the paths-filter `filters`: one per
   lane glob, and the filters that find a changed file outside `release-pr-files`.
2. `dorny/paths-filter`, pinned by SHA, compares the base and the head with `git diff`. The step
   passes `base` and `ref` explicitly, `token: ""` and `predicate-quantifier: every`. An event
   without a base skips the step.
3. `ciwf.plan` reads the outputs of paths-filter.

The empty token matters. With a token, paths-filter lists a pull request's files through the REST
API and ignores `base`. Without one it uses git only, so the step spends no API budget.

| Event | `base` | `ref` | What paths-filter runs |
|---|---|---|---|
| `pull_request` | the merge commit's first parent | none: the checked-out merge commit | `git diff base..HEAD`, the pull request's own changes |
| `merge_group` | the merge base with the base branch | the queue's commit | `git diff base..ref` |
| `push` | `before` | the pushed commit | `git diff base..ref` |

The base is a commit hash, never a branch name. So paths-filter searches for no merge base and
fetches no history. The job checks out at depth 2 for a pull request and depth 1 otherwise, and
plan fetches the base from that directory.

A pull request uses the merge commit's first parent, not the payload's `base.sha`. A run that starts
after the base branch moved would otherwise list the base branch's own commits.

A new branch (`before` all zeros) and a forced push have no base. paths-filter would list every file
as added, or diff against the default branch. So plan skips it and runs every eligible lane, as it
always did.

paths-filter reports a rename as a delete and an add, so both paths count. A lane with `paths` runs
when any of them matches.

## The lane file

`lanes-file` (`.github/ci-lanes.yml`) is YAML or JSON; the plan job converts YAML with the
runner's yq. `lanes` takes the same document as inline JSON.

```yaml
lanes:
  lint: {}                     # no paths: runs on every event
  app:
    paths-ignore: ["docs/**", "**/*.md"]  # exclude-list: any other changed path runs it, a new one too
  rust:
    paths: ["src/**", "Cargo.*", "!docs/**"]
    class: heavy               # light (default), heavy or hosted; informational since v2 (lane-class)
    jobs: 3                    # accepted for compatibility; plan no longer counts jobs (v2)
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
force:                         # event -> all, or a list of lanes; overrides paths, tiers and events (see Which lanes run)
  schedule: all
contracts:
  exclude: ["specs/**", ".specify/**", "research/**", "archive/**", "**/fixtures/**", "**/node_modules/**"]
  kinds:
    jsonschema: {paths: ["schemas/**/*.json"], inputs: ["scripts/gen-schemas.mjs"]}
```

- `paths-ignore` is the exclude-list form, and the safer default for a lane that tests the whole
  repository. The lane runs when a changed path matches none of its globs, so a path nobody listed
  runs it. It equals `paths: ["**", "!<glob>", ...]`. A lane takes `paths` or `paths-ignore`, not
  both. A negated glob in `paths-ignore` fails the plan.
- Globs follow GitHub's `paths` filters: `**/` spans directories, `*` stays inside one, `{a,b}`
  alternates, and a later `!glob` excludes. A glob without a slash matches at the root only.
  paths-filter matches them with picomatch (`dot: true`).
- A `!glob` excludes what an earlier glob matched. A later glob includes it again. A path
  matches when the last glob that matches it is not a `!glob`. plan keeps this under
  `predicate-quantifier: every` with one filter per glob. The filter holds the glob and the
  negation of each `!glob` after it, and the lane runs when any of its filters holds.
- `dir/**` means the contents of `dir`. picomatch also matches a file named `dir`, so plan writes
  the glob as `dir/**/*`.
- picomatch reads some globs differently from a lane glob. plan rewrites them first, so the lanes
  match as they did with the earlier matcher:
  - `**` inside a segment (`**.md`, `docs**`, `a**/b`) spans directories. plan writes two
    alternatives, one with and one without a directory break.
  - Punctuation is literal in a lane glob, and a leading `./` is too. plan escapes `[`, `(`, `+`, `@`,
    `!`, `$`, `^`, `|`, quotes and a backslash. So `app/[id]/**` is the directory `[id]`.
  - The pieces of `{a,b}` are literal. picomatch reads `|` and `..` in a brace as alternation and a
    range. So plan writes one pattern per combination of pieces, without braces.
  - `?` is one character. picomatch counts UTF-16 code units, so plan also matches an emoji as a pair.
  - A run of stars reads from the left, as before: `***` is `**` then `*`. So `docs/***/index.md`
    matches `docs/api/index.md`. An unclosed `{` fails the plan.
- `heavy-tags` globs are not paths. `ciwf.plan` matches them against the tag name. They keep the lane
  glob forms and the ordered `!glob` rule.
- `release-pr-files` reads globs the same way. The contracts section does too, but
  `ciwf.contracts_plan` matches it (see Contracts).
- A lane that `requires` a hosted-only capability reads `hosted` in `lane-class`, whatever its
  `class`. Since v2 the class only reaches that output; the caller picks the runner.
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

1. A lane that the lane file's `force` names for this event runs. Its `events`, tiers and paths
   do not apply, and neither do the release-PR lanes. `all` names every lane, except that on `merge_group` and
   `push` it never forces a heavy-tier lane (`tier: heavy`, a `tier` list with `heavy`, or `heavy: true`). The
   rules below select that lane, also on an RC tag push. A list that names it (`push: [fuzz]`) forces it. One case still skips it: a heavy
   lane on a schedule whose nightly found no new commits within `max-age-hours` (`nightly-changed: false`).
2. A lane with `events` that does not list this event is off.
3. A lane outside this run's tiers is off. `merge-queue: auto` assumes a
   merge queue in public organization repositories only. `false` or `true` states it.
4. A heavy-tier lane without `paths` runs when the heavy tier is on.
5. On a release-please PR that changed only `release-pr-files`, only `release-pr-lanes` (`lint`)
   run, with the heavy-tier lanes of rule 4. A release PR's branch matches
   `release-pr-head-ref` (`release-please--*`), and its author is `bot-login`. With `bot-login` empty, no PR counts as a
   release PR. An unknown lane in `release-pr-lanes` fails the plan.
6. A lane in this event's implicit force runs. The implicit force overrides paths, never tiers or
   `events`. It covers `merge_group`, so the merge queue runs every lane of its tiers whatever the
   diff touched. It also covers `push`, `schedule` and `workflow_dispatch` when the lane file has no
   `force` key. A lane file's `force` replaces the `push`, `schedule` and `workflow_dispatch`
   entries. The `merge_group` entry stays unless the lane file names `merge_group`;
   `force: {merge_group: []}` turns the full queue off.
7. A lane without `paths` or `paths-ignore` runs. A lane with `paths` runs when a changed path
   (before or after a rename) matches, or when there is no diff. A lane with `paths-ignore` runs
   when a changed path matches none of its globs, or when there is no diff.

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
- `contracts-skippable`: true when nothing is required. A merge group without a
  [diff base](#the-merge_group-diff-base) shows the head tree only, so it is false there. The plan
  then selects the `contracts` lane and sets `contracts-plan-digest` to `unresolved`. The contracts
  job resolves its own base and requires every kind present in that base..head.
- `contracts-plan-digest`: the SHA-256 of the sorted `{kind, status, base_path, head_path}`
  pairs from `git diff --name-status --find-renames`, for actions/contracts to recompute.

The contracts plan does not use paths-filter, for two reasons. It lists both whole trees to find
a kind that is present but unchanged. And the digest records a rename as `R`, which paths-filter
splits into a delete and an add. `ciwf.plan` uses the matcher, the diff and the tree listing of
actions/contracts (`ciwf.contracts_plan`). The two digests then agree.

## Profile and capabilities

- `profile` is `private-free` for a private repository with `github-plan: free`, else `public`.
- `capabilities` is the JSON of design §17.4: `merge_queue`, `rulesets`, `environments`,
  `required_reviewers`, `pages`, `attestations`, `code_scanning`, `dependency_review`,
  `org_secrets`, `org_variables`, `npm_trusted_publishing`, `npm_provenance`.

## Self-test

`self-test-blocks-e.yml` calls plan.yml on its own event with
[fixtures/plan/ci-lanes-live.yml](../fixtures/plan/ci-lanes-live.yml) and checks that it writes
no routing output. A consumer job then runs on its lanes. The `plan-action` job runs actions/plan
on the same fixture, and the assert job checks that its outputs equal those of `plan-live`, `head-sha` included.
On a release-please PR, plan-live checks out the PR head (exact-head `auto`), so `plan-action` runs the same Exact head step
(embedded from `scripts/snippets/exact-head.yml` with `exact-head=auto`) and checks out its ref; a default checkout gives the merge commit and the outputs differ in `head-sha`.

`scripts/selftest_plan.py` builds a git history per scenario and runs the plan steps on it:
`ciwf.plan render`, the real dorny/paths-filter and `ciwf.plan`. It fetches paths-filter at the
commit actions/plan pins (into `~/.cache/ciwf`), so it needs node and network access, or a checkout
named by `CIWF_PATHS_FILTER_DIR`. The `plan-events` job and `tests/test_plan.py` run it; the test
skips when paths-filter is unavailable. The scenarios cover `pull_request`,
`merge_group`, `push` and `schedule`, and these cases:

- path selection, a deleted schema, `!glob` excludes and re-includes, `**/`, `{a,b}`, root-only globs and the rewritten globs (`**.md`, `[id]`, `./`);
- a forced push, which has no diff;
- the heavy tier per event:
  - a dispatch, and a schedule with and without new commits;
  - the label, and release PRs with `release-pr-heavy` on and off;
  - RC and stable tags, and a listed `merge_group`;
- the tiers of a PR, a merge group and a forced schedule, and the refused tier settings;
- release PRs, with the right and the wrong author;
- a repository without a merge queue, and the profile of a private organization repository;
- a hosted-only lane with another class.

Every scenario also checks that plan writes none of the routing outputs that v2 removed.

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
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `contracts` | string | `auto` | auto: the lane file's contracts section, or the default kind globs. none: no contracts. |
| `github-plan` | string | `free` | free, team or enterprise. GITHUB_TOKEN cannot read the account plan. |
| `lane` | string | `""` | Single-lane fast path: the lane whose job runs the planner and is its own required gate. The planner then fails on a draft PR, on a lane the lane file lacks and on a second lane, and writes run. A caller usually runs actions/plan as a step for this instead. |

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
| `profile` | public or private-free. |
| `capabilities` | JSON object of the capabilities in design §17.4. |
| `base-sha` | The base commit of the diff; empty on events without a diff. |
| `head-sha` | The head commit. |
| `contracts` | JSON list of the contract kinds present at the base or the head (same as contracts-present). |
| `contracts-present` | JSON list of the contract kinds present at the base or the head. |
| `contracts-required` | JSON list of the contract kinds required this run. |
| `contracts-skippable` | true when no contract kind is required, so ci-gate may accept a skipped contracts job. |
| `contracts-plan-digest` | SHA-256 of the contracts path pairs, for actions/contracts to check. |
| `run` | With lane: true when that lane runs this event, false when it does not. Empty without lane. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
