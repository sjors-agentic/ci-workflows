# codspeed.yml

Uploads one repository's benchmarks to [CodSpeed](https://codspeed.io). CodSpeed compares the
run with the base branch on its side and posts the check **CodSpeed Performance Analysis** and a
PR comment. This workflow compares nothing and returns nothing. It is report-only: keep it out of
every ruleset and every `ci-gate` need. The hard gate is a separate decision (bead grp-tmu.30.1.1).

Two kinds of job:

| Job | Runner | Mode | Cost | Runs on |
|---|---|---|---|---|
| `simulation`, one per `arch` | `ubuntu-24.04`, `ubuntu-24.04-arm` | `mode` (`simulation,memory` by default) | no CodSpeed credits; arm is free on public repositories and billed on private ones | push to the default branch, pull_request, schedule, workflow_dispatch, a release candidate |
| `macro`, one per generation | CodSpeed bare metal, Gen 1 `codspeed-macro-arm64-graviton-ubuntu-22-04`, Gen 2 `codspeed-macro-x64-ryzen-9950x-ubuntu-24-04` | `walltime` | Gen 1 $0.032/min, Gen 2 $0.064/min, from the org's credits | the `macro-schedule` cron, workflow_dispatch with `macro-test: true`, a pull request labeled `bench:macro`, `release: true` |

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
  schedule: [{ cron: "17 3 * * *" }]  # nightly; `macro-schedule` below names the cron that runs walltime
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
      build: cargo codspeed build -m simulation -m memory
      command: cargo codspeed run
      arch: '["x64"]'
      mode: simulation,memory          # the default: Memory costs no credits
      macro: none                      # none, gen1, gen2 or both
      macro-schedule: "17 3 * * *"     # only this cron runs the macro jobs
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
3. **schedule** runs simulation, and the macro jobs when `macro` is `gen1` or `both` and the cron equals
   a non-empty `macro-schedule`. A caller with a nightly and a weekly cron puts the weekly one
   in `macro-schedule` to run walltime weekly and simulation every night. Without `macro-schedule`
   no cron runs walltime.
4. **release candidate**: the repository's release-candidate workflow calls this workflow with
   `release: true` on an rc tag. The same `command` and `mode` run, and the macro jobs run too.

   ```yaml
   jobs:
     bench:
       uses: sjors-agentic/ci-workflows/.github/workflows/codspeed.yml@<40-hex> # vX.Y.Z
       permissions: { contents: read, id-token: write }
       with:
         cargo-codspeed: 6.2.0
         build: cargo codspeed build -m simulation -m memory
         command: cargo codspeed run
         macro: gen1
         macro-build: cargo codspeed build -m walltime
         release: true
   ```

## Baselines need the full suite

