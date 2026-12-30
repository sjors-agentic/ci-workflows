# supply-chain.yml

One job that audits dependencies. osv-scanner reads every lockfile and manifest under `root`
in every ecosystem. On top of it run the ecosystem auditors that `languages` selects:

| Language | Auditor | Fails on |
|---|---|---|
| (all) | osv-scanner 2.7.1 | a called finding at or above `severity` (CVSS; unscored counts as moderate) |
| (all, PR) | dependency-review-action | a vulnerable change at or above `severity` |
| rust | cargo-deny 0.22.3, one run per workspace root | any error diagnostic |
| python | pip-audit 2.10.1 on uv.lock, pylock.toml and fully pinned requirements | any finding; an unassessed package is an error |
| go | govulncheck v1.11.0, once per `goos` | a reachable vulnerability |
| ruby | bundler-audit 0.9.3 | any finding; needs Ruby on the runner |
| actions | zizmor 1.33.1 | a finding at or above `severity` |

## Calling it

Call it from the CI workflow that runs on `pull_request` and `merge_group`, and nightly with
`mode: full`. Don't put `paths:` on that trigger. The job runs on every change and decides
inside the planner what to audit. A required gate therefore never waits on a skipped check.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
on:
  pull_request:
  merge_group:
permissions:
  contents: read
jobs:
  supply-chain:
    uses: sjors-agentic/ci-workflows/.github/workflows/supply-chain.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
