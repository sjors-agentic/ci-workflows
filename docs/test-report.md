# test-report.yml

One summary for the test results of a run. It merges the `junit-*` artifacts that the
[test.yml](test.md) legs upload. The summary lists:

- failed tests;
- retried and flaky tests, each with a reminder that it needs a bead;
- quarantined tests;
- test cost against the last green default-branch run: total time, test count, new tests and the
  slowest 20;
- diff coverage from the `coverage-*` artifacts, measured with
  [diff-cover](https://github.com/Bachmann1234/diff_cover).

It warns when the total time grows by more than 10% or a new test takes more than 2 s. An optional
time budget and a diff coverage gate can fail the job.

```yaml
jobs:
  report:
    needs: [rust, python]
    if: ${{ !cancelled() }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test-report.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
      actions: read
    with:
      budget-minutes: "5"
      diff-coverage: gate
      fail-under: 80
```

The job holds `contents: read` and `actions: read` only, with no secret, so it can run on the pool.
Routing through `runs-on` is best-effort. Run the job after the test jobs. Use `!cancelled()` so
that it also reports a failed run.

## Inputs by example

- `pattern: junit-*` and `coverage-pattern: coverage-*` are the artifact patterns. test.yml names
  its artifacts `junit-<id>` and `coverage-<id>`. The job reads each artifact from its own
  directory, so two legs that both write `junit.xml` stay apart.
- `baseline: none` turns the comparison off.
- `budget-minutes: "5"` compares the summed test time with 5 minutes. The sum is test time. It is
  not wall-clock time. A parallel runner reports more than the clock shows, and build time is not
  in it.
- `diff-coverage: off | report | gate`. The default `report` runs only when coverage artifacts
  exist. `gate` fails below `fail-under` (default 80).
- `compare-branch` sets the base for diff-cover. By default the base is the pull request base or
  the merge group base. Other events have no base, so the job skips diff coverage.
- `fail-on: never | budget | coverage | both` (default `both`) names the gates that fail the job.
  A gate exists only when you set `budget-minutes` or `diff-coverage: gate`, so the defaults fail
  nothing. Without a gate, `verdict` still shows a budget overrun or a low percentage.
- `quarantine-pattern: quarantine` is a case-insensitive regular expression. It matches test
  names. Put the marker in the name. Examples: `::quarantine::` in Rust, `@quarantine` in a JS
  title, `quarantine` in a Python class name.

## The baseline

The baseline is the `junit-*` artifacts of the newest successful `push` or `schedule` run of the
caller's workflow on the default branch. The job reads them with `gh run list` and `gh run download`
and its own `GITHUB_TOKEN`. It makes one list call and one download per candidate, with two
candidates at most.

A test.yml leg uploads JUnit on failure only, unless it sets `junit: artifact`. Set that option on
push and schedule runs, or the baseline stays empty. A missing or expired baseline is a notice with
no delta. It never fails the job. Tests match by class and name, so a renamed test counts as new.

## Flaky and retried tests

A test is flaky when it passed after a failed attempt. The job sees that in two forms:

- `<flakyFailure>` and `<flakyError>` on a passing test (nextest, Maven);
- the same test twice in one artifact, a failure first and a pass after (pytest-rerunfailures,
  gotestsum `--rerun-fails`, Playwright retries).

`<rerunFailure>` and `<rerunError>` mark a retry that still failed.

The fixtures in `fixtures/test-report/` show the runner shapes. A real nextest run produced the
nextest shape. The pytest, Vitest, gotestsum and Playwright files are written by hand to match each
runner's format. They are `untested` against a retrying run of the real tool. A gotestsum parent
test keeps only the time that its subtests did not use.

## Diff coverage

diff-cover reads lcov and Cobertura (`uvx diff-cover==12.0.0`). It refuses to mix the two. The job
runs it once per format and adds the results. Go cover profiles (`cover.out`) are not converted. The
summary lists them as not read.

The paths inside a coverage file must match the checkout. On a hosted runner, lcov from a test job
holds absolute paths under the workspace, and the report job has the same workspace path. When the
paths do not match, diff-cover finds no covered line, and the summary says so. A diff with no
covered line passes the gate.

Codecov Test Analytics needs `id-token: write`. A reusable workflow that asks for a permission its
caller does not grant fails to start, so this job leaves it out. Use the `test-results` input of
[codecov.yml](codecov.md) for it.

## Untrusted input

A fork pull request writes the artifacts. The job caps them at 500 files, 20 MiB a file, 200 MiB in
all and 200,000 test cases. A streaming parser reads them and refuses any DTD. The job never runs or
evaluates anything in them. Test names reach the summary as escaped code spans. The job drops
coverage XML with a DTD before diff-cover sees it.

## Outputs

`verdict` is one of:

- `pass`;
- `fail`: a budget overrun, or a gate below `fail-under`;
- `error`: an unreadable artifact, a failed diff-cover, or a gate with no coverage to check;
- `empty`: no tests.

The job fails only for a gate that `fail-on` names. An error fails it only when such a gate is on.
`results` is compact JSON, described in the interface below.

## Self-test

`self-test-blocks-e.yml` uploads a nextest and a Vitest fixture as `junit-tr-*` and calls the
workflow (`tr-report`). It checks the counts, the verdict and the flaky tests. It also checks the
quarantined tests.
`tests/test_testreport.py` covers parsing, the comparison, the verdict rules, the baseline lookup
and the handling of diff-cover's command and result.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `pattern` | string | `junit-*` | Artifact name pattern of the JUnit files. |
| `coverage-pattern` | string | `coverage-*` | Artifact name pattern of the coverage files (lcov or Cobertura). |
| `baseline` | string | `default-branch` | default-branch: compare with the last successful default-branch push or schedule run of the calling workflow. none: no comparison. |
| `warn-total-pct` | number | `10` | Warn when the total test time grows by more than this percentage over the baseline. |
| `warn-new-test-seconds` | number | `2` | Warn about a test that is not in the baseline and takes longer than this. |
| `budget-minutes` | string | `""` | Budget in minutes for the sum of test times (not wall-clock). Empty means none. Only fail-on budget or both fails the job. |
| `diff-coverage` | string | `report` | off, report (when coverage artifacts exist) or gate. A gate fails below fail-under, and missing coverage is an error. |
| `fail-under` | number | `80` | Minimum percentage of changed lines covered, for diff-coverage gate. |
| `compare-branch` | string | `""` | Base ref or commit for diff-cover. Empty means the pull request or merge group base. Other events skip diff coverage. |
| `fail-on` | string | `both` | never, budget, coverage or both: which gate fails the job. The gates are budget-minutes and diff-coverage gate. With neither set, nothing fails. |
| `quarantine-pattern` | string | `quarantine` | A case-insensitive regular expression matched against test names. A match marks the test quarantined. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). Best-effort routing. A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `10` | Job timeout. |

#### Outputs

| Output | Description |
|---|---|
| `tests` | Number of tests after merging the artifacts. |
| `duration-s` | Sum of the test times in seconds. |
| `delta-pct` | Change of the total test time against the baseline, in percent. Empty without a baseline. |
| `new-tests` | Number of tests that are not in the baseline. Empty without a baseline. |
| `flaky` | Number of tests that passed after a failed attempt. |
| `quarantined` | Number of quarantined tests. |
| `diff-coverage` | Percentage of changed lines covered. Empty when not measured. |
| `verdict` | pass, fail (a budget or the diff coverage gate), error (an unreadable file or a failed diff-cover) or empty (no tests). |
| `results` | JSON: {"tests", "failed", "skipped", "flaky", "quarantined", "seconds", "delta_pct", "new_tests", "diff_coverage": {"status", "percent", "lines", "missing"}}. Lists hold at most 50 names. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
