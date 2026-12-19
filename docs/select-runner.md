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
    if: vars.POOL_FORCE != 'true'
    uses: srobroek/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    permissions: {}
    with:
      class: light
      blacksmith: ${{ vars.BLACKSMITH_ENABLED || 'false' }}
    secrets:
      app-private-key: ${{ secrets.RUNNER_SELECT_APP_KEY }}

  # One call per heavy job.
  select-test:
    if: vars.POOL_FORCE != 'true'
    uses: srobroek/ci-workflows/.github/workflows/select-runner.yml@<sha> # vX.Y.Z
    permissions: {}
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
      runs-on: >-
        ${{ vars.POOL_FORCE == 'true' && github.actor != 'dependabot[bot]'
        && github.event_name != 'pull_request_target'
        && (!startsWith(github.event_name, 'pull_request')
        || github.event.pull_request.head.repo.full_name == github.repository)
        && '["self-hosted","linux","x64","pool-x86"]'
        || needs.select-light.outputs.runs-on || '"ubuntu-latest"' }}

  docs:
    needs: select-light
    if: ${{ !cancelled() }}
    runs-on: >-
      ${{ vars.POOL_FORCE == 'true' && github.actor != 'dependabot[bot]'
      && github.event_name != 'pull_request_target'
      && (!startsWith(github.event_name, 'pull_request')
      || github.event.pull_request.head.repo.full_name == github.repository)
      && fromJSON('["self-hosted","linux","x64","pool-x86"]')
      || fromJSON(needs.select-light.outputs.runs-on || '"ubuntu-latest"') }}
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
    runs-on: >-
      ${{ vars.POOL_FORCE == 'true' && github.actor != 'dependabot[bot]'
      && github.event_name != 'pull_request_target'
      && (!startsWith(github.event_name, 'pull_request')
      || github.event.pull_request.head.repo.full_name == github.repository)
      && fromJSON('["self-hosted","linux","x64","pool-x86-large"]')
      || fromJSON(needs.select-test.outputs.runs-on || '"ubuntu-latest"') }}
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
`ci-gate` job never needs a selector.

## POOL_FORCE

Set the repository variable `POOL_FORCE` to `true` to send every routed job to the pool without
a selector call. When the hosted queue is full, turn it on: the selector jobs themselves run on
`ubuntu-latest` and wait in that queue. A reusable workflow cannot skip itself, so the caller
applies the switch in two places:

1. The calling job gets `if: vars.POOL_FORCE != 'true'`, so the selector job never starts.
2. Each consumer names the pool labels of its class when the switch is on, and reads the selector
   output otherwise. Use `pool-x86-large` for a heavy job and `pool-x86` for a light one:

   ```yaml
   runs-on: >-
     ${{ vars.POOL_FORCE == 'true' && github.actor != 'dependabot[bot]'
     && github.event_name != 'pull_request_target'
     && (!startsWith(github.event_name, 'pull_request')
     || github.event.pull_request.head.repo.full_name == github.repository)
     && fromJSON('["self-hosted","linux","x64","pool-x86-large"]')
     || fromJSON(needs.select-test.outputs.runs-on || '"ubuntu-latest"') }}
   ```

   A shared workflow's `runs-on` input takes the JSON text without `fromJSON`, as the `lint` job
   above shows.

The consumer keeps `!cancelled()` in its `if:`. When a job in `needs` skips, Actions skips the
consumer too, unless its `if:` calls a status function such as `!cancelled()`.

The `github.actor`, `github.event_name` and `github.event.pull_request` terms repeat the trust
rule of the selector's `untrusted` default. Every `pull_request*` event needs a head from this
repository. These runs never get the pool labels:

- a Dependabot run;
- a `pull_request_target` run;
- a pull request event whose head is another repository, a deleted fork, or missing from the
  payload.

The switch skips their selector too, so their output is empty and they run on `ubuntu-latest`,
not on Blacksmith.

Each forced job waits for a pool slot, because nothing checks for idle runners. Delete the
variable to return to selector routing: `gh variable delete POOL_FORCE -R <owner>/<repo>`.

## Fallback

The pool wins when the selector sees `min-idle` idle runners. Otherwise the job gets the fallback:

1. the `fallback` input, when it is non-empty;
2. Blacksmith (`blacksmith-2vcpu-ubuntu-2404` for light, `blacksmith-4vcpu-ubuntu-2404` for heavy)
   when `blacksmith` is `'true'`, the repository owner is an organization and the run number is
   odd. Blacksmith works only for organization-owned repositories and needs its GitHub App on the
   organization;
3. `ubuntu-latest` in every other case.

The odd/even split spends hosted minutes and Blacksmith minutes about evenly. Pass
`${{ vars.BLACKSMITH_ENABLED || 'false' }}` so an organization switches Blacksmith on with one
variable.

Routing applies on every event, the merge queue included. The selector forces nothing to the
fallback. `untrusted` stays at the action's default, so fork pull requests and Dependabot runs get
the fallback. Without the secret, or when the selector step fails, the output is the fallback,
never empty. Jobs that need Docker, secrets or write grants stay on hosted runners: don't route
them.

The pool image runs jobs as root today, with mise, uv, Node with pnpm through corepack, rustup,
Go, just, prek, sccache and gh. It has no Docker.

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
| `app-private-key` | no | Private key of that App (RUNNER_SELECT_APP_KEY). Without it the fallback is used. |

<!-- interface:end -->
