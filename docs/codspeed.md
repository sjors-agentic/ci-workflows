# codspeed.yml

Uploads one repository's benchmarks to [CodSpeed](https://codspeed.io). CodSpeed compares the
run with the base branch on its side and posts the check **CodSpeed Performance Analysis** and a
PR comment. This workflow compares nothing and returns nothing. It is report-only: keep it out of
every ruleset and every `ci-gate` need. The hard gate is a separate decision (bead grp-tmu.30.1.1).

Two kinds of job:

| Job | Runner | Mode | Cost | Runs on |
|---|---|---|---|---|
| `simulation`, one per `arch` | `ubuntu-24.04`, `ubuntu-24.04-arm` | `mode` (`simulation`, `memory`) | no CodSpeed credits; arm is free on public repositories and billed on private ones | push to the default branch, pull_request, schedule, workflow_dispatch, a release candidate |
| `macro`, one per generation | CodSpeed bare metal, Gen 1 `codspeed-macro-arm64-graviton-ubuntu-22-04`, Gen 2 `codspeed-macro-x64-ryzen-9950x-ubuntu-24-04` | `walltime` | Gen 1 $0.032/min, Gen 2 $0.064/min, from the org's credits | schedule, workflow_dispatch with `macro-test: true`, a pull request labeled `bench:macro`, `release: true` |

Routing is best-effort everywhere else in this repository. It does not apply here: the upload
authenticates with OIDC (a write grant), so both jobs stay on fixed runners, and a wall time only
compares on the machine that produced the baseline. Keep each job on one runner over time.

## Calling it

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: codspeed
on:
  push: { branches: [main] }          # the baseline
  pull_request:
    types: [opened, synchronize, reopened, labeled]   # `labeled` for bench:macro
  schedule: [{ cron: "17 3 * * *" }]  # nightly
  workflow_dispatch:                  # CodSpeed backtests; macro only with macro_test
    inputs:
      macro_test: { type: boolean, default: false }
permissions: {}
jobs:
  codspeed:
    uses: sjors-agentic/ci-workflows/.github/workflows/codspeed.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
      id-token: write
    with:
      setup: '{"tools": "rust", "install": "none"}'
      cargo-codspeed: 6.2.0
      build: cargo codspeed build
      command: cargo codspeed run
      arch: '["x64"]'
      macro: none          # none, gen1, gen2 or both
      macro-test: ${{ inputs.macro_test || false }}
```

Never add `merge_group`. The CodSpeed runner rejects it ([CodSpeedHQ/action#126](https://github.com/CodSpeedHQ/action/issues/126)),
and a required check that never reports would stall the queue. Both jobs skip it.

All CodSpeed jobs of a repository belong in one caller workflow, and the caller must not use a
`paths:` filter that skips a run. Keep `cancel-in-progress` for pull requests only: a push to the
default branch is the baseline.

## The four triggers

1. **push to the default branch** records the baseline.
2. **pull_request** is the report. CodSpeed compares the PR with the newest baseline.
3. **schedule** runs simulation, and the macro jobs when `macro` is not `none`.
4. **release candidate**: the repository's release-candidate workflow calls this workflow with
   `release: true` on an rc tag. The same `command` and `mode` run, and the macro jobs run too.

   ```yaml
   jobs:
     bench:
       uses: sjors-agentic/ci-workflows/.github/workflows/codspeed.yml@<40-hex> # vX.Y.Z
       permissions: { contents: read, id-token: write }
       with: { command: cargo codspeed run, build: cargo codspeed build, macro: both, release: true }
   ```

## Inputs are checked

A first job rejects `mode` values other than `simulation`, `memory` and `simulation,memory` (walltime is the macro jobs' mode), an `arch` list with anything but `x64` and `arm64`, and a `macro` value other than `none`, `gen1`, `gen2` and `both`. Both jobs need it.

## Walltime on macro runners

Set `macro: gen1`, `gen2` or `both`, and `macro-command` (and `macro-build`) when the macro jobs
run other benchmarks than the simulation. The macro jobs run when one of these holds:

- the event is `schedule`;
- the event is `workflow_dispatch` and `macro-test` is true. A plain dispatch runs simulation only,
  because CodSpeed uses dispatch for backtests and a backtest would spend credits;
- the event is `pull_request`, the head is in this repository, and the PR has the label `bench:macro`.
  A fork cannot reach the runner, with `release: true` too. Adding any other label does not start another simulation run;
- `release: true`.

A generation's job waits for the other (`max-parallel: 1`): Hobby gives one macro job at a time.
`macro-timeout-minutes` (15 by default, and 15 is the ceiling: a higher value is clamped) caps a run at 15 × the rate: at most $0.48 on Gen 1 and $0.96
on Gen 2. Hobby includes $50 of credits a month, shared by the organization, with no rollover. A
nightly run of both generations at 15 minutes costs about $43 a month, so run Gen 2 nightly and Gen 1
weekly where the budget is short. When the credits run out CodSpeed pauses the macro jobs until
the next month.

Macro runners need an organization (not a personal account) and public repositories allowed in the
org's Default runner group. Require approval for workflows from outside contributors, because a fork
pull request could otherwise run its own workflow on the label.

## Authentication

The caller grants `id-token: write`, for a public and a private repository alike, and the action
logs in with OIDC. No `CODSPEED_TOKEN` exists. A pull request from a fork gets no token, and CodSpeed
falls back to a tokenless upload for a public repository (untested). Leave the repository setting "Send write tokens to workflows from fork pull requests" off (the default): with it on, a fork's workflow could mint the OIDC token. The workflow does not take a token
input, so a secret never reaches the job.

## Toolchains

`setup` takes the `actions/setup-ci` inputs, as `test.yml` does: the tools in `mise.toml`, the
project install, caches. Language notes:

- **Rust:** `cargo-codspeed` is installed at the given version, with the CI cargo tools. Keep it equal
  to the `codspeed-criterion-compat` or `codspeed-divan-compat` version in `Cargo.lock`. Put the
  `[[bench]] harness = false` targets in the workspace, and `build` runs `cargo codspeed build`.
- **Python:** set `python-version-file`. CodSpeed traces the interpreter `actions/setup-python`
  installs, and the workflow tells uv to use it (`UV_PYTHON_PREFERENCE=only-system`). Run
  `uv run pytest <dir> --codspeed` with `pytest-codspeed`.
- **TypeScript:** `@codspeed/vitest-plugin`, and `npx vitest bench --run` as the command. Run the
  benchmarks under Node.

## Duplicate benchmarks

CodSpeed does not support the same benchmark running twice in one workflow. A matrix over `mode` is
fine. A matrix over `arch` may be flagged ("benchmark ran multiple times"). If CodSpeed comments on
that, add the architecture to the benchmark name. Both jobs export `CODSPEED_BENCH_ARCH` (`x64` or
`arm64`) for that purpose, for example in pytest:

```python
ARCH = os.environ.get("CODSPEED_BENCH_ARCH", platform.machine())
def pytest_generate_tests(metafunc):
    if "bench_arch" in metafunc.fixturenames:
        metafunc.parametrize("bench_arch", [ARCH], ids=[ARCH])