CodSpeed fills a benchmark missing from a run with the last result on the base branch ([partial
runs](https://codspeed.io/docs/features/partial-runs)), so a pull request may run only the
benchmarks its change affects. The baseline must then be complete: **push to the default branch,
`schedule` and the release candidate run every benchmark.** A caller that selects benchmarks on a
pull request does that only on the `pull_request` event. A benchmark that exists only in the
walltime set gets its baseline from the `macro-schedule` run.

## Inputs are checked

A first job rejects `mode` values other than `simulation`, `memory` and `simulation,memory` (walltime is the macro jobs' mode), an `arch` list with anything but `x64` and `arm64`, and a `macro` value other than `none`, `gen1`, `gen2` and `both`. Both jobs need it.

## Walltime on macro runners

Set `macro: gen1`, `gen2` or `both`, and `macro-command` (and `macro-build`) when the macro jobs
run other benchmarks than the simulation. Which legs an event starts is decided in
`scripts/ciwf/codspeed.py`, and `tests/test_codspeed.py` walks every trigger:

- **Gen 1** (arm64) is the automatic leg, when `macro` is `gen1` or `both`:
  - a `schedule` event whose cron equals a non-empty `macro-schedule`;
  - `release: true`;
  - a `pull_request` from this repository with the label `bench:macro`. A fork cannot reach the
    runner, `release: true` too, and another label does not start another run.
- **Gen 2** (x64) runs only on a `workflow_dispatch` with `macro-test: true`, when `macro` is `gen2`
  or `both`. `macro: gen2` alone starts nothing on the automatic triggers.
- A plain dispatch runs simulation only, because CodSpeed uses dispatch for backtests.

Hobby includes $50 of credits a month, shared by the organization, with no rollover; when they run
out CodSpeed pauses the macro jobs until the next month. The workflow adds no spend guard: the macro
jobs have the same `timeout-minutes` as the simulation jobs.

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

- **Rust:** `cargo-codspeed` is the release binary from `CodSpeedHQ/codspeed-rust` for the runner's
  architecture, checked against a sha256 pinned in the workflow (6.2.0 is known; another version fails
  until its checksums are added). Keep it equal to the `codspeed-criterion-compat` or
  `codspeed-divan-compat` version in `Cargo.lock`. Put the `[[bench]] harness = false` targets in the
  workspace. The build must name the modes the run uses: `cargo codspeed build -m simulation -m memory`
  (one build serves both), and `macro-build: cargo codspeed build -m walltime` for the macro jobs.
- **Python:** `mode: simulation,memory` needs `pytest-codspeed>=4.3.0`. Set `python-version-file`. CodSpeed traces the interpreter `actions/setup-python`
  installs, and the workflow tells uv to use it (`UV_PYTHON_PREFERENCE=only-system`). Run
  `uv run pytest <dir> --codspeed` with `pytest-codspeed`.
- **TypeScript:** `@codspeed/vitest-plugin` (5.2.0 or later for Memory), and `npx vitest bench --run` as the command. Run the
  benchmarks under Node.

## Executables

Leave `command` empty to benchmark programs instead of a test framework. The CodSpeed action then
runs the `exec` entries of a `codspeed.yml` in `root` ([CLI](https://codspeed.io/docs/benchmarks/cli-commands)):
`build` makes the executable first, with its debug symbols kept (for Rust,
`CARGO_PROFILE_RELEASE_STRIP=none CARGO_PROFILE_RELEASE_DEBUG=line-tables-only cargo build --release`)
and linked dynamically, because simulation rejects a static executable. The command must exit 0,
and the measured time includes process start-up. The macro jobs run the same entries unless
`macro-command` names another run.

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
| `command` | string | `""` | Benchmark command, run by the CodSpeed action under the profiler, for example `cargo codspeed run`, `uv run pytest tests/benchmarks --codspeed` or `npx vitest bench --run`. Empty runs the `exec` benchmarks of the codspeed.yml in root (CodSpeed CLI). |
| `build` | string | `""` | Command run before the benchmarks, in root, for example `cargo codspeed build`. Empty for none. |
| `root` | string | `.` | Directory the build and the benchmark command run in, relative to the repository root. |
| `setup` | string | `{}` | JSON object of actions/setup-ci inputs, for example {"tools": "rust", "install": "none"} or {"install-args": "--all-packages"}. Empty installs the tools in mise.toml and the project dependencies. |
| `cargo-codspeed` | string | `""` | Version of cargo-codspeed to install, as the release binary from CodSpeedHQ/codspeed-rust checked against a pinned sha256 (6.2.0 is known). Keep it equal to the codspeed-*-compat crate in Cargo.lock. Empty for none. |
| `python-version-file` | string | `""` | A file actions/setup-python reads (for example .python-version). CodSpeed traces the interpreter that setup-python installs, not one uv downloaded, so uv is told to use it. Empty for none. |
| `mode` | string | `simulation,memory` | CodSpeed mode of the hosted jobs: simulation, memory or simulation,memory. Memory costs no credits, so both are the default. A Rust build needs the same modes: `cargo codspeed build -m simulation -m memory`. |
| `arch` | string | `["x64"]` | JSON list of architectures for the simulation jobs: ["x64"] or ["x64","arm64"]. Arm runs on ubuntu-24.04-arm (free on public repositories, billed on private ones). |
| `macro` | string | `none` | Walltime jobs on CodSpeed macro runners: none, gen1 (arm64 Graviton, $0.032/min), gen2 (x64 Ryzen 9950X, $0.064/min) or both. The automatic triggers (schedule, release candidate, label) run only Gen 1. Gen 2 runs on a workflow_dispatch with macro-test. |
| `macro-schedule` | string | `""` | The cron expression (the exact string in the caller's on.schedule) on which the macro jobs run. Another cron of the caller runs simulation only. Empty: no scheduled walltime. |
| `macro-command` | string | `""` | Benchmark command for the macro jobs. Empty uses `command`. |
| `macro-build` | string | `""` | Build command for the macro jobs. Empty uses `build`. |
| `macro-test` | boolean | `false` | The caller passes its workflow_dispatch input here: true lets a manual dispatch run the macro jobs. A dispatch without it runs simulation only, because CodSpeed backtests use dispatch. |
| `release` | boolean | `false` | True when the rc-gate calls this workflow on a release candidate. Allows the macro jobs. |
| `timeout-minutes` | number | `30` | Timeout of each job, simulation and macro. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