```

- **pull_request:** osv-scanner always runs. An ecosystem auditor runs only when the PR changed
  its files or its language is forced. An exact-head checkout (a release PR, see
  [rc-gate.md](rc-gate.md#exact-head-checkouts)) runs every applicable auditor.
- **merge_group:** the planner diffs the [merge_group diff base](plan.md#the-merge_group-diff-base)
  against the head and reads the ecosystem path
  table ([supply-chain-paths.yml](supply-chain-paths.yml)). When a lockfile, manifest or policy
  file changed, it audits the ecosystems whose files changed. When nothing in the table changed,
  the job finishes as a no-op success: verdict `skipped`, with one summary line. The checkout is
  a blob-less full-history clone, so the diff sees the base commit without the API's file cap.
- **schedule, workflow_dispatch:** a full scan.

On either diff event, a change to `.github/workflows/`, `.github/actions/`, `mise.toml`, a
policy file (`osv-scanner.toml`) or `ignore-file` runs every auditor. A repository with a
`changes` planner can map the same path list to its `deps` key instead.

## pip-audit inputs

For each `uv.lock` the planner runs `uv export --frozen --format pylock.toml` with all extras,
groups and workspace members, then runs `pip-audit --strict --locked` on the export. It audits a
`pylock.toml` the same way, after the filter below, and a `requirements.txt` only when every line
pins a version.

pip-audit needs a version for every package. A package from a `directory`, `archive` or `vcs`
source, such as a local path dependency, can lack one. `uv export --no-emit-workspace` drops the
members of the project's own workspace, but a path dependency outside it stays in the export.
Before the audit, the runner removes each such named entry from its copy of the lock and emits a
notice: `pip-audit skips local package X (no version); osv-scanner still reads the lock`. The lock
in your repository does not change, so osv-scanner still reads it. When no package is left, the
target counts as audited with no findings. An exit code other than 0 or 1 from pip-audit, and a
missing report, still make the verdict `error`.

## Verdict

The `Verdict` step sets the outputs. It then fails the job when the verdict is `fail` or `error`.
`error` means an auditor could not produce a trusted result. It crashed, its output did not
parse, or a forced language had no inputs. An error fails the job even for a report-only
auditor. `empty` means nothing had inputs. `skipped` means a merge group changed no audited file.
With `enforce: false` the job always succeeds and the caller reads `verdict`.

## osv-scanner and Go call analysis

osv-scanner exits 0 (clean), 1 (findings), 127 (general error) or 128 (no packages found).
When a Go module is present, osv-scanner runs Go call analysis, which loads every package with
the Go toolchain. A cgo package without its system libraries (for example `libasound2-dev` or
`libgl1-mesa-dev`) makes that load fail, and osv-scanner exits 127 instead of reporting. The
runner then re-runs once with `--no-call-analysis=go`, prints a `::warning::`, and the verdict
judges the re-run. Go vulnerabilities in that run count without a reachability check. Set
`osv-call-analysis: false` to skip call analysis from the start (also skips the Go setup for
osv-scanner); install the libraries before the job to keep it.

## Waivers

An `osv-scanner.toml` with `[[IgnoredVulns]]` waives an ID for its own directory and below, for
every auditor. A waiver whose `effectiveUntil` (or the deprecated `ignoreUntil`) is in the past
is ignored and raises a warning. `ignore-file` adds waivers for the whole repository.

## SARIF

Off `pull_request`, each auditor writes `<tool>-<workspace>.sarif` into the
`sarif-supply-chain` artifact. This workflow never uploads it: upload it from a nightly
workflow with [sarif-upload.yml](sarif-upload.md), the only file that needs
`security-events: write`.

uv, Go, the cargo registry and the cargo-deny and ruby advisory databases are cached, and saved
on trusted runs only ([caching.md](caching.md)).

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `languages` | string | `auto` | auto, or a JSON array to force ("rust"), exclude ("!go"), detect ("auto"). Names: rust, python, js, go, ruby, actions. Others are ignored with a notice. |
| `mode` | string | `auto` | auto: diff on pull_request and merge_group, full otherwise; an exact-head checkout is full too. full: every resolved auditor. A merge group with no audited file is a no-op. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `full-scan-reason` | string | `""` | Non-empty forces full mode on a PR or merge group, for example when your CI classifier saw a .github/actions or mise.toml change. |
| `dependency-review` | string | `auto` | auto: run actions/dependency-review-action on pull_request when the repository is public or code-security is true. off: never. It compares the whole PR, not only root. |
| `code-security` | boolean | `false` | Set true for a private repository with GitHub Code Security (dependency graph). Public repositories have it. |
| `report-only` | string | `""` | Auditor names (space or comma separated) or `all` whose findings are reported but never fail. Errors still fail. |
| `enforce` | boolean | `true` | false computes and outputs the verdict but never fails the job (self-test, adoption dry runs). |
| `severity` | string | `high` | Lowest severity that fails: low, moderate, high or critical. Applies to osv-scanner (CVSS), dependency-review and zizmor; the other auditors fail on any finding. |
| `ignore-file` | string | `""` | Optional osv-scanner.toml-format file of global waivers. Per-directory osv-scanner.toml files always apply, each to its own subtree, for every auditor. |
| `exclude-paths` | string | `""` | Newline-separated fnmatch globs (repository-relative, `*` crosses `/`) that no auditor reads; osv-scanner results under them are dropped. |
| `root` | string | `.` | Directory to audit, relative to the repository root. |
| `go-version` | string | `1.27.5` | Go toolchain for govulncheck and osv-scanner's Go call analysis. |
| `osv-call-analysis` | boolean | `true` | true: osv-scanner runs Go call analysis, which needs the Go toolchain to load every package (cgo packages need their system libraries). A tool error from osv-scanner is retried once without it, with a warning. false: never run it; Go vulnerabilities then count without a reachability check. |
| `goos` | string | `["linux"]` | JSON array of GOOS values; govulncheck runs once per value, for example ["linux","windows"]. |
| `zizmor-online` | boolean | `false` | Run zizmor's online audits with the GITHUB_TOKEN. Costs REST calls; use it weekly. |
| `sarif` | boolean | `true` | Off pull_request, write SARIF per tool and workspace into the `sarif-supply-chain` artifact. Upload it with sarif-upload.yml. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). Ruby needs a runner with Ruby (hosted has it). |
| `timeout-minutes` | number | `20` | Job timeout. |
| `cache` | boolean | `true` | Restore the auditors' caches. Only trusted runs save them (docs/caching.md). false disables every GitHub cache. |

#### Outputs

| Output | Description |
|---|---|
| `sarif` | 'true' when the run saved SARIF in the `sarif-supply-chain` artifact. A caller uploads it only then. |
| `verdict` | pass, fail, error, empty (nothing to audit) or skipped (a merge group that changed no audited file). |
| `findings` | Findings at or above the threshold, summed over every auditor (report-only included). |
| `failed` | Comma-separated auditors that failed the verdict. |
| `languages` | The resolved languages, as a JSON array. |
| `mode` | The plan the run follows: full, diff (pull_request or merge_group) or no-op (a merge group that changed no audited file). |
| `mode-reason` | The reason for the plan in mode. |
| `results` | JSON: auditor -> {"status": ran\|empty\|skipped\|error, "count", "ids", "waived", "report_only", "reason", "targets"}. |
| `cache` | JSON: {"enabled", "save", "pool", "caches": {name: hit\|partial\|miss\|off}} (docs/caching.md). |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
