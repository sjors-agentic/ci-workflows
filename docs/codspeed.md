# codspeed.yml

Uploads one repository's benchmarks to [CodSpeed](https://codspeed.io). CodSpeed compares the
run with the base branch on its side and posts the check **CodSpeed Performance Analysis** and a
PR comment. This workflow compares nothing and returns nothing. It is report-only: keep it out of
every ruleset and every `ci-gate` need. The hard gate is a separate decision (bead grp-tmu.30.1.1).

Two kinds of job:

| Job | Runner | Mode | Cost | Runs on |
|---|---|---|---|---|
| `simulation`, one per `arch` (`pr-arch` on a pull request) | `ubuntu-24.04`, `ubuntu-24.04-arm` | `mode` (`simulation,memory` by default); `pr-mode` on a pull request (`simulation` by default) | no CodSpeed credits; arm is free on public repositories and billed on private ones | push to the default branch, pull_request, schedule, workflow_dispatch, a release candidate |
| `macro`, one per generation | CodSpeed bare metal, Gen 1 `codspeed-macro-arm64-graviton-ubuntu-22-04`, Gen 2 `codspeed-macro-x64-ryzen-9950x-ubuntu-24-04` | `walltime` | Gen 1 $0.032/min, Gen 2 $0.064/min, from the org's credits | the `macro-schedule` cron, workflow_dispatch with `macro-test: true`, `release: true`, a same-repository pull request that carries the `macro-label` label (default `bench:macro`); never a fork pull request |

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
    types: [opened, synchronize, reopened, labeled]  # `labeled` only to start bench:macro; see below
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
      mode: simulation,memory          # the default off pull requests: Memory costs no credits
      pr-mode: simulation              # the default on a pull request
      paths: '["src/**", "benches/**", "Cargo.toml", "Cargo.lock"]'  # a pull request runs only when one matches
      macro: none                      # none, gen1, gen2 or both
      macro-schedule: "17 3 * * *"     # only this cron runs the macro jobs
      macro-label: bench:macro         # the default; "" turns the PR label path off
      macro-test: ${{ inputs.macro_test || false }}