```

## Benchmarks never assert a time

A benchmark measures. It does not fail on a duration. Keep setup out of the measured region, keep
each benchmark deterministic and CPU-bound, and move anything over about 5 seconds, or that does
I/O, threads or subprocesses, to walltime.

## Renovate

The action is pinned by digest (`CodSpeedHQ/action`, v5.8.3). Group it with `cargo-codspeed`, the
`codspeed-*-compat` crates, `pytest-codspeed` and `@codspeed/*` so they move together.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `command` | string | required | Benchmark command, run by the CodSpeed action under the profiler, for example `cargo codspeed run`, `uv run pytest tests/benchmarks --codspeed` or `npx vitest bench --run`. |
| `build` | string | `""` | Command run before the benchmarks, in root, for example `cargo codspeed build`. Empty for none. |
| `root` | string | `.` | Directory the build and the benchmark command run in, relative to the repository root. |
| `setup` | string | `{}` | JSON object of actions/setup-ci inputs, for example {"tools": "rust", "install": "none"} or {"install-args": "--all-packages"}. Empty installs the tools in mise.toml and the project dependencies. |
| `cargo-codspeed` | string | `""` | Version of cargo-codspeed to install with the CI cargo tools, for example 6.2.0. Keep it equal to the codspeed-*-compat crate in Cargo.lock. Empty for none. |
| `python-version-file` | string | `""` | A file actions/setup-python reads (for example .python-version). CodSpeed traces the interpreter that setup-python installs, not one uv downloaded, so uv is told to use it. Empty for none. |
| `mode` | string | `simulation` | CodSpeed mode of the hosted jobs: simulation, memory or simulation,memory. |
| `arch` | string | `["x64"]` | JSON list of architectures for the simulation jobs: ["x64"] or ["x64","arm64"]. Arm runs on ubuntu-24.04-arm (free on public repositories, billed on private ones). |
| `macro` | string | `none` | Walltime jobs on CodSpeed macro runners: none, gen1 (arm64 Graviton, $0.032/min), gen2 (x64 Ryzen 9950X, $0.064/min) or both. Run only when a trigger below allows it. |
| `macro-command` | string | `""` | Benchmark command for the macro jobs. Empty uses `command`. |
| `macro-build` | string | `""` | Build command for the macro jobs. Empty uses `build`. |
| `macro-test` | boolean | `false` | The caller passes its workflow_dispatch input here: true lets a manual dispatch run the macro jobs. A dispatch without it runs simulation only, because CodSpeed backtests use dispatch and would spend credits. |
| `release` | boolean | `false` | True when the rc-gate calls this workflow on a release candidate. Allows the macro jobs. |
| `timeout-minutes` | number | `30` | Timeout of each simulation job. |
| `macro-timeout-minutes` | number | `15` | Timeout of each macro job. It caps the credits one run can spend at the rate times this. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
