# flake-hunt.yml

Repeats tests to find flaky ones and reports them. It runs from a schedule or a manual dispatch.
It never gates a change.

```yaml
# .github/workflows/flake-hunt.yml in the caller
on:
  schedule:
    - cron: "17 3 * * 1-6" # nightly
    - cron: "17 3 * * 0" # weekly
jobs:
  nightly:
    if: ${{ github.event.schedule == '17 3 * * 1-6' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/flake-hunt.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      runner: nextest
      setup: '{"tools": "rust@1.100.1"}'
  weekly:
    if: ${{ github.event.schedule == '17 3 * * 0' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/flake-hunt.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      mode: weekly
      runner: nextest
      duration: 3h
      timeout-minutes: 240
      setup: '{"tools": "rust@1.100.1"}'
```

## What it runs

| Mode | Tests | Default count |
|---|---|---|
| `nightly` | Tests in files changed in the last 24 hours, plus the quarantined tests | 20 |
| `weekly` | Every test | 5 |

`count` replaces the default. `duration` (nextest only) runs until the time is up instead. The
changed tests and the quarantine share it: with both, each gets half, down to the millisecond.

| Runner | Repeat | Scope of a changed file |
|---|---|---|
| `nextest` | `--stress-count`, or `--stress-duration` | The package that owns a changed `.rs` file or `Cargo.toml` |
| `pytest` | pytest-repeat `--count` (pinned, added with `uv run --with`) | A changed `test_*.py` or `*_test.py` |
| `playwright` | `--repeat-each` | A changed `*.spec.*` or `*.test.*` |
| `vitest` | One `vitest run` per iteration | A changed `*.spec.*` or `*.test.*` |
| `go` | `go test -count` through gotestsum | The package of a changed `_test.go` |

Vitest has `--repeats`, but it reports one result per test and gives no pass and failure counts.
The workflow runs Vitest once per iteration and counts across the JUnit reports.
Vitest's JUnit report names a test by file and title, so the run writes a small reporter
(`ciwf-flake-hunt.vitest-reporter.mjs`, next to your config, never committed) that adds the project
name. A Vitest too old to know `{displayName}` keeps the file and title only.

"Changed in the last day" is `git diff --name-only` from the newest commit older than 24 hours
to `HEAD`. Deleted files are left out. A repository younger than 24 hours counts every file.
A changed source file adds no scope, except for nextest. Its tests live in the package.
`actions/changed-files` can replace this later.

## Quarantine

Both modes run the quarantined tests in a step of their own, so the summary can tell them apart.

- **nextest:** `quarantine-file` holds a filterset (`#` comments allowed), for example
  `test(/::quarantine::/) | test(parser_race)`. Without the file the default is `test(/::quarantine::/)`.
  Both runs ignore the profile's `default-filter`.
- **pytest:** the `quarantine` marker. Register it in `pyproject.toml`.
- **playwright, vitest:** the `@quarantine` tag in the test title. The Playwright quarantine run
  uses a generated config next to yours (`ciwf-flake-hunt.playwright.config.*`) that drops
  `grepInvert`, because a command-line `--grep-invert` cannot remove the config's. The run writes it in
  the job's checkout and never commits it. Test names include the project, so one test on two projects
  is two tests.
- **go:** `quarantine-file` lists top-level test names, one per line. Without it there is no quarantine.

Put the bead ID in the marker reason or the file comment. The summary lists a quarantined test
with no failure in the run as a candidate to leave quarantine.

## Results

Flaky: the test passes and fails in one run. Failing: the test fails every time.

- `flaky`: JSON list of `{test, passed, failed, quarantined}`.
- `verdict`: `pass`, `fail` (a flaky or always-failing test), `error` or `empty` (no test ran).
- `results`: the scope, every flaky, failing and quarantined test, and the errors.
- The step summary lists each flaky test with its counts and the line "Needs a bead". Open one
  bead per test, or quarantine it with the bead ID.
- The JUnit reports are in the `flake-hunt-<mode>-<runner>-<root>` artifact for 7 days.

## Never

- It does not run on `pull_request`, `pull_request_target` or `merge_group`. It stops with
  `error` before it installs anything. Do not make it a required check.
- It does not retry to pass. nextest and Playwright run with `--retries 0`, and vitest with
  `--retry=0`. A Playwright `test.describe.configure({ retries })` and a vitest `{ retry }` on a test
  override those, so the hunt reads Playwright's JSON report and a reporter list from vitest (vitest 3
  or later). A retried test, or a missing or invalid report, makes the verdict `error`. Go has no
  rerun. pytest runs with `-p no:rerunfailures`, so a `flaky` mark does not
  retry. A `--reruns` in `addopts` is then an unknown option: pytest exits 4 and the verdict is `error`.
  Keep `--reruns` out of `addopts` and use it on `merge_group` runs only.
- It does not fail the job for a flaky test. Only an error does, and the `verdict` output is then
  `error`. These are errors:
  - no JUnit report;
  - a runner that did not finish: it exited with a status other than pass, test failure or no tests.
    A pytest collection error and a missing binary are examples;
  - a test-failure exit with no failed test in the report;
  - a runner error beside failed tests: a Playwright global teardown that threw (the JSON report's
    `errors`), or a vitest unhandled error, which is not counted as a test;
  - a step before the hunt that failed.

`setup` is the same JSON as in [test.yml](test.md). setup-ci saves the caches on trusted runs
only ([caching.md](caching.md)).

`runs-on` routing is best-effort. The job needs no Docker, secret or write grant, so it can use a
pool runner. Runner `playwright` needs `setup` to install the browsers.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `mode` | string | `nightly` | nightly: tests in files changed in the last 24 hours, plus the quarantined tests. weekly: every test, with a smaller default count. |
| `runner` | string | required | nextest, pytest, playwright, vitest or go. |
| `count` | number | `0` | Repetitions per test. 0 means the mode's default (nightly 20, weekly 5). Not with duration. |
| `duration` | string | `""` | nextest only. A time cap such as 90m, run through --stress-duration instead of count. |
| `quarantine-file` | string | `""` | nextest: a filterset file (default test(/::quarantine::/)). go: top-level test names, one per line. The others ignore it and use the quarantine marker or tag. |
| `root` | string | `.` | Directory to test in, relative to the repository root. |
| `setup` | string | `{}` | JSON object of actions/setup-ci inputs, for example {"tools": "rust@1.100.1", "playwright": "chromium"}. cargo-nextest is added for runner nextest. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). Routing is best-effort. |
| `timeout-minutes` | number | `60` | Job timeout. |

#### Outputs

| Output | Description |
|---|---|
| `flaky` | JSON list of the flaky tests: [{"test", "passed", "failed", "quarantined"}]. |
| `verdict` | pass (no flaky or failing test), fail (a test was flaky or failed every run), error (a refused event, a setup problem or a missing report) or empty (no tests ran). |
| `results` | JSON: {"mode", "runner", "since", "selectors", "tests", "flaky", "failing", "quarantined", "errors"}. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
