# bench.yml

One benchmark tool per call. It runs the tool on the head and on a baseline, then writes the
change per benchmark to the job summary. It is report-only: a regression turns the `verdict`
output to `fail` and adds a warning, and the job stays green. Only `gate: true` can fail it, and
only for instruction counts (see [Gating](#gating)).

| `runner` | Tool (pinned) | Measures | Default command | May gate |
|---|---|---|---|---|
| `criterion` | criterion, from the project's `Cargo.toml` | median wall time | `cargo bench` | no |
| `gungraun` | gungraun and `gungraun-runner` (the version in `Cargo.lock`), plus Valgrind | instructions (`Ir`) | `cargo bench` | yes |
| `pytest-benchmark` | pytest-benchmark 5.3.1, added with `uv run --with` | median wall time | `uv run --with pytest-benchmark==5.3.1 pytest --benchmark-only --benchmark-json …` | no |
| `go` | `go test -bench`, read as benchstat reads it | median ns/op over `-count 5` | `go test -run '^$' -bench . -count 5 ./...` | no |
| `vitest` | `vitest bench`, the project's own version | median latency | `npx --no-install vitest bench --run --reporter=json …` | no |
| `hyperfine` | hyperfine 2.0.0 | median wall time (schema 1 and 2) | none: set `command` | no |
| `codspeed` | CodSpeed action 5.8.3, `simulation` mode | instructions, compared by CodSpeed | none: set `command` | no |

## Calling it

```yaml
bench:
  uses: sjors-agentic/ci-workflows/.github/workflows/bench.yml@<40-hex> # vX.Y.Z
  with:
    runner: criterion
```

A hyperfine call names the command, and the command writes the JSON where the workflow looks:

```yaml
with:
  runner: hyperfine
  command: hyperfine --warmup 3 --export-json "$CIWF_BENCH_OUT/hyperfine.json" './target/release/tool --version'
```

`command` replaces the default. It runs with bash in `root`. `$CIWF_BENCH_OUT` names an empty
directory for the run.

- pytest-benchmark, hyperfine and Vitest write JSON there, and the workflow reads every `*.json`.
- go prints to standard output, and the workflow reads that.
- criterion and gungraun write under `target/` in `root` (`$CARGO_TARGET_DIR` when set; a relative
  one is resolved in each checkout, as Cargo does), so `root` is the Cargo workspace. Each run
  starts by deleting its own runner's directory, `target/criterion` or `target/gungraun`.

## Comparing

- `compare: base` (default). The job checks the base commit out as a git worktree outside the
  workspace. Cargo then does not take it for part of the head's workspace. The job runs the
  command there, then on the head. Both runs share the runner and the build is cold twice. The base is
  the pull request's base, the merge group's base, or the push's previous tip. The checkout is a
  full clone in this mode. If the base commit is absent or its command fails, the job compares
  nothing and the verdict is `empty`.
- `compare: baseline`. The job restores the baseline that a trusted run saved, then runs the
  head. A push or schedule on the default branch, or a merge group, saves its head as the next
  baseline. It saves only a head that ran, was readable and measured at least one benchmark. The
  first such run seeds a missing baseline. Pull requests only restore ([caching.md](caching.md)).
  The baseline is an Actions cache entry, not an artifact. A download of another run's artifact
  needs `actions: read`, which this workflow does not have. The key holds the runner, root, a
  hash of the command, OS, architecture and runner type. So `a/b` and `a-b` keep separate
  baselines, and a changed command starts a new series. The mode needs `cache: true`. Every run
  also uploads its results as the `bench-<runner>-<root>-<random>` artifact. The suffix is random
  per call, so two calls in one run do not collide.

On the first push of a branch there is no previous tip. The job benchmarks the head, compares
nothing and reports `empty`.

A benchmark is a regression when its change is at least `threshold-pct` (default 10). The
workflow compares only the benchmarks that exist in both runs.

## Gating

`gate: true` works for `gungraun` only. Wall time on a shared or pool runner is
noisier than a typical regression. A call that asks another runner for a gate fails with an
error annotation. With a gate on, `threshold-pct` must be at least 5.

The gate fails the job only for a benchmark that a person marked `gating`. A name is marked when
one of its segments starts with `gating`. The workflow splits names on `::`, `/`, `.`, `>` and
spaces.

- gungraun: name the benchmark group or function `gating_…`. The full name is
  `<module_path>[.<id>]`, for example `bench::gating_parse::run` or `bench::parse::gating_run`.
- codspeed: no gate here. CodSpeed compares the runs on its side and returns no result to this
  workflow, so `gate: true` is refused with an error. Make the CodSpeed status check a required
  check, and set its threshold in CodSpeed.

Run gated benchmarks in the heavy tier, not on every pull request.

## What each runner needs

- gungraun: the project locks `gungraun` in `Cargo.lock`. The workflow installs the same
  `gungraun-runner` version with taiki-e/install-action, which checks the sha256 in its
  manifest. The base commit's lockfile picks the runner for the base run. The head's lockfile
  picks it for the head run. A pull request that bumps gungraun still compares. If the manifest
  lacks a version, the install fails. Valgrind comes from `apt` and needs root or passwordless
  sudo. The pool image may lack it. Then the step prints a notice,
  the benchmark steps do not run, and the verdict is `empty`. The workflow reads summary schema
  v7 (gungraun 0.20). Unreadable results give the verdict `error` for the head, which fails a gate, and an
  `empty` comparison for the base. Unreadable means another schema version, a summary without
  `profiles`, a non-numeric count or broken JSON.
- codspeed: its own job on a fixed GitHub-hosted runner. A `runs-on` that is not an `ubuntu-*`
  label is refused with an error, so the token never reaches the caller's runner. The action's
  own instrument cache is off, because it would save on a pull request. The token is the optional `codspeed-token` secret, and a
  public repository can omit it. CodSpeed's OIDC login needs `id-token: write`, which this
  workflow does not request. The action runs your `command` (for example `cargo codspeed run`),
  so the language tools must already be on the runner. The job uploads the run and reports
  `empty`: it compares nothing itself, and a failed upload is an `error`. Untested against a live
  CodSpeed account.
- Vitest: the workflow installs the lockfile's dependencies under `root` in the head checkout and
  again in the base worktree. It reads `benchmarks[].tasks[].latency` (the p50, else the mean) and
  names a benchmark `file > test > benchmark > task`, with the file relative to the checkout. That shape comes from the types shipped in vitest
  5.1.2; it is untested against a real run.
- hyperfine: the median of `summary.time_wall_clock` (hyperfine 2) or the result's `median`
  (hyperfine 1). A result without wall time is skipped.
- pytest-benchmark: `pytest` is a project dependency. The workflow installs uv at its pinned
  version.

## Routing

`runs-on` is a label or JSON, as in [lint.md](lint.md). Routing is best-effort. The same call
can land on a different machine, and wall times from different machines do not compare. Keep the
runs of one baseline on one runner class. Jobs that need Docker, secrets or write grants stay
on hosted runners. The workflow does not assume root or a writable `/usr/local`.

## What it never does

- Fail on a wall-time regression.
- Gate on a benchmark that nobody marked `gating`.
- Fail a report-only call because a tool or dependency install failed. The verdict is `error`
  and the results are not saved. A gate fails.
- Send the CodSpeed token to the runner that `runs-on` picks.
- Write to the repository, a pull request or a check. It has `contents: read` only.
- Use a benchmark tool's own comparison. It reduces both sides to one number per benchmark and
  compares them itself.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `runner` | string | required | criterion, gungraun, pytest-benchmark, go, vitest, hyperfine or codspeed. Only gungraun may gate. codspeed uploads the run to CodSpeed and compares nothing here. |
| `command` | string | `""` | Replaces the default command. Runs in root with $CIWF_BENCH_OUT set. Hyperfine and codspeed need one. Runners that write JSON write it to $CIWF_BENCH_OUT. |
| `compare` | string | `base` | base: benchmark the base commit, then the head, in this job. baseline: compare with the baseline a trusted run saved (needs cache: true). codspeed ignores it. |
| `threshold-pct` | number | `10` | Percent change that counts as a regression. At least 5 when gate is true. |
| `gate` | boolean | `false` | Fail the job on a regression of a benchmark marked `gating`. gungraun only; codspeed is refused a gate. |
| `root` | string | `.` | Directory the command runs in (the Cargo workspace, Go module, Python or JS project), relative to the repository root. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). Best-effort routing. codspeed always runs on a GitHub-hosted runner and refuses a runs-on that is not an ubuntu-* label. |
| `timeout-minutes` | number | `30` | Job timeout. compare base builds the base commit as well. |
| `cache` | boolean | `true` | Restore and save the baseline cache (compare baseline). Only trusted runs save it (docs/caching.md). false disables every GitHub cache. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass, fail (a regression at or above threshold-pct; the job still passes unless the gate trips), error (no readable head results, or a setup step failed) or empty (nothing compared; always the case for codspeed). |
| `regressions` | JSON array of {"name", "base", "head", "unit", "pct", "gating"} for each regression. Empty for codspeed: CodSpeed reports its own. |

#### Secrets

| Secret | Required | Description |
|---|---|---|
| `codspeed-token` | no | CodSpeed upload token. Optional for a public repository. Reaches the codspeed job only, never the bench job. |

<!-- interface:end -->
