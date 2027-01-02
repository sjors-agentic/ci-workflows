# Versioning and change policy

## Versions

- release-please creates the `vX.Y.Z` tags in this repository (release type `simple`).
  `release.yml` then moves `v<major>` to the new release.
- Pin `sjors-agentic/ci-workflows/.github/workflows/<file>.yml@<40-hex> # vX.Y.Z`. Renovate
  updates the SHA and the comment. `@v1` is for trying the workflows out, and zizmor flags it.

## What counts as breaking

A major release is required when:

- an input is removed or renamed, or its type changes;
- a default changes so that a caller that passed before can fail. Examples: a new auditor on by
  default, a lower default `severity`, or a new failing check in `ci-gate`;
- an output changes shape;
- the permissions a caller must grant change;
- the required context name (`ci-gate / verdict`) changes.

## New strictness

A new auditor ships off by default in a minor release, behind an input that opts in. It turns on
by default in the next major release. A tool version bump (osv-scanner, cargo-deny, zizmor) is a
minor or patch release. Its changelog lists the new rules that may fire. zizmor adds audits
in minor releases, so treat a zizmor bump as a minor release.

`hygiene-exclude-paths` (v3.7.0) adds no strictness: it is an opt-in input, empty by default, and it only
removes paths from the hygiene checks.

`ci-gate-carry.yml` (v3.10.0) adds no strictness either. It is a new workflow that a caller opts into. ci-gate.yml
and its `permissions: {}` do not change ([ci-gate-carry.md](ci-gate-carry.md)).

`package-contents` (v3.8.0) follows that rule: it is `off` in `static-checks.yml`, and `report` (warn,
never fail) in `publish-crates`, `publish-npm` and `publish-pypi`. v4.0.0 makes `block` the publish
actions' default ([package-contents.md](package-contents.md)).

## Deprecation

A removal is announced for one minor release with a `::warning::`, then happens in the next
major. Only the latest major gets fixes. The previous major gets security fixes for 90 days.

## Inside this repository

- Renovate bumps the action pins and the `env` tool versions marked `# renovate:`.
- gitleaks, actionlint, trivy, scorecard, golangci-lint, hadolint, lychee, rustup-init and cargo-fuzz carry
  hand-copied sha256 values.
  Renovate skips them. Bump them by hand with the values from the release's checksums file.
- A tool that taiki-e/install-action installs needs the taiki-e pin bumped first when the new
  version does not appear in its manifest.
