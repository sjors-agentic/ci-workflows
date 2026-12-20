# select-runner.yml

Chooses the runner for a caller's job. `class: light` maps to `self-hosted, linux, x64, pool-x86`
(2 CPU / 4 GB), and `class: heavy` maps to `self-hosted, linux, x64, pool-x86-large`
(4 CPU / 6 GB). Keep `min-idle` at 1:

- **Heavy jobs.** For each heavy job, call the selector once. A job goes to the pool when its
  selector sees an idle runner. A selector that looks after that job holds the runner sees one
  idle runner fewer. When it sees none, its job goes to the fallback.
- **Light jobs.** One call can serve a class of cheap light jobs, such as lint and docs. One idle
  runner then sends the whole class to the pool, where its jobs share the light slots.

Routing is best-effort. When the pool is busy, offline or unreachable, the job runs on the
fallback. `min-idle` counts idle runners, not free slots. The selector reserves nothing.
Selectors that look at the same time can all see the same idle runner. The selectors of one run
start together, so this happens within one run too. Their jobs then wait in the pool for a slot.
The owner accepts this race.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in srobroek/ci-workflows.
jobs:
  # One call for the light class: lint and docs.
  select-light:
    uses: srobroek/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
      pull-requests: read
    with:
      class: light
      blacksmith: ${{ vars.BLACKSMITH_ENABLED || 'false' }}
    secrets:
      app-private-key: ${{ secrets.RUNNER_SELECT_APP_KEY }}

  # One call per heavy job.
  select-test:
    uses: srobroek/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
      pull-requests: read
    with:
      class: heavy
      blacksmith: ${{ vars.BLACKSMITH_ENABLED || 'false' }}
    secrets:
      app-private-key: ${{ secrets.RUNNER_SELECT_APP_KEY }}

  lint:
    needs: select-light
    if: ${{ !cancelled() }}
    uses: srobroek/ci-workflows/.github/workflows/lint.yml@<sha> # vX.Y.Z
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
takes the fallback. Other events need no grant.

Upgrading from v1.2.0 or earlier: the `select` job used to drop every grant (`permissions: {}`).
It now keeps the caller's. A calling job with `permissions: {}` keeps working, and only its merge
groups lose the pool. A calling job without a `permissions` block gets the workflow's or the
repository's default grant, which can include write scopes. Set the two read scopes on every
call. This workflow leaves the optional `token` input of the pinned `meabed/select-runner` step
unset. Version 3.0.0 declares no default for it, so the step gets no `GITHUB_TOKEN`.

A workflow that calls the selector can itself be called with `workflow_call`. When its selector
calls request `pull-requests: read`, its own caller must grant that scope to the job that calls
it. Otherwise the run fails to start, because a called workflow cannot ask for more than its
caller grants. A chain that passes `permissions: {}` all the way down still starts, and its merge
groups take the fallback.

## Trust

The selector checks trust before anything else, in both routing modes. These runs always get the
fallback, with no selector call:

- a run whose actor is `dependabot[bot]`;
- a `pull_request_target` run;
- a `pull_request*` event whose head is another repository, a deleted fork, or missing from the
  payload;
- a `workflow_dispatch` run on a ref other than the default branch. A maintainer can dispatch a
  run on any branch, and that branch can hold changes staged from a fork.

A merge queue branch (`gh-readonly-queue/*`) can hold fork code. Any event on such a branch other
than `merge_group`, such as a push, gets the fallback.

A merge group builds its own PR on top of every PR queued ahead of it, and the `merge_group`
event names no head repository. For a merge group, the selector reads the queue with the GraphQL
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

## POOL_STATE

The pool hosts publish how full each class is, in the organization variable `POOL_STATE`
(contract v1). A job that would wait in a full pool goes to the fallback instead. It returns to
the pool as soon as the hosts publish room. The selector reads `vars.POOL_STATE` itself. A
reusable workflow sees the variables of the caller's repository and organization, so the caller
passes nothing. The `pool-state` input exists only for the self-test. It passes a fixture, or
the value `none` to ignore the variable. Leave it empty.

The value is compact JSON:

```json
{"v":1,"ts":1797750000,"heavy":{"state":"open","free":2,"since":1797749000,"flaps":0},"light":{"state":"full","free":0,"since":1797749800,"flaps":3}}
```

