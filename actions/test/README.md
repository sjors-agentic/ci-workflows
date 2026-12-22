# actions/test

Runs one test runner on one shard. It writes the failed tests to the step summary, and uploads
the JUnit report and the coverage file as artifacts. It fails when a test fails or no test ran.

```yaml
steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with: {persist-credentials: false}
  - uses: sjors-agentic/ci-workflows/actions/setup-ci@<40-hex> # vX.Y.Z
    with:
      tools: rust@1.100.1
      cargo-tools: cargo-nextest
  - uses: sjors-agentic/ci-workflows/actions/test@<40-hex> # vX.Y.Z
    with:
      runner: nextest
      features: serde
      doctests: true
```

Call `setup-ci` first. It installs the tools and owns every cache. On hosted runners it runs
rust-cache with `save-if` from `may-save`. On the pool it points Rust at the host's sccache, read
only unless the job may save. A Rust caller therefore needs no cache-plan, rust-cache or sccache
steps of its own. `test.yml` wraps both actions in an `os` by shard matrix
([docs/test.md](../../docs/test.md)). Call the actions directly only for a job with steps of its
own.

The job needs `permissions: contents: read`. `coverage-upload: codecov` also needs
`id-token: write`. It fails on any runner that is not GitHub-hosted, because OIDC is a write
grant.

## Runners

| `runner` | Command (`command` replaces it) | Shard | JUnit | Coverage |
|---|---|---|---|---|
| `nextest` | `cargo nextest run --workspace --locked --profile ci` | `--partition hash:k/n` | a tool config adds `[profile.ci.junit]`, and `.config/ciwf/nextest.toml` ([preset](../../docs/presets/nextest.md)) is passed too when present; a repository's own `.config/nextest.toml` keeps precedence key by key | `cargo llvm-cov nextest --lcov` or `--cobertura` (needs `cargo-llvm-cov` and the `llvm-tools-preview` component) |
| `pytest` | `uv run pytest -q` | `pytest-split` (`--splits n --group k`) when importable, else test files hashed | `--junitxml` | `--cov --cov-report=lcov:` or `xml:` (needs pytest-cov) |
| `vitest` | `<pm> vitest run`, with pnpm, bun or npx chosen by the lockfile | `--shard=k/n` | `--reporter=junit` | `--coverage.reporter=lcov` or `cobertura` (needs `@vitest/coverage-v8`) |
| `bun` | `bun test` | test files hashed | `--reporter=junit` | `--coverage-reporter=lcov` |
| `go` | `go test -race` through gotestsum 1.13.0 (`mise exec`) | packages from `go list` hashed | `gotestsum --junitfile` | `-coverprofile` (a Go cover profile) |
| `playwright` | `<pm> playwright test` | `--shard=k/n` | `--reporter=line,junit` | none |
| `custom` | `command`, with `{k}` and `{n}` replaced | in the command | `junit-path` | `coverage-path` |

- `--workspace` is left out when `args` names a package (`-p`), as astro-up's
  `-p astro-up-core -p astro-up-cli` does.
- `features` takes `all-features` or a comma list, for nextest, llvm-cov and the doctests.
- `doctests: true` runs `cargo test --doc --locked` on shard 1 after nextest, because nextest does
  not run doctests.
- `archive` runs a `cargo nextest archive` file with `--workspace-remap` instead of building.
- `go` reports `-race not run` as a notice when cgo is unavailable (`CGO_ENABLED=0` or no C
  compiler), and then runs without it. With a `go.work`, every module's `./...` is tested.
- `shard-strategy: hash` hashes test files (Go: packages) for every runner. A hash shard
  with no files fails with `shard k/n has no ...`; lower the shard count.

## Timings, retries, quarantine, changed-only runs

Every input here is off by default except `durations` and `uv-compile-bytecode`. The page
[docs/test.md](../../docs/test.md#inputs-by-example) shows each by example; this is the reference.

| Input | Values | Effect |
|---|---|---|
| `durations` | N, default 20 | Lists the N slowest tests in the step summary, from the JUnit `time`. pytest also gets `--durations=N`. A positive N uploads `junit-<id>` on a trusted default-branch run, even when the tests pass. A trusted run is a push to that branch, or a schedule. The file is the baseline for a test report. `0` turns both off. |
| `flaky` | `off`, `report`, `fail` | The runner's own per-test retry, on `merge_group` only. Elsewhere the action turns it off and prints a notice. It also passes the runner a zero-retry flag (`--retries 0`, `--reruns 0`, `--retry 0`, `--retries=0`; pytest `--force-reruns 0`). A retry count in the repository's config then cannot apply. A per-test retry setting in vitest or Playwright still wins over the flag. The action then fails the step when it sees a retried test. `fail` also fails the step after any retry. |
| `retries` | 1 to 10, default 2 | Retries per failing test. |
| `quarantine` | `include`, `exclude`, `only` | `exclude` skips the quarantined tests (the gate run), `only` runs just them (the nightly). `include` runs everything. |
| `quarantine-file` | path | nextest only: a file holding the filterset. |
| `affected` | `off`, `auto` | On a pull request, vitest and Bun get `--changed=<base>` (Bun 1.3.13 or later) and Playwright `--only-changed=<base>`, with the pull request's base sha. vitest and Bun run every test instead when the diff holds a file that is not a script or holds an entry-point script (under `bin/` or `scripts/`, executable, or with a shebang), when the base commit or Bun version is unknown, or on a sharded Bun run; the step prints a notice. The action turns it off on `merge_group`, `push`, `schedule` and the heavy tier (`heavy-tier: true`). `affected: auto` with `--changed` (or Playwright's `--only-changed`) already in `args` or `command` is an error. Other runners have no native mode. |
| `xdist` | `off`, `auto` | pytest `-n auto --dist <xdist-dist>`. `xdist-dist` is `load`, `loadgroup`, `loadscope` or `worksteal`. |
| `uv-compile-bytecode` | `true`, `false` | Sets `UV_COMPILE_BYTECODE=1` for the run unless the runner already sets it. setup-ci has the same input, off by default; test.yml turns both on. |

