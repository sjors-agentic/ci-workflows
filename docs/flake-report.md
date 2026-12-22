# flake-report.yml

Reports flaky tests from the JUnit artifacts that the caller's recent runs uploaded. It reads
artifacts and executes nothing from them. Call it from a nightly schedule. The job stays green
unless the caller sets `fail-on-flaky` and a test is flaky.

```yaml
# .github/workflows/flake-report.yml in the caller
on:
  schedule:
    - cron: "41 4 * * *"
  workflow_dispatch:
jobs:
  flake-report:
    uses: sjors-agentic/ci-workflows/.github/workflows/flake-report.yml@<40-hex> # vX.Y.Z
    permissions:
      actions: read
      contents: read
    with:
      workflows: ci.yml nightly.yml
```

The job checks out only this repository's `scripts/`, at `job.workflow_sha`. It reads the
caller's runs with the job's `GITHUB_TOKEN` and takes no secret. It needs Python 3.11+ (or uv)
and `gh`, which the GitHub-hosted images ship.

## What it reads

- Completed runs of `events`. The default is `merge_group`, `push`, `schedule` and
  `workflow_dispatch`. An RC run is a `workflow_dispatch`.
- Runs created within `lookback`: default `7d`, at most 90 days.
- `push` runs on the default branch only.
- The `workflows` you name, or every workflow when the input is empty. Name the workflows that
  upload JUnit: every run in the window takes a call to list its artifacts.
- The newest `max-runs` runs (default 100, at most 1,000).
- The matching artifacts of those runs, newest first, up to `max-artifacts` (default 300, at most
  2,000). The summary says when a cap cut something off.
- Every `.xml` file in each artifact whose name matches `artifact-glob` (default `junit-*`).

The report reads through `gh api`, over REST only, with no GraphQL. It lists runs in pages of
100, lists the artifacts of each run, and downloads each artifact zip. With the defaults it makes
about 400 calls, plus one listing page per event and workflow. A repository's `GITHUB_TOKEN` may
make 1,000 calls an hour. Four calls run at once.

## Classes

A result is one test's outcome in one JUnit file of one artifact. The report merges the attempts
inside one file first. nextest writes `<flakyFailure>` and `<rerunFailure>` inside the testcase.
pytest-rerunfailures writes one testcase per attempt. The report ignores skipped results.

| Class | Rule | Flaky? |
|---|---|---|
| flaky | One head SHA has a passing and a failing result (across runs, jobs, shards or re-run attempts), or one file shows that it passed after a failed attempt | yes |
| failing | It failed, with no pass anywhere in the window | no |
| new failure | It passed on older SHAs and fails on the newest one. No SHA has both outcomes. | no |
| recovered | It failed on older SHAs and passes on the newest one. No SHA has both outcomes. | no |
| (not listed) | It only passed, or it only skipped | no |

The merge queue's head SHA is the commit that lands on the default branch. A `merge_group` run
and the `push` run after it therefore share a SHA. A re-run attempt keeps the run's SHA.

Platform legs count as jobs. A test that always fails on macOS and passes on Linux at one SHA
reads as flaky. The evidence names the artifact on each side, so the reader can tell a platform
failure from a flake.

## Test ids

A test's id is `classname::name`, or `name` alone when the classname is empty. The report
normalises both parts first:

- It trims both.
- It turns backslashes in the classname into slashes.
- It cuts a GitHub workspace prefix and a leading `./` from the classname. The prefixes are
  `/home/runner/work/<repo>/<repo>/`, `<root>/_work/<repo>/<repo>/` and `D:/a/<repo>/<repo>/`.
  Vitest's classname is the test file path, which some runners and versions write absolute or
  Windows-style.
- It turns a memory address of 6 or more hex digits (`0x7f3a2c1d0e50`) into `0x?`. Such an
  address comes from a pytest parameter id that prints an object, and it changes on every run.

Some variations stay:

- nextest ids (`<binary-id>::<test path>`) stay as they are. They do not change with the
  partition or a retry.
- pytest classnames depend on the rootdir. A suite run from two directories gives two ids.
- Vitest's `retry` option leaves no trace in its JUnit. A pass on a Vitest retry is invisible.

The artifact name is not part of the id. Shards and jobs therefore compare with each other.

## Fail closed

- A run listing that fails stops the job with an error. A partial window would read as clean.
- The job annotates a warning, and the summary says that nothing was analysed, when no artifact of
  the runs matches `artifact-glob`.
- The "Not analysed" table lists the run, the artifact, the file and the reason for each of
  these cases:
  - an artifact list that fails
  - an expired artifact, or one over 50 MiB
  - a download that fails, or a download that is not a zip
  - a file over the size cap
  - a file that is not well-formed XML, declares a DTD or is not JUnit
  - an artifact with no `.xml` file

  The other files of the artifact still count. The job annotates a warning when the table has
  rows.
- The parser is the one `test-report.yml` uses. It refuses DTDs and entities. The report opens
  zips in memory, with the same size caps. Test names reach the summary only inside escaped code
  spans.

## Results

- The step summary has a table of counts per class. Then it lists up to 50 rows for each of
  the flaky, failing, newly failing and not-analysed entries.
- The `flake-report` artifact keeps `flake-report.json` for 30 days. Its keys:
  - `scanned`: the counts of runs, SHAs, artifacts, tests and results, and the caps hit
  - `counts`: the number of tests in each class
  - `flaky`, `failing`, `new_failures` and `recovered`: one object per test
  - `not_analysed`: what the report could not read
- A flaky entry gives `test`, the pass and failure counts, and `mixed_shas` and `retried`. Its
  `evidence` lists up to 5 SHAs with their passing and failing runs and URLs. `retried_in` lists
  the runs where it passed on a retry.
- The outputs `flaky` and `not-analysed` hold the counts.

Open one bead per flaky test. CI cannot write beads, so file them from the JSON of the local
mode below.

## Local mode

```sh
gh auth status   # gh's own login; a read-only token is enough
PYTHONPATH=scripts python3 -m ciwf.flake_report --repo OWNER/REPO --since 7d --json > flake-report.json
```

The flags match the workflow inputs: `--workflows`, `--events`, `--artifact-glob`, `--branch`,
`--max-runs`, `--max-artifacts` and `--fail-on-flaky`. `--out FILE` also writes the JSON to a
file. Without `--json` it prints the Markdown summary. It needs only the standard library and
`gh`.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `workflows` | string | `""` | Workflow files (or ids) to scan, comma- or space-separated, for example "ci.yml nightly.yml". Empty scans every workflow; naming them saves API calls. |
| `artifact-glob` | string | `junit-*` | Glob for the names of the JUnit artifacts. |
| `lookback` | string | `7d` | How far back to read runs, such as 7d, 72h or an ISO date. At most 90 days. |
| `events` | string | `merge_group,push,schedule,workflow_dispatch` | Run events to read, comma- or space-separated. A push counts only on the default branch. |
| `max-runs` | number | `100` | The newest runs to read (1-1000). The summary says when older runs in the window stay unread. |
| `max-artifacts` | number | `300` | The artifacts to download (1-2000), from the newest runs first. |
| `fail-on-flaky` | boolean | `false` | Fail the job when a test is flaky. Off by default; the job reports only. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). Routing is best-effort. |
| `timeout-minutes` | number | `20` | Job timeout. |

#### Outputs

| Output | Description |
|---|---|
| `flaky` | The number of flaky tests. |
| `not-analysed` | The number of artifacts and files that could not be read. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