The selector decides on `state` alone. `free` is for diagnostics. For the job's class:

| Published state | Result |
|---|---|
| `full` | The fallback, with no idle check and no queue read. The `reason` output and the step summary say `pool full since <since>, flaps <n>`. |
| `open` | The idle check decides, as without `POOL_STATE`. It can still choose the fallback. |
| Missing or ignored | The idle check decides, as without `POOL_STATE`. The `reason` output says why the value was ignored. |

The heavy class reads `heavy`. The light class is the org's own, summed over its hosts. It reads
`light` and every `light_<host>` key (`light_desktop`, `light_ci`). It is full only when every
present key is full, because a host with room can still take the job. For several full light keys
the reason names the latest `since` and the highest `flaps`.

The selector ignores the whole value, with today's behaviour, when it:

- is empty, is not JSON or is not a JSON object;
- has a `v` other than the integer 1;
- has no numeric `ts`, or a `ts` more than 10 minutes old. A publisher that stops writing
  therefore stops affecting routing after 10 minutes. Exactly 10 minutes still counts as fresh;
- has a `ts` more than 60 seconds ahead of the runner's clock. A small lead is clock skew, and a
  larger one means a clock that cannot be trusted;
- has no entry for the job's class, or an entry whose `state` is neither `open` nor `full`. One
  bad entry ignores the value, so a bad write never closes the pool.

The selector holds no state. After the hosts publish `open`, the next run takes the idle check
again, and it uses the pool when a runner is idle. A job that already waits on a pool label when the pool fills keeps waiting: GitHub cannot
move it.

How it combines with the switches, strongest first:

1. `POOL_OFF` is `true`: the fallback on every event. The state is not read.
2. Trust: an untrusted run gets the fallback, whatever the state or the force says. The
   [Trust](#trust) section lists these runs.
3. `POOL_FORCE` is `true`: the pool labels, with no idle check. The state is ignored.
4. `POOL_FORCE` is `overflow`: the pool labels with no idle check, unless the class is full, which
   gives the fallback. A missing, ignored or `open` state keeps the pool. The value compares as
   `true` does: case does not matter, whitespace does.
5. Otherwise a full class gives the fallback, and anything else the idle check.

A `fallback` input can name a pool runner: `self-hosted`, `linux`, `x64` or a `pool-x86*` label.
Every run that takes the fallback ignores such an input: a full pool, `POOL_OFF`, an untrusted
run and an untrusted merge group. The selector computes the hosted or Blacksmith fallback
instead. A merge group on a full pool takes the fallback without reading the queue.
Routing is best-effort.

Set the variable by hand to try it. The hosts overwrite it on their next heartbeat, within 5
minutes:

```sh
gh variable set POOL_STATE --org <org> --visibility all --body '{"v":1,"ts":'"$(date +%s)"',"heavy":{"state":"full","free":0,"since":0,"flaps":0}}'
```

## POOL_FORCE

Set the variable `POOL_FORCE` to `true` to send every trusted routed job to the pool without an
idle check. In a reusable workflow, `vars` holds the variables of the caller's repository and
organization. Set the variable on either one:

```sh
gh variable set POOL_FORCE --body true -R <owner>/<repo>
```

The selector compares the value as Actions expressions compare strings: case does not matter,
whitespace does. So `True` turns the switch on, and ` true` does not. With the switch on, the
selector skips the idle check. A trusted run then gets the class's pool labels, with or without
the App key. The trust rules above still apply. A fork, a Dependabot run, a `pull_request_target`
run and a dispatch off the default branch keep the fallback. A merge group still reads the
queue, and an untrusted group keeps the fallback. Each forced job waits for a pool slot, because
nothing checks for idle runners. `POOL_FORCE=true` also ignores [`POOL_STATE`](#pool_state). The
value `overflow` is the softer form: the pool, with no idle check, unless the published state says
the class is full. Any other value, or no variable, restores selector routing. Delete the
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
The fallback is the hosted runner, or the Blacksmith round-robin where the caller enabled it. A
`fallback` input that names a pool runner does not apply under `POOL_OFF`. Pool runners carry
`self-hosted`, `linux`, `x64` or a `pool-x86*` label. The selector computes the hosted or Blacksmith fallback instead, and the `reason`
output says so. A hosted `fallback` input still wins. The
selector makes no API call, reads no merge queue and checks for no idle runner. It needs no App
key. `POOL_OFF` wins over `POOL_FORCE` when both are set. The `reason` output and the step summary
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

Without POOL_FORCE, the pool wins when the selector sees `min-idle` idle runners. Otherwise the job
gets the fallback. A fresh `POOL_STATE` that says the class is full skips the idle check and takes
the fallback directly:

1. the `fallback` input, when it is non-empty, unless `POOL_OFF` is on or the pool is full and the
   input names a pool runner;
2. Blacksmith (`blacksmith-2vcpu-ubuntu-2404` for light, `blacksmith-4vcpu-ubuntu-2404` for heavy)
   when `blacksmith` is `'true'`, the repository owner is an organization and the run number is
   odd. Blacksmith works only for organization-owned repositories and needs its GitHub App on the
   organization;
3. `ubuntu-latest` in every other case.

The odd/even split spends hosted minutes and Blacksmith minutes about evenly. Pass
`${{ vars.BLACKSMITH_ENABLED || 'false' }}` so an organization switches Blacksmith on with one
variable.

Routing applies on every event, the merge queue included. Without the secret, or when the
selector step fails, the output is the fallback, never empty. The one exception is a trusted run
with POOL_FORCE on: it gets the pool labels without the secret. With POOL_OFF on, every run gets the
fallback. Jobs that need Docker, secrets or
write grants stay on hosted runners: don't route them.

The pool image runs jobs as root today, with mise, uv, Node with pnpm through corepack, rustup,
Go, just, prek, sccache and gh. It has no Docker.

## Self-test

The `self-test.yml` workflow calls the selector without an App key. Each call takes its computed
fallback, unless POOL_FORCE is on: a trusted call then gets the pool labels. POOL_OFF beats both:
every call then takes its fallback. The `runner-trust` call passes the documented grant and checks the trust part
of `reason`. The `runner-modes` job runs
[scripts/selftest_runner.py](../scripts/selftest_runner.py) with the env the workflow sets. Its
cases cover POOL_FORCE on trusted and untrusted runs, and POOL_OFF alone and with POOL_FORCE, with no
API call. They cover `POOL_STATE` too: full, open, stale, invalid and unknown-version values, `NaN`, huge numbers, mixed light
hosts, `POOL_FORCE=overflow`, and the precedence of `POOL_OFF` and trust. They also cover merge groups against a
local stand-in for the queue API. The stand-in answers with one of these:

- PRs from this repository;
- a fork ahead of the group, or behind it;
- an HTTP error or a GraphQL error;
- a body that is not JSON.

One more case points the selector at a closed port. The `runner-light` call passes a fixture
`pool-state` input: a fresh value that says both classes are full. With no override it must
take the fallback and report `pool full since 1, flaps 2`. A fixture older than 10 minutes, as
after a rerun, is stale: the assertion then accepts the stale-state reason. The other calls pass
`none`, so a live `POOL_STATE` cannot change their reasons. The `runner-state-fixture` job writes
the fixture. Its `ts` must be fresh. `tests/test_runner.py` holds the unit tests of the
parser and of each branch of the decision. They include the 10-minute age limit and the clock-skew edge.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `class` | string | `light` | Job class: light (pool-x86) or heavy (pool-x86-large). |
| `min-idle` | number | `1` | Idle pool runners the selector must see before it chooses the pool. Keep it at 1, and call the selector once per heavy job. |
| `fallback` | string | `""` | Fallback runner label. Empty computes it (see blacksmith). |
| `blacksmith` | string | `false` | 'true' lets an organization repository fall back to Blacksmith on odd run numbers. Callers pass vars.BLACKSMITH_ENABLED \|\| 'false'. |
| `app-client-id` | string | `Iv23liL0O77mmlrJuQgw` | Client ID of the GitHub App that may read the pool's runners. |
| `pool-state` | string | `""` | Replaces vars.POOL_STATE, for self-tests; 'none' ignores the variable. Leave it empty: the workflow reads the caller's variable. |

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
| `app-private-key` | no | Private key of that App (RUNNER_SELECT_APP_KEY). Without it the fallback is used, unless POOL_FORCE is on. |

<!-- interface:end -->