Retries per runner:

| Runner | Flags | Retried tests are found in |
|---|---|---|
| `nextest` | `--retries N`; `fail` adds `--flaky-result fail` | JUnit `flakyFailure`, `flakyError`, `rerunFailure`, `rerunError` |
| `pytest` | `--reruns N` (pytest-rerunfailures), plus `-p ciwf_pytest_events` | a small pytest plugin the action writes to the runner temp dir. It records each rerun event. The rerun plugin's JUnit output differs by version: 16.1 writes one `testcase` for a fail-then-pass test, 16.7 two. Repeated `testcase` entries are collapsed to the last attempt. |
| `go` | gotestsum `--rerun-fails=N --rerun-fails-max-failures=10 --packages <targets>` | JUnit: one `testcase` per attempt (`untested` against gotestsum) |
| `vitest` | `--retry N` | a small reporter the action writes to the runner temp dir, because vitest's JUnit does not mark a retry. It reads `TestCase.diagnostic().retryCount` (vitest 3 or later). An id is the file (relative to the working directory), the full test name and `[project]` when the project has a name. |
| `playwright` | `--retries=N`; `fail` adds `--fail-on-flaky-tests` | a JSON report: any test with more than one attempt, which covers `flaky` and retries used up. Ids are file, describe titles, title and `[project]`. |
| `bun`, `custom` | none | none: the notice says no test is retried |

Runner `go` rejects `coverage` together with `flaky`: gotestsum writes the cover profile again on each rerun, so the profile would hold only the last run. Turn one off, or run coverage in a job without `flaky`.

Playwright projects with one name stay apart: the id gets the project id added.

Every retried test goes to the step summary and the `flaky` output (a JSON list), under a note
that each needs a bead. The summary list is never cut at 50 and is written with `junit: off` too.
A retry is a stopgap.

With `flaky: fail`, or when `flaky` was forced off, a missing, unreadable or wrong-shaped vitest or
Playwright retry report fails the step. With `report` it is a warning, and the list may be
incomplete.

Quarantine per runner:

| Runner | `exclude` | `only` |
|---|---|---|
| `nextest` | `-E 'not (<filterset>)'` | `-E '(<filterset>)'` |
| `pytest` | `-m "not quarantine"` | `-m quarantine` |
| `vitest` | `--testNamePattern` with a negative lookahead on `@quarantine` | `--testNamePattern=@quarantine` |
| `playwright` | `--grep-invert=@quarantine` | `--grep=@quarantine` |

- Nothing configured means nothing happens, and a notice says so. That covers nextest without
  `quarantine-file`, and a runner with no filter. `only` is an error for such a runner.
- `args` must not carry its own `-E` (nextest) or `-m` (pytest).
- The summary lists the quarantined tests in every mode, `include` too: `cargo nextest list`
  (with `quarantine-file`), `pytest --collect-only` (through the same plugin, so a `-q` in `addopts` does not hide the node ids), `vitest list` and `playwright test --list --reporter=list` (the list reporter, so a configured JSON or file reporter does not run).
  With `include` it prints a section only when a test is tagged. It lists nothing when `command`
  replaces the default command of vitest or playwright, and says so for `exclude` and `only`.
- A `quarantine: only` or changed-only run may select no test. That is not a failure for it, and
  nextest gets `--no-tests=pass`, vitest `--passWithNoTests` and Playwright `--pass-with-no-tests`.
- With `quarantine: only` the action skips `doctests` and prints a notice. `cargo test --doc` has no filterset, so it would run every doctest.

`affected` needs the base commit in the checkout (`fetch-depth: 0`). test.yml fetches it when
`affected` is `auto`. Without the commit, the step turns `affected` off and prints a notice.

The action does not pass pnpm `--filter "...[<base>]"`; the owner approved leaving it out. That filter runs the tests once per
package and writes one JUnit report per package. This action keeps one report. vitest's
`--changed` follows imports across workspace projects.

