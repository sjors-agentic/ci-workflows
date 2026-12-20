# select-runner.yml

Chooses the runner for a caller's job with a fixed split. It makes no idle check and no App call.
The normal path uses no GitHub API, so one run always gets the same answer.
`class: light` maps to `self-hosted, linux, x64, pool-x86` (2 CPU / 4 GB), and `class: heavy` maps
to `self-hosted, linux, x64, pool-x86-large` (4 CPU / 6 GB).

Routing is best-effort. A routed job waits in the pool for a slot when the pool is busy, and the
split does not look at the pool's load. When the pool is offline or unreachable, a job that was
routed to it waits there: set `POOL_OFF` in an incident ([POOL_OFF](#pool_off)).

## Routing

The first rule that matches wins:

| # | Rule | Route |
|---|---|---|
| 1 | `POOL_OFF` is `true` (organization or repository variable) | the fallback |
| 2 | The run is untrusted ([Trust](#trust)) | the fallback |
| 3 | `POOL_FORCE` is `true` | the class's own pool labels (debugging) |
| 4 | The owner is a user account (a personal repository) | the fallback (hosted) |
| 5 | A **private** repository in an organization | the pool, `pool-x86-large`, for every class |
| 6 | A **public** repository in an organization, class `light` | the pool (`pool-x86`) when `bucket < share_light`, else the fallback |
| 7 | A **public** repository in an organization, class `heavy` | the pool (`pool-x86-large`) when `bucket < share`, else the fallback |

`POOL_OFF` wins over `POOL_FORCE`, and trust comes before `POOL_FORCE`, so a fork never reaches the
pool. A merge group that would take the pool (rules 3, 5, 6 or 7) reads the merge queue first. It uses
the caller's `GITHUB_TOKEN`. The group keeps the pool only when every PR in it comes from this
repository ([Trust](#trust)). Every other route makes no API call. A repository whose visibility the
event payload does not carry counts as public.

### The bucket and the share

Rules 6 and 7 spread the jobs of a public repository over the pool and the hosted fallback:

```text
bucket = int(sha256(f"{run_id}:{run_attempt}:{job_key}").hexdigest()[:8], 16) % 100
```

The bucket is a number from 0 to 99. It stays the same for one run attempt and job key. A re-run
of one job lands where it did, and a new attempt draws again. Different keys spread evenly
(a simulation of 1,000 keys stays within 5 points of the share). The `job-key` input names the job.
Without it the key is the caller's workflow name and the class, so every selector of one class in
one workflow gets the same answer. Pass a distinct `job-key` to each selector, and one per matrix
value when you route a matrix, so the shards of one run spread.

Each class has its own share, a percentage of its jobs that go to the pool. The call's class picks
which one applies, and the other one is ignored. The first of these sets it:

| | Heavy (`share`) | Light (`share_light`) |
|---|---|---|
| per job | the `pool-share` input | the `pool-share-light` input |
| per repository or organization | the variable `POOL_SHARE` | the variable `POOL_SHARE_LIGHT` |
| default | 50 | 100 |

A repository variable overrides an organization one. The input beats the variable.

The value is clamped to 0..100, so `0` sends no job of that class to the pool and `100` sends all of
them. A value that is not a number gives the class's default (50 for heavy, 100 for light) and a
`::warning::` annotation. A value outside 0..100 is clamped and also warns. The light default of 100
means a public repository's light jobs use the pool until you lower `POOL_SHARE_LIGHT`.

Set it per organization, per repository, or per job:

```sh
# Per organization: every public repository without its own value.
gh variable set POOL_SHARE --body 30 --org <org> --visibility all
gh variable set POOL_SHARE_LIGHT --body 80 --org <org> --visibility all
# Per repository: overrides the organization value.
gh variable set POOL_SHARE --body 70 -R <owner>/<repo>
gh variable set POOL_SHARE_LIGHT --body 0 -R <owner>/<repo>
# Remove a value to fall back to the next level.
gh variable delete POOL_SHARE -R <owner>/<repo>
```

```yaml
  select-test:
    uses: sjors-agentic/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    with:
      class: heavy
      job-key: test            # one distinct key per selector
      pool-share: "20"         # per job; omit it to read vars.POOL_SHARE, then 50

  select-light:
    uses: sjors-agentic/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    with:
      class: light
      job-key: light
      pool-share-light: "60"   # per job; omit it to read vars.POOL_SHARE_LIGHT, then 100
```

### The reason

The step summary and the `reason` output give the route, the bucket, the share and why, for example
`public-heavy: bucket 37 is below share 50; bucket 37, share 50 (POOL_SHARE)`. A light job reads
`public-light: bucket 37 is below share 100; bucket 37, share 100 (default)`. A fallback adds
`: fallback (<why that label>)`.

### Calling it

One call serves a class of jobs. Call it once per heavy job with its own `job-key`, and once for the
light class.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
jobs:
  # One call for the light class: lint and docs.
  select-light:
    uses: sjors-agentic/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
      pull-requests: read
    with:
      class: light
      job-key: light
      blacksmith: ${{ vars.BLACKSMITH_ENABLED || 'false' }}

  # One call per heavy job.
  select-test:
    uses: sjors-agentic/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
      pull-requests: read
    with:
      class: heavy
      job-key: test
      blacksmith: ${{ vars.BLACKSMITH_ENABLED || 'false' }}

  lint:
    needs: select-light
    if: ${{ !cancelled() }}
    uses: sjors-agentic/ci-workflows/.github/workflows/lint.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      runs-on: ${{ needs.select-light.outputs.runs-on || '"ubuntu-latest"' }}

  docs:
    needs: select-light
    if: ${{ !cancelled() }}
    runs-on: ${{ fromJSON(needs.select-light.outputs.runs-on || '"ubuntu-latest"') }}
    timeout-minutes: 15
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - run: just docs

  test:
    needs: select-test
    if: ${{ !cancelled() }}
    runs-on: ${{ fromJSON(needs.select-test.outputs.runs-on || '"ubuntu-latest"') }}
    timeout-minutes: 30
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - run: just test
```

A consumer job keeps its own predicate behind `!cancelled()`
(`if: ${{ !cancelled() && <original predicate> }}`), so a failed or skipped selector never skips
it. The `|| '"ubuntu-latest"'` guard covers a selector that produced no output. The required
`ci-gate` job never needs a selector. A shared workflow's `runs-on` input takes the JSON text
without `fromJSON`, as the `lint` job shows.

The `select` job has no `permissions` block of its own, so it runs with the grant of the calling
job. Grant `contents: read` and `pull-requests: read`, as above: the merge-queue trust check reads
the queue with that `GITHUB_TOKEN`. With a smaller grant the check fails, and every merge group
that would take the pool takes the fallback. Other events need no grant.

### Deprecated inputs and secret

The idle-check routing is gone. These stay so existing callers keep working, and the selector
ignores them: the input `min-idle`, the input `app-client-id` and the secret `app-private-key`
(`RUNNER_SELECT_APP_KEY`). Passing the key does nothing. Remove them from your callers when you
next touch them. The outputs are unchanged.

Upgrading from v1.2.0 or earlier: the `select` job used to drop every grant (`permissions: {}`).
It now keeps the caller's. A calling job with `permissions: {}` keeps working, and only its merge
groups lose the pool. A calling job without a `permissions` block gets the workflow's or the
repository's default grant, which can include write scopes. Set the two read scopes on every
call.

A workflow that calls the selector can itself be called with `workflow_call`. When its selector
calls request `pull-requests: read`, its own caller must grant that scope to the job that calls
it. Otherwise the run fails to start, because a called workflow cannot ask for more than its
caller grants. A chain that passes `permissions: {}` all the way down still starts, and its merge
groups take the fallback.

## Route step

A selector job is a hosted queue turn for a decision that is a pure function of the run context, so a job
that already runs can make it. `actions/route` ([README](../actions/route/README.md)) makes the same
decision for many job keys in one step: each key is routed as a select-runner.yml call with the same
`job-key` would route it in the same run attempt (same bucket, same split, same trust rules, same fallback).
`plan.yml` does the same for its two classes with `routing: inline` ([plan.md](plan.md#routing-inline)).
The step needs no App and no idle check. It reads the merge queue once for all keys, with the job's
`GITHUB_TOKEN`, so the job needs `contents: read` and `pull-requests: read` for a merge group to keep the
pool. `hosted` keys never take the pool: a caller uses one to keep a job class off it.

A reusable workflow still routes through `select-runner.yml`. Prefer the route step in a job that exists
anyway (the plan or change-detection job), because each removed selector saves one hosted queue turn on the
critical path, and a slot. Routing stays best-effort.

## Trust

The selector checks trust before anything else except `POOL_OFF`. These runs always get the
fallback:

- a run whose actor is `dependabot[bot]`;
- a `pull_request_target` run;
- a `pull_request*` event whose head is another repository, a deleted fork, or missing from the
  payload;
- a `workflow_dispatch` run on a ref other than the default branch. A maintainer can dispatch a
  run on any branch, and that branch can hold changes staged from a fork.

A merge queue branch (`gh-readonly-queue/*`) can hold fork code. Any event on such a branch other
than `merge_group`, such as a push, gets the fallback.

A merge group builds its own PR on top of every PR queued ahead of it, and the `merge_group`
event names no head repository. For a merge group that would take the pool, the selector reads the
queue with the GraphQL
`mergeQueue.entries` query. It finds this group's entry by the PR number in the queue ref and by
the head commit. The group may use the pool only when that entry and every entry ahead of it have
`isCrossRepository: false`. The group gets the fallback in each of these cases:

- a PR in the group comes from a fork;
- the query fails, or its answer is not JSON;
- the queue has no entry for the group, or two;
- an entry has no position;
- the answer lacks an entry at a position ahead of the group's entry (positions start at 1);
- the queue has more than 100 entries;
- the queue ref has an unexpected form.

The `reason` output says which rule applied.

## POOL_FORCE

Set the variable `POOL_FORCE` to `true` to send every trusted routed job to the pool (rule 3). The
owner, the visibility, the class and the share no longer matter. In a reusable workflow, `vars` holds the variables of the caller's repository and
organization. Set the variable on either one:

```sh
gh variable set POOL_FORCE --body true -R <owner>/<repo>
```

The selector compares the value as Actions expressions compare strings: case does not matter,
whitespace does. So `True` turns the switch on, and ` true` does not. With the switch on, the
selector skips the split. A trusted run then gets the class's own pool labels. The trust rules
above still apply. A fork, a Dependabot run, a `pull_request_target`
run and a dispatch off the default branch keep the fallback. A merge group still reads the
queue, and an untrusted group keeps the fallback. Each forced job waits for a pool slot, because
nothing checks the pool's load. Any other value, or no variable, restores the split. Delete the
variable with `gh variable delete POOL_FORCE -R <owner>/<repo>`.

### Skip the selector jobs

The selector job itself runs on `ubuntu-latest`. When the hosted queue is full, that job waits in
it too, and so does every job that needs it. A caller can then skip the selector job as well, and
name the pool labels in each consumer:

1. The calling job gets this condition:
   `if: vars.POOL_FORCE != 'true' || vars.POOL_OFF == 'true' || github.event_name == 'merge_group' || github.event_name == 'workflow_dispatch'`.
   With `POOL_OFF` on, the selector runs and returns the fallback, so the switch still works. A
   merge group still runs the selector, because only the selector checks the queue's trust. A
   dispatch still runs it too: only the selector compares the ref with the default branch
   exactly, and Actions expressions compare strings without case.
2. Each consumer names the pool labels of its class when the switch is on, outside a merge group
   and a dispatch. Otherwise it reads the selector output. Use `pool-x86-large` for a heavy job and `pool-x86` for
   a light one:

   ```yaml
   runs-on: >-
     ${{ vars.POOL_FORCE == 'true' && vars.POOL_OFF != 'true' && github.event_name != 'merge_group'
     && github.event_name != 'workflow_dispatch'
     && !startsWith(github.ref, 'refs/heads/gh-readonly-queue/')
     && github.actor != 'dependabot[bot]'
     && github.event_name != 'pull_request_target'
     && (!startsWith(github.event_name, 'pull_request')
     || github.event.pull_request.head.repo.full_name == github.repository)
     && fromJSON('["self-hosted","linux","x64","pool-x86-large"]')
     || fromJSON(needs.select-test.outputs.runs-on || '"ubuntu-latest"') }}
   ```

The `github.actor`, `github.event_name` and `github.event.pull_request` terms repeat the trust
rules above. A skipped selector leaves its output empty, so an untrusted run reads
`ubuntu-latest`, not Blacksmith. The consumer keeps `!cancelled()` in its `if:`: when a job in
`needs` skips, Actions skips the consumer too, unless its `if:` calls a status function.

## POOL_OFF

`POOL_OFF` is the kill switch, the opposite of `POOL_FORCE`. Use it in a pool incident. An example
is a host defect that fails jobs, such as an overlay-filesystem error. A caller of the shared
workflow needs no code change beyond the new pin. A caller that copied the shortcut in "Skip the
selector jobs" must also update both expressions there. Set the variable on a repository, or on an
organization:

```sh
gh variable set POOL_OFF --body true -R <owner>/<repo>
gh variable set POOL_OFF --body true --org <org> --visibility all
```

With the switch on, the selector returns the fallback on every event, the merge queue included.
The fallback is the hosted runner. Where the caller enabled it, the Blacksmith round-robin applies.
A `fallback` input that names a pool runner does not apply
under `POOL_OFF`. The selector computes the hosted or Blacksmith fallback instead, and the `reason`
output says so. A hosted `fallback` input still wins. The
selector makes no API call and reads no merge queue. `POOL_OFF` wins over `POOL_FORCE` and over
every other rule when set. The `reason` output and the step summary
say "pool off (POOL_OFF)".

The value compares as `POOL_FORCE` does: case does not matter, whitespace does. Any other value, or
no variable, restores normal routing. Delete the variable to restore routing:
`gh variable delete POOL_OFF -R <owner>/<repo>`, or `--org <org>` for an organization variable. A repository variable named `POOL_OFF` overrides the
organization one, so remove or update such a repository variable before you rely on an org-wide
shutdown. A job
that already runs on the pool keeps its runner. A re-run of only that job reuses the selector's old
answer. Cancel the run and start a new workflow run, so the selector reads `POOL_OFF` again.

### Caller-side form

A repository with an inline selector (the `meabed/select-runner` step in its own workflow, not this
reusable workflow) adds the same switch in two places:

1. The select step gets `if: ${{ vars.POOL_OFF != 'true' }}`, so no API call happens.
2. The consumer reads the step output with a hosted fallback, as the routing contract requires. A
   skipped step leaves its output empty:

   ```yaml
   runs-on: ${{ fromJSON(needs.select-test.outputs.runs-on || '"ubuntu-latest"') }}
   ```

The Blacksmith round-robin belongs to the selector's own fallback output. A skipped step therefore
falls to `ubuntu-latest`. To keep the round-robin under `POOL_OFF`, compute the fallback label in an
earlier step. Use that label in the consumer's expression. Routing stays best-effort.

## Fallback

A job that the [routing rules](#routing) do not send to the pool gets the fallback:

1. the `fallback` input, when it is non-empty. On every route that stays off the pool, and in a merge
   group, the input counts only when it is a known hosted label: a listed GitHub-hosted image
   (`ubuntu-latest`, `ubuntu-24.04`, `windows-latest`, `macos-15` and the rest of `HOSTED_IMAGES` in
   `scripts/ciwf/runner.py`) or a Blacksmith label. Any other label (a pool label, or a custom
   self-hosted label such as `gpu`) is ignored;
2. Blacksmith (`blacksmith-2vcpu-ubuntu-2404` for light, `blacksmith-4vcpu-ubuntu-2404` for heavy)
   when `blacksmith` is `'true'`, the repository owner is an organization and the run number is
   odd. Blacksmith works only for organization-owned repositories and needs its GitHub App on the
   organization;
3. `ubuntu-latest` in every other case.

The odd/even split spends hosted minutes and Blacksmith minutes about evenly. Pass
`${{ vars.BLACKSMITH_ENABLED || 'false' }}` so an organization switches Blacksmith on with one
variable.

Routing applies on every event, the merge queue included. The output is never empty. Jobs that
need Docker, secrets or write grants stay on hosted runners: don't route them.

The pool image runs jobs as root today, with mise, uv, Node with pnpm through corepack, rustup,
Go, just, prek, sccache and gh. It has no Docker.

## Self-test

The `self-test.yml` workflow calls the selector without an App key. Four calls take the route their
repository and event give. The routes below assume a trusted run that is not a merge group, with
`POOL_OFF` and `POOL_FORCE` unset:

- `runner-light` passes `pool-share-light: "100"`. A public organization repository sends it to the
  pool. The cases of `runner-modes` cover `"0"` and the default. A private organization repository
  sends every call to the pool whatever its share, and a personal repository stays hosted.
- `runner-heavy-blacksmith` passes `pool-share: "100"`. A public organization repository sends it
  to the pool.
- `runner-override` passes `pool-share: "0"`. A public organization repository sends it to the
  fallback.
- `runner-trust` has the documented grant.

`scripts/selftest_assert.py` mirrors the rules and compares each call's outputs, including the
`reason` of `runner-trust`. The `runner-modes` job runs
[scripts/selftest_runner.py](../scripts/selftest_runner.py) with the env the workflow sets. Its
cases cover each route and the precedence between them. They also cover the bucket (computed with
`hashlib`, apart from the script), both shares and their clamp, POOL_FORCE, POOL_OFF and fork pull
requests. Merge groups run against a local stand-in for the queue API, and a hosted route
must make no query. The stand-in answers with one of these:

- PRs from this repository;
- a fork ahead of the group, or behind it;
- an HTTP error or a GraphQL error;
- a body that is not JSON.

One more case points the selector at a closed port.

`plan.yml` keeps its own inline `meabed/select-runner` step; this change does not touch it.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `class` | string | `light` | Job class: light (pool-x86) or heavy (pool-x86-large). |
| `min-idle` | number | `1` | Deprecated and ignored (the idle check is gone). Kept so existing callers keep working. |
| `pool-share` | string | `""` | Percent (0..100) of a public organization repository's heavy jobs that go to the pool. Empty reads vars.POOL_SHARE, then 50. |
| `pool-share-light` | string | `""` | Percent (0..100) of a public organization repository's light jobs that go to the pool. Empty reads vars.POOL_SHARE_LIGHT, then 100. |
| `job-key` | string | `""` | Names the job. One key gives one answer per run attempt. Empty uses the caller workflow name and the class. |
| `fallback` | string | `""` | Fallback runner label. Empty computes it (see blacksmith). |
| `blacksmith` | string | `false` | 'true' lets an organization repository fall back to Blacksmith on odd run numbers. Callers pass vars.BLACKSMITH_ENABLED \|\| 'false'. |
| `app-client-id` | string | `Iv23liL0O77mmlrJuQgw` | Deprecated and ignored (no App call). Kept so existing callers keep working. |

#### Outputs

| Output | Description |
|---|---|
| `runs-on` | JSON runs-on value, for fromJSON() in the caller's runs-on. |
| `self-hosted` | 'true' when the pool was chosen. |
| `fallback` | The fallback label computed for this call, chosen or not. |
| `reason` | Why this runner was chosen. |

#### Secrets

| Secret | Required | Description |
|---|---|---|
| `app-private-key` | no | Deprecated and ignored (no App call). Kept so existing callers keep working. |

<!-- interface:end -->