- `self-test` gates every change, with `self-test-lint`, `self-test-supply` and `self-test-cache`
  (see [Self-test shards](#self-test-shards)).
- `scripts/ciwf/ci_wall.py` measures CI wall time per workflow run attempt from the REST API
  ([ci-wall.md](ci-wall.md)).

## Self-test

The self-test calls every workflow against `fixtures/` and checks the outputs with
`scripts/selftest_assert.py`. It is split into four area workflows, the shards, listed in
[Self-test shards](#self-test-shards). A pull request and a merge group run only the shard cases
whose files changed ([Self-test selection](#self-test-selection)):

- `self-test.yml` (core, gate `self-test`): the repository's own lint job, security, secrets,
  pr-title, docs-publish, release-please, pages-deploy and homebrew-tap-test on Homebrew for Linux. Its Scorecard case runs
  only on the nightly schedule and on a manual dispatch.
- `self-test-lint.yml` (gate `self-test-lint`): lint.yml on `fixtures/lint/`. The `tc-*` cases call
  lint with `parts: '["typecheck"]'` on a passing and a failing fixture per checker. The `cfg-*`
  and `config-direct` cases run actions/validate-config on `fixtures/config/`, through lint and as
  a direct composite call. `typecheck-direct` runs the typecheck module without lint.yml.
- `self-test-hygiene.yml` (gate `self-test-hygiene`, a path-filtered block, not a shard): hygiene.yml on
  `fixtures/hygiene/{bad,clean,control}`, each with a Rust, Python, TypeScript and Go project
  ([hygiene.md](hygiene.md)). It is not a required check: hygiene.yml is off by default.
- `self-test-supply.yml` (gate `self-test-supply`): supply-chain.yml on `fixtures/supply/`, and this
  repository's own merge queue and dependency review.
- `self-test-cache.yml` (gate `self-test-cache`): the cache cases call lint and supply-chain twice
  on `fixtures/cache` ([caching.md](caching.md#self-test)). The `setup-ci` matrix runs
  actions/setup-ci once per language set in `fixtures/setup/`, and once for each Cargo
  target-directory case it must refuse. The job `setup-ci-macos` holds its macOS leg. It runs on the
  nightly schedule and on dispatch only, because a hosted macOS runner can queue for 10 minutes. It is
  report-only, like every hosted macOS leg of a self-test ([below](#self-test-path-filters)).

This repository's CodeQL and Scorecard scans run every night in `nightly.yml`.

`self-test-blocks-e.yml` calls test.yml, test-report.yml, e2e.yml, plan.yml and ci-gate.yml on
`fixtures/test/`, `fixtures/test-report/`, `fixtures/e2e/` and `fixtures/plan/`, and checks the results with
`scripts/selftest_blocks_e.py`. Each runner has a passing case and a failing case. A failing
case runs with `dry-run`, so the run stays green and the `failed` output must be `true`. The
sharded cases use 3 shards, and the JUnit artifacts must run every test once. Four ci-gate cases
see a passing, a failed, a timed-out and a skipped lane. The failed and timed-out lanes are real
failures, so they run on `workflow_dispatch` only. Three `since-*` cases call `nightly-since.yml`
against this repository's `nightly.yml` runs ([nightly-since.md](nightly-since.md#self-test)). Its
gate job is `self-test-blocks-e`.

`self-test-carry.yml` calls ci-gate.yml and ci-gate-carry.yml against its own runs. It is not a block:
it needs `edited` in its `pull_request` types and has no schedule, because a carry needs a PR event. Its
gate job is `self-test-carry`, and no ruleset requires it
([ci-gate-carry.md](ci-gate-carry.md#self-test)). `tests/test_selftest_paths.py` checks its path filter.
release-please runs as the release App. Its release PR therefore triggers
self-test like any other PR.

The release blocks have five more self-test files:

- `self-test-build.yml` calls `build.yml` for Rust, Python and JS fixtures in `fixtures/build/`
  and checks the artifacts with `scripts/selftest_build.py`.
- `self-test-release.yml` runs one release candidate end to end on a disposable fixture
  (`fixtures/release/`), through the release App. It creates a base branch and an App-authored
  release PR, cuts an RC and certifies it. The action `release-publish` creates the RC
  unpublished, uploads its assets, then publishes the RC. This repository has immutable releases
  enabled. The job `assert-rc` checks that GitHub reports the RC as immutable and refuses one more asset
  and a move of its tag. The workflow then tags the stable version and checks that the stable
  run stages an unpublished release. It deletes every branch, tag and release it made. Each
  run's tags carry the run id, because GitHub never reuses the tag name of a deleted immutable
  release.
  `self-test-release-fixture.yml` is the fixture's `release.yml`. It starts only on
  `ciwf-selftest-v*` tags.
- `self-test-sign.yml` signs `fixtures/sign/` with throwaway minisign keys and a throwaway
  self-signed macOS identity. It also checks the unsigned policy on RC and stable tags
  (`scripts/selftest_sign.py`). Its macOS jobs run on a release-please PR, on dispatch, and nightly
  when the head changed.
- `self-test-publish.yml` runs `publish-pypi`, `publish-npm` and `publish-crates` in dry-run
  on `fixtures/publish/`, including their refusals. It publishes nothing.
- `self-test-homebrew.yml` calls `homebrew-tap-test.yml` on the tap in `fixtures/homebrew/tap`, on
  hosted macOS, when that job is selected ([below](#self-test-path-filters)). It then renders a formula and a cask with `publish-homebrew` in dry-run, and compares them
  with the expected files. The Linux call of `homebrew-tap-test.yml` is `homebrew-tap-test-linux` in
  `self-test.yml`, which the required check `self-test` waits for.

### Self-test shards

GitHub fails a run at startup (`startup_failure`, "workflow file issue") once the workflows it
composes pass a size limit. It is undocumented. Counted as the workflow plus every reusable
workflow it calls, once per call, runs of at most 5,476,409 bytes started and the first run to fail
for size was 5,482,848 bytes. The self-test was one workflow near that size, so it is one workflow
per area, and each shard is its own run with its own composed size:

| Workflow | Gate job | Composed size |
| --- | --- | --- |
| `self-test.yml` | `self-test` | about 0.5 MB |
| `self-test-lint.yml` | `self-test-lint` | about 1.8 MB |
| `self-test-supply.yml` | `self-test-supply` | about 2.4 MB |
| `self-test-cache.yml` | `self-test-cache` | about 0.5 MB |

Each shard has three kinds of job: a `changes` job that selects the lanes, the case jobs, and one
gate job named like the workflow. The gate needs every other job directly. It runs three kinds of
step, in this order:

1. the assertions of the lanes that ran (`scripts/selftest_assert.py <group>`);
2. `scripts/selftest_pr_caches.sh`, which fails a pull request run that wrote a cache;
3. the verdict, `scripts/selftest_gate.py`.

A new shard needs the same three kinds of job.

`tests/test_workflow_size.py` measures every `self-test*.yml` against a budget of 4,000,000 bytes
and names the shard that is over. To add cases that would push a shard past it, add a
`self-test-<area>.yml` instead of raising the budget:

1. Copy the triggers, `permissions` and `concurrency` of a shard (`pull_request`, `merge_group`,
   a nightly `schedule` and `workflow_dispatch`). Give the concurrency group the shard's name.
2. Copy a shard's `changes` job and give it one filter per lane. Put the case jobs in it, each with
   `needs: changes` and `if: ${{ needs.changes.outputs.<lane> == 'true' }}`.
3. Copy a shard's gate job, named like the workflow, with `if: ${{ always() }}`. It needs every
   other job. Add an assertion step per assertion group and list each case in the verdict's
   `LANE_OF`.
4. Add the shard to `SHARDS` in `tests/test_selftest_paths.py`. It checks the triggers, the lanes,
   the filters and the verdict.
5. Add the gate as a required check (below).

A required check that a workflow path filter skips never reports. So no shard workflow has a path
filter, and each shard selects its cases inside the run.

### Self-test selection

On a pull request and in the merge queue, each shard runs only the cases whose files changed. Its
`changes` job runs `dorny/paths-filter` with one filter per lane. It passes no token, so the
action diffs with git and calls no API:

- a pull request diffs its merge commit against the first parent;
- a merge group diffs from the [merge_group diff base](plan.md#the-merge_group-diff-base). It
  selects the lanes of this entry and of the entries ahead;
- a schedule and a dispatch have no diff and run every lane.

| Workflow | Lanes |
| --- | --- |
| `self-test.yml` | `security`, `secrets`, `pr-title`, `docs`, `smoke`, `homebrew`; the repository's own `lint` job runs on every event |
| `self-test-lint.yml` | `lint` (every lint.yml call and `config-direct`), `typecheck-direct` |
| `self-test-supply.yml` | `supply` |
| `self-test-cache.yml` | `cache` (the lint and supply-chain cache calls), `setup-ci` |
| `self-test-blocks-e.yml` | `test` (test.yml and ci-gate.yml), `e2e`, `e2e-macos`, `plan`, `since`, `test-report` |

Each filter lists what its cases use: the workflows and actions they call, the `scripts/ciwf/`
modules those import, and their fixtures. It also lists the files its cases read at run time:

- the tool presets and `.gitignore`;
- the actionlint and zizmor configs;
- a root `deny.toml` or `.cargo/config.toml`;
- the root mise files. Every filter of a shard also holds the shared inputs:
the shard's own workflow file, `scripts/selftest_assert.py`, `scripts/selftest_gate.py`,
`scripts/selftest_pr_caches.sh`, `CHANGELOG.md` and `.release-please-manifest.json`. So an edit to a
shard, and every release-please PR, runs the shard in full.

The verdict, `scripts/selftest_gate.py`, judges each job by the lane outputs of `changes`. A gating
case is one that does not run on hosted macOS. The hosted macOS cases are report-only
([below](#self-test-path-filters)).

- a gating case that its lane and its event select must succeed;
- any other gating case must be skipped;
- `changes` must succeed and report every lane as `true` or `false`.

A selected gating case that skipped fails the gate, and so does an unselected one that ran. Some cases
also name events in their `if`, such as Scorecard on schedule and dispatch. The verdict lists those
events in `ONLY_ON`. A case that calls a block that refuses forks ends its `if` with
`!github.event.repository.fork`. The verdict lists it in `UPSTREAM_ONLY` and reads `FORK`, so a
fork's run expects it skipped.

`self-test-blocks-e.yml` is a block self-test, and its workflow path filter decides
whether it starts. Inside the run, its `changes` job selects the lanes in the same way.
`scripts/selftest_blocks_e.py` then checks the lanes that ran. It requires every gating case of the
other lanes to be skipped. The `e2e-macos` lane
has no path filter: it is selected by event, as [below](#self-test-path-filters).

`tests/test_selftest_paths.py` guards the selection:

- it rebuilds each lane's file set from its case jobs and its gate steps;
- it fails when a filter misses one of those files, or holds a pattern that matches no file;
- it checks that each case names its lane and that the verdict lists every case;
- it checks that each assertion step runs with exactly the cases it asserts;
- it runs the verdict on synthetic job results.

A missed file still skips a case. The nightly run selects every path-filtered lane, so it is the backstop for
every case that runs on a schedule. Two cases of `self-test-supply` run only on their own event,
`supply-merge-group-live` and `supply-dep-review`.

A required check must name the job, and a rule cannot wait on a job of another workflow, so each
shard has its own gate. The ruleset `main` requires `self-test` (GitHub Actions, integration id
15368), and `self-test` waits for its own shard only. Add the three other gates to the ruleset, or a
failing shard does not block a merge. A ruleset owner runs, once the shards are on the default branch:

```sh
gh api repos/sjors-agentic/ci-workflows/rulesets/30000154 > ruleset.json
jq '{name, target, enforcement, conditions, rules: (.rules | map(
      if .type == "required_status_checks"
      then .parameters.required_status_checks += [
        {context: "self-test-lint", integration_id: 15368},
        {context: "self-test-supply", integration_id: 15368},
        {context: "self-test-cache", integration_id: 15368}]
      else . end))}' ruleset.json |
  gh api -X PUT repos/sjors-agentic/ci-workflows/rulesets/30000154 --input -
```

### Self-test path filters

On a pull request, each block self-test (`self-test-blocks-e`, `-build`, `-contracts`, `-homebrew`,
`-hygiene`, `-presets`, `-publish` and `-sign`) starts only when a file that block uses changes. Those files are:

- its own workflow and runner (`scripts/selftest_*.py`);
- the workflows and actions it calls;
- the `scripts/ciwf/` modules they import;
- its fixtures and presets;
- the root manifests, lockfiles and mise files that setup-ci reads, for a block that runs it on the root (blocks-e and build);
- the default `.github/ci-lanes.yml` and `contracts/breaking-allow.yml`, for contracts;
- `.gitignore`, for presets, because Ruff reads it.

A change to a shared module such as `scripts/ciwf/gha.py` starts every block that imports it.

A release-please PR changes `CHANGELOG.md` and `.release-please-manifest.json`. Every filter
lists both, including the one in `self-test-release.yml`. So every block starts and runs its lanes
on the release PR, which is this repository's release candidate. The legs that run only on a
schedule or a dispatch do not run there. `workflow_dispatch` has no filter and runs every lane, and
every block also runs nightly. `scripts/selftest_blocks_e.py` knows the plan outputs of a pull
request, a schedule and a dispatch. A skipped block on a pull request is not a pass, so the filter
is best-effort and the nightly run is the backstop.

A hosted macOS runner can queue for a long time or fail to start. In a sample of nine failed runs of
`self-test-sign`, `self-test-homebrew` and `self-test-blocks-e`, the gate was one failed job. The only
other one was a macOS job, canceled after 15 minutes. The one annotation read was: "The job was not
acquired by Runner of type hosted even after multiple attempts". So an ordinary pull request runs no
hosted macOS job of a block self-test.

| Workflow | macOS jobs | Lane |
| --- | --- | --- |
| `self-test-sign.yml` | `minisign-macos`, `macos`, `macos-download` | `macos` |
| `self-test-homebrew.yml` | `tap-test` | `macos` |
| `self-test-blocks-e.yml` | `e-desktop-macos` | `e2e-macos` |

A `macos` step selects these jobs by event, not by changed files. It is in the `changes` job of sign
and homebrew, and in the `macos-select` job of blocks-e:

| Event | macOS jobs |
| --- | --- |
| a `release-please--*` pull request from this repository | run |
| any other pull request, a fork's `release-please--*` branch included | skipped |
| `workflow_dispatch` | run |
| `schedule`, head changed since the last successful scheduled run | run |
| `schedule`, head unchanged | skipped |
| `schedule`, the `macos-since` job failed | run, and the gate fails on the failed check |

The `macos-since` job calls [nightly-since](nightly-since.md) with `max-age-hours: 0`, so an
unchanged head never runs them again. They skip on a schedule only when that job succeeds and answers
`changed: false`.

The hosted macOS jobs are report-only: no result of theirs fails a gate, on any event, a release-please
pull request included. When one ran and did not succeed, the gate prints a warning that names the job
and its result. It adds the same line to the step summary. So a green self-test gate does not prove
that its macOS jobs passed: read the warnings. The same holds for `setup-ci-macos` in
`self-test-cache`. The other jobs, `macos-since` and the selecting jobs included, fail a gate as before.

The Windows legs (`self-test-build` rust on Windows, the `npm-windows` leg of `self-test-cache`) start
on their block's files only, and take under a minute.

blocks-e fails safe on a pull request. Its path filter lists `**` and then the known non-inputs as
`!` patterns. Those are docs, tests, presets, and the actions, fixtures and modules of other blocks.
So an unknown path runs the workflow. List a new non-input there. `tests/test_selftest_paths.py`
fails when the list hides a file the block uses.

No required check comes from a block self-test, so the merge queue never waits for one. So a block
self-test has no `merge_group` trigger. Its cases already ran on the pull request. In the queue,
they only took runners from the required shards. `selftest_plan.py`, which blocks-e's
`plan-events` case runs, still plans merge groups against built git histories.

The required check `self-test` comes from `self-test.yml`. It has no path filter, so it reports on
every pull request. The deliberate failing legs `g-rust-fail` and `g-timeout` in
`self-test-blocks-e.yml` have no change: they run on `workflow_dispatch` only, and a pull request
skips them.

`tests/test_selftest_paths.py` guards the lists. It rebuilds each block's file set from the `uses`,
`run` and `with` values of its workflows and from the imports of its Python scripts. It fails when
a listed `paths` pattern misses a file, or matches no file. It also checks that a block's own files
start that block only. Inputs built from path parts or read at run time, such as
`presets/schemas/*.json`, are listed in `BLOCK_RUNTIME_INPUTS` and checked there: the preset files the
preset cases copy come from `preset_selftest.CASES`, the rest are listed by hand.