```

Never add `merge_group`. The CodSpeed runner rejects it ([CodSpeedHQ/action#126](https://github.com/CodSpeedHQ/action/issues/126)),
and a required check that never reports would stall the queue. Both jobs skip it.

All CodSpeed jobs of a repository belong in one caller workflow. The caller must not use a
workflow-level `paths:` filter: a push to the default branch must always record the baseline. Pass
the `paths` input instead, which applies to pull requests only. Keep `cancel-in-progress` for pull
requests only.

## The pull-request budget

A benchmark run on a pull request is report-only, but it still holds the PR open until it ends. A
PR targets 5 minutes or less of wall time. So on a pull request:

- **`pr-mode`** (default `simulation`) replaces `mode`. Simulation is the mode CodSpeed compares
  against the baseline. Each extra mode reruns every benchmark.
- **`pr-arch`** (default `["x64"]`) replaces `arch`. An arm leg runs on the default branch, the
  schedule and the release candidate.
- **`paths`**: a JSON list of globs ([dorny/paths-filter](https://github.com/dorny/paths-filter)
  syntax). The benchmarks run only when a changed file matches one. Name the benchmarked code, the
  benchmarks, their fixtures and the manifests. A pull request that matches none writes a notice
  and starts no benchmark job. Without `paths`, every pull request runs them.
- **No walltime by default.** The macro jobs run on a pull request only on request: label the PR
  `bench:macro` (the `macro-label` input; an empty string turns the path off). The name is matched
  exactly, without trimming whitespace. The jobs run what `macro` names (Gen 1, Gen 2 or both) on
  every push to that PR while the label stays, and a `macro` of `none` runs nothing. A pull request
  whose changed files miss `paths` starts no macro job, labelled or not. A fork pull request never
  runs them, with or without the label: the plan requires the head repository to equal the base
  repository. `pull_request_target` and `merge_group` never run them either.
- **A label** added to a pull request starts no simulation run: `simulation` skips every `labeled`
  event. The caller keeps `labeled` in its `pull_request` types **only** when it wants `bench:macro`,
  and only in the codspeed caller, never in `ci.yml`. A `labeled` event for any other label starts
  nothing either: the plan returns no walltime legs unless the added label is `macro-label`. A caller
  that does not use `bench:macro` drops `labeled`.
- **Cost.** The label starts paid runners: Gen 1 $0.032/min, Gen 2 $0.064/min, from the org's CodSpeed
  credits, once per push while the label is on. Remove the label to stop. The result stays
  report-only: CodSpeed posts its own comparison, and this workflow joins no ruleset.

When even that run exceeds the budget, keep the benchmark family off pull requests. It then runs on
the default branch, the schedule and the release candidate only.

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

A first job checks the inputs. Both jobs need it. It rejects:

- a `mode` or `pr-mode` other than `simulation`, `memory` and `simulation,memory` (walltime is the
  macro jobs' mode);
- an `arch` or `pr-arch` list with anything but `x64` and `arm64`;
- a `macro` value other than `none`, `gen1`, `gen2` and `both`;
- a `paths` value that is not a non-empty JSON list of globs.

## Static matrix

The `check` job checks the inputs, filters by `paths` and plans the macro jobs. It takes 6 to 12 s.
A caller that passes no `paths` and `macro: none` can pass `static-matrix: true`, which skips that job.
The simulation job then runs on `arch` (`pr-arch` on a pull request) in `mode` (`pr-mode`), and
checks the inputs in its own first step. That step runs the check job's script
(`scripts/snippets/codspeed-inputs.sh`). With `static-matrix`, a non-empty `paths` or a `macro` other
than `none` fails every simulation job, so the workflow never ignores an input. A bad `arch` fails the
matrix before any job starts.

On a labeled pull request, only the check job runs. With `static-matrix` it runs there too, and
refuses `paths` or a `macro` other than `none`. Without `static-matrix`, the simulation job starts only
after the check job succeeded.

## Walltime on macro runners

Set `macro: gen1`, `gen2` or `both`, and `macro-command` (and `macro-build`) when the macro jobs
run other benchmarks than the simulation. Which legs an event starts is decided in
`scripts/ciwf/codspeed.py`, and `tests/test_codspeed.py` walks every trigger:

- **Gen 1** (arm64) is the automatic leg, when `macro` is `gen1` or `both`:
  - a `schedule` event whose cron equals a non-empty `macro-schedule`;
  - `release: true`.
- A **pull request** starts macro jobs only when it comes from the same repository, carries the
  `macro-label` label (default `bench:macro`) and, with `paths`, changes a matching file. It then
  runs what `macro` names, on every push while the label stays. A fork pull request never does, with
  or without the label, and `release: true` does not change that.
- The merge queue and `pull_request_target` never start a macro job, also with `release: true`.
- **Gen 2** (x64) runs on a `workflow_dispatch` with `macro-test: true`, and on a labelled
  same-repository pull request, when `macro` is `gen2` or `both`. `macro: gen2` alone starts nothing
  on the schedule or a release candidate.
- A plain dispatch runs simulation only, because CodSpeed uses dispatch for backtests.

**Upgrading from v3.1.0.** There a pull request never started a macro job. Now a caller with
`macro: gen1` (or `gen2`, `both`) and `labeled` in its `pull_request` types incurs charges as soon as
someone adds `bench:macro`, with no change to its workflow. Dropping `labeled` alone does not
restore the v3.1.0 behaviour: `synchronize` still runs the macro jobs on every push while the label
is on the PR. Set `macro-label: ""` to restore it. A caller with `macro: none` is unaffected.

Hobby includes $50 of credits a month, shared by the organization, with no rollover; when they run
out CodSpeed pauses the macro jobs until the next month. The workflow adds no spend guard: the macro
jobs have the same `timeout-minutes` as the simulation jobs.

Macro runners need an organization (not a personal account) and public repositories allowed in the
org's Default runner group. Require approval for workflows from outside contributors, because a fork
pull request could otherwise run its own workflow on the macro runners.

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
| `pr-mode` | string | `simulation` | The mode on a pull request, in place of mode: simulation (default), memory or simulation,memory. Each mode adds a benchmark run. |
| `pr-arch` | string | `["x64"]` | JSON list of architectures on a pull request, in place of arch. The default runs x64 only. |
| `paths` | string | `""` | JSON list of globs (dorny/paths-filter). A pull request runs the benchmarks only when a changed file matches one. Empty: every pull request runs them. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `macro` | string | `none` | Walltime jobs on CodSpeed macro runners: none, gen1 (arm64 Graviton, $0.032/min), gen2 (x64 Ryzen 9950X, $0.064/min) or both. Schedule and release candidate run Gen 1 only; a dispatch with macro-test runs what macro names. On a pull request only with macro-label, from the same repository. |
| `macro-schedule` | string | `""` | The cron expression (the exact string in the caller's on.schedule) on which the macro jobs run. Another cron of the caller runs simulation only. Empty: no scheduled walltime. |
| `macro-command` | string | `""` | Benchmark command for the macro jobs. Empty uses `command`. |
| `macro-build` | string | `""` | Build command for the macro jobs. Empty uses `build`. |
| `macro-test` | boolean | `false` | The caller passes its workflow_dispatch input here: true lets a manual dispatch run the macro jobs. A dispatch without it runs simulation only, because CodSpeed backtests use dispatch. |
| `macro-label` | string | `bench:macro` | A pull request from the same repository that carries this label runs the macro jobs (what macro names; the caller keeps `labeled` in its pull_request types). A fork pull request never does, and neither does one whose changed files miss `paths`. The name is matched exactly, without trimming. Empty: no label path. |
| `release` | boolean | `false` | True when the rc-gate calls this workflow on a release candidate. Allows the macro jobs. |
| `timeout-minutes` | number | `30` | Timeout of each job, simulation and macro. |
| `static-matrix` | boolean | `false` | True skips the check job: simulation runs on arch (pr-arch on a pull request) in mode (pr-mode) and checks the inputs itself. Needs empty paths and macro none, which need the check job (docs/codspeed.md#static-matrix). |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