`xdist` and sharding: pytest-split (or the hash shard) picks the tests of this job first. Then
xdist spreads that subset over the CPUs of the runner. pytest-cov combines the worker data itself,
so `coverage` keeps working. `-n auto` counts the CPUs the container shows. On a pool runner with a
CPU quota, that is more than the quota. There, pass `args: -n 2` and leave `xdist` off.

## Results

- A JUnit report with no test cases fails the step. A filter or a shard that selects nothing
  therefore fails. nextest also gets `--no-tests=fail`, and pytest exits 5 by itself.
- `junit: summary` (default) writes the counts and up to 50 failed test names to the step
  summary. It uploads `junit-<id>` (7 days) when the step failed, and on a trusted default-branch
  run while `durations` is positive. `artifact` always uploads it. `off` does neither.
- With `coverage` set, `coverage-<id>` is uploaded (3 days), or sent to Codecov with
  `codecov-action` v7.1.1 and `use_oidc: true`.
- `<id>` is `<name>-<os>-<arch>-<k>of<n>`, with `name` defaulting to
  `<runner>-<working-directory>`. Set `name` when a job runs the same runner twice.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the action's inputs and outputs; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `runner` | string | required | nextest, pytest, vitest, bun, go, playwright or custom. |
| `command` | string | `""` | Replaces the runner's default command. For custom it is the whole command, with {k} and {n} replaced by the shard. |
| `args` | string | `""` | Extra arguments, shell-split and appended to the command. |
| `shard` | string | `1/1` | This job's shard as k/n. |
| `shard-strategy` | string | `native` | native: the runner's own partition, where the runner offers one. hash: hash test files (Go: packages) into n buckets. |
| `junit` | string | `summary` | summary: failed tests to the step summary, the XML uploaded on failure and on a trusted default-branch run (push or schedule; see durations). artifact: always upload. off: neither. |
| `coverage` | string | `off` | off, lcov or cobertura (Go writes a cover profile). |
| `coverage-upload` | string | `artifact` | artifact: upload coverage-<id>. codecov: codecov-action with OIDC; hosted runners only, and the job needs id-token: write. |
| `working-directory` | string | `.` | Directory to run in, relative to the repository root. |
| `doctests` | string | `false` | nextest only. Also run `cargo test --doc --locked` on shard 1, because nextest does not run doctests. |
| `features` | string | `""` | nextest only. Cargo features: all-features, or a comma list such as serde,std. |
| `archive` | string | `""` | nextest only. Path of a `cargo nextest archive` file to run instead of building. |
| `junit-path` | string | `""` | custom only. Where the command writes its JUnit report, relative to working-directory. |
| `coverage-path` | string | `""` | custom only. Where the command writes its coverage file, relative to working-directory. |
| `durations` | string | `20` | List the N slowest tests in the step summary. On trusted default-branch runs, a positive N also uploads JUnit for test-report. 0 turns both off. |
| `flaky` | string | `off` | off, report or fail. Use the runner's own per-test retry, on merge_group only. Elsewhere a notice says it is off. fail also fails the step after any retry. The summary lists every retried test. |
| `retries` | string | `2` | Retries per failing test when flaky is not off, 1 to 10. |
| `quarantine` | string | `include` | include: run every test. exclude: skip the quarantined tests. only: run just them. With nothing configured, nothing happens. nextest needs quarantine-file. The other runners use the quarantine marker or the @quarantine tag. |
| `quarantine-file` | string | `""` | nextest only. A file holding the nextest filterset that selects the quarantined tests, relative to working-directory. Lines starting with # are comments. |
| `affected` | string | `off` | off, or auto. On a pull request, vitest, bun and playwright run only what changed since the base sha; vitest and bun run everything when a changed file is not a script (.ts, .js and the like), playwright has no such check. merge_group, push, schedule and the heavy tier run everything. Needs fetch-depth: 0. |
| `heavy-tier` | string | `false` | Set true on a heavy-tier lane (needs.plan.outputs.heavy). affected is then off. |
| `xdist` | string | `off` | pytest only. off, or auto: pytest -n auto --dist <xdist-dist> (needs pytest-xdist). |
| `xdist-dist` | string | `load` | pytest only. load, loadgroup, loadscope or worksteal. |
| `uv-compile-bytecode` | string | `true` | true sets UV_COMPILE_BYTECODE=1 for the run, unless the runner already sets it. A uv run that syncs then byte-compiles what it installs. |
| `name` | string | `""` | Artifact name prefix. Default <runner>-<working-directory>; set it when one job runs the same runner twice. |

#### Outputs

| Output | Description |
|---|---|
| `failed` | true when a test failed, the runner failed, or no tests ran. |
| `tests` | Number of test cases in the JUnit report. |
| `junit-path` | The JUnit file (one per line with doctests). |
| `coverage-path` | The coverage file, when one was written. |
| `id` | The artifact suffix, <name>-<os>-<arch>-<k>of<n>. |
| `flaky` | JSON list of the test ids that were retried or flaky. |

<!-- interface:end -->
