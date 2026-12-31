# ci-workflows

Reusable GitHub Actions workflows for srobroek's repositories. They cover dependency and
security audits, secret scanning, lint, test planning, the CI gate, releases and docs
publishing. Callers pin each workflow by commit SHA. Each workflow keeps its logic in
`scripts/ciwf`, tested with pytest and embedded into the workflow file. Every release runs
against intentionally broken fixtures first (`self-test.yml` and its area shards,
[docs/README.md](docs/README.md#self-test)).

## Catalog

| Workflow | Purpose | Events | Caller grants | Secrets | Doc |
|---|---|---|---|---|---|
| `supply-chain.yml` | osv-scanner plus cargo-deny, pip-audit, govulncheck, bundler-audit, zizmor and dependency-review | pull_request, merge_group (diff-filtered), schedule, dispatch | `contents: read` | none | [doc](docs/supply-chain.md) |
| `security.yml` | actionlint, SHA-pin check, Trivy, Checkov, Scorecard (nightly, public repositories) | any | `contents: read, actions: read` | none | [doc](docs/security.md) |
| `hygiene.yml` | opt-in dead code, unused dependencies, duplication and complexity: cargo-shear, vulture, deptry, knip, deadcode, jscpd, lizard (report-only until enforced) | any | `contents: read` | none | [doc](docs/hygiene.md) |
| `secrets-scan.yml` | gitleaks over the PR range or the full history | any | `contents: read` | none | [doc](docs/secrets-scan.md) |
| `sarif-upload.yml` | upload a scanner's SARIF artifact to code scanning | nightly only | `contents: read, security-events: write, actions: read` | none | [doc](docs/sarif-upload.md) |
| `codeql.yml` | CodeQL per language | schedule, dispatch, published release | `contents: read, security-events: write, actions: read` | none | [doc](docs/codeql.md) |
| `ci-gate.yml` | the single required check, and the fast gate of a staged caller | any | none | none | [doc](docs/ci-gate.md) |
| `ci-gate-carry.yml` | opt-in: on a body edit or a non-heavy label, `ci-gate / verdict` carried from the newest real run for the head | pull_request (metadata-only) | `actions: read, pull-requests: read` | none | [doc](docs/ci-gate-carry.md) |
| `lint.yml` | prek, then a Task task or built-in checks per language (Biome and tsc for JS and TS); opt-in `typecheck`, `config`, `shell`, `spell`, `docker`, `patterns`, `imports`, `markdown` and `links` parts | any | `contents: read` | none | [doc](docs/lint.md) |
| `contracts.yml` | contract gates per kind (TypeSpec, JSON Schema, OpenAPI, protobuf, JSON-RPC, CEL) against the base commit | pull_request, merge_group, schedule, dispatch | `contents: read` | none | [doc](docs/contracts.md) |
| `plan.yml` | lanes, test tiers, stages and the heavy-tier switch per event, capabilities, the contracts plan | any | `contents: read` | none | [doc](docs/plan.md) |
| `nightly-since.yml` | skip the nightly heavy tier when the default branch has no commit since the last nightly that tested it, within `max-age-hours` (168) | schedule | `contents: read, actions: read` | none | [doc](docs/nightly-since.md) |
| `heavy.yml` | one sharded heavy-tier suite (`SHARD=k/n`) on the PR head, and its `heavy-gate` | any but pull_request_target | `contents: read` | none | [doc](docs/heavy.md) |
| `warm-cache.yml` | opt-in guard around a caller's cache warm-up: a lookup-only marker probe before the warm legs, and the marker save after them | push, schedule (default branch only) | `contents: read` | none | [doc](docs/warm-cache.md) |
| `test.yml` | one test runner (nextest, pytest, vitest, bun, go, playwright, custom) over an `os` by shard matrix | any | `contents: read` | none | [doc](docs/test.md) |
| `affected.yml` | the packages a pull request changes, per language (Rust, Python, TypeScript, Go); every package in the merge queue and on other events | any | `contents: read` | none | [doc](docs/affected.md) |
| `mutation.yml` | mutation testing (cargo-mutants, mutmut): the PR's changes and the code its tests cover, or the whole project in `mode: release` for the release-candidate gate; report-only unless `gate` is set | pull_request, schedule, dispatch | `contents: read` | none | [doc](docs/mutation.md) |
| `test-report.yml` | one summary of a run's JUnit and coverage artifacts: failed, flaky and quarantined tests, test cost against the default branch, a budget, diff coverage | any | `contents: read, actions: read` | none | [doc](docs/test-report.md) |
| `flake-hunt.yml` | nightly or weekly repeat runs of tests (nextest, pytest, go) that report flaky tests and never gate a change | schedule, dispatch | `contents: read` | none | [doc](docs/flake-hunt.md) |
| `flake-report.yml` | nightly report of flaky tests (pass and fail on one SHA, or a pass on retry) from the JUnit artifacts of recent runs; report-only unless `fail-on-flaky` | schedule, dispatch | `contents: read, actions: read` | none | [doc](docs/flake-report.md) |
| `e2e.yml` | web (Playwright), desktop (Tauri WebDriver) or cli (golden) end-to-end tests against the built artifact | any | `contents: read` | none | [doc](docs/e2e.md) |
| `bench.yml` | one benchmark tool (criterion, gungraun, pytest-benchmark, go, vitest, hyperfine) on the head and the base commit or a stored baseline; report-only, a gate only for instruction counts | any | `contents: read` | none | [doc](docs/bench.md) |
| `codspeed.yml` | upload benchmarks to CodSpeed (simulation on hosted runners, walltime on macro runners); report-only, never required | push, pull_request, schedule, workflow_dispatch, rc-gate (not merge_group) | `contents: read, id-token: write` | none | [doc](docs/codspeed.md) |
| `fuzz.yml` | time-boxed fuzzing (Rust with bolero or cargo-fuzz, atheris, Go, jazzer.js, schemathesis) with a cached corpus; nightly or heavy tier only | schedule, dispatch (refuses pull_request and merge_group) | `contents: read` | none | [doc](docs/fuzz.md) |
| `codecov.yml` | send coverage artifacts, and with `test-results` the JUnit artifacts of a public repository, to Codecov with OIDC from one hosted job | any | `contents: read, id-token: write` | none | [doc](docs/codecov.md) |
| `pr-title.yml` | Conventional Commits title check | pull_request, merge_group | none | none | [doc](docs/pr-title.md) |
| `release-please.yml` | release PR and releases | push | `contents, pull-requests: write` | `app-private-key` (with `app-client-id`) | [doc](docs/release-please.md) |
| `build.yml` | one build leg per target, version-stamped, then `SHA256SUMS` | `workflow_call` from `release.yml` | `contents: read` | none | [doc](docs/build.md) |
| `release-candidate.yml` | tag the release PR head as the next RC | dispatch, `release:rc` label | `contents, pull-requests: read` | `app-private-key` (with `app-client-id`) | [doc](docs/release-candidate.md) |
| `release-verified-run.yml` | on a release tag, fetch the one artifact of the first-attempt successful merge_group run of the tag's commit, by id; fail closed when there is none | `workflow_call` from the tag's workflow | `actions: read` | none | [doc](docs/release-verified-run.md) |
| `rc-gate.yml` | RC certificates, the heavy tier of release PRs, and the `release/rc-gate` status (T8) | pull_request (pull_request_target is deprecated), merge_group, workflow_run, dispatch | `contents, pull-requests, actions, checks, statuses: read` | `app-private-key` (with `app-client-id`) | [doc](docs/rc-gate.md) |
| `homebrew-tap-test.yml` | `brew style`, `brew audit --online`, install and uninstall of a tap's changed files | pull_request | `contents: read` | none | [doc](docs/homebrew-tap-test.md) |
| `cargo-dist-dispatch.yml` | after the merge of a release PR that moves the version to a stable one, create `release-verify/<tag>` at the merge commit and dispatch cargo-dist's `release.yml` on it ([cargo-dist releases](docs/cargo-dist.md)) | push | `contents: read, pull-requests: read, actions: write` | none; the release App from its `release-app` environment | [doc](docs/cargo-dist-dispatch.md) |
| `cargo-dist-evidence.yml` | cargo-dist local-artifacts job: pass only when a CI run at the release commit succeeded, and bind a publishing run to `release-verify/<tag>`; tests nothing | `workflow_call` from dist's `release.yml` | `actions: read` | none | [doc](docs/cargo-dist-evidence.md) |
| `cargo-dist-sign.yml` | cargo-dist publish job: minisign signatures of every release asset, the aggregate `dist-manifest.json` included, for `announce` | `workflow_call` from dist's `release.yml` | `contents: read` | none; `MINISIGN_SECRET_KEY` and `MINISIGN_PASSWORD` from its `environment` | [doc](docs/cargo-dist-sign.md) |
| `cargo-dist-tag.yml` | last step of a cargo-dist publish job: create the plan's tag at the release commit with the release App | `workflow_call` from the caller's publish job | none | none; the release App from its `release-app` environment | [doc](docs/cargo-dist-tag.md) |
| `pages-deploy.yml` | deploy a Pages artifact in the same repository | push | `pages: write, id-token: write` | none | [doc](docs/pages-deploy.md) |
| `docs-publish.yml` | build a site and push it to another repository | push, pull_request (build only) | `contents: read` | `deploy-key` or `app-private-key` | [doc](docs/docs-publish.md) |

Never pass `secrets: inherit`. Name each secret.

Composite actions, for a caller's own job steps ([actions/README.md](actions/README.md)):

| Action | Purpose | Doc |
|---|---|---|
| `actions/plan` | the plan.yml planner as a step of the caller's own `changes` job | [README](actions/plan/README.md) |
| `actions/setup-ci` | tools through mise, the project install from its lockfiles, and caches that only trusted runs save | [README](actions/setup-ci/README.md) |
| `actions/contracts` | the contract gates per kind, with breaking checks against the base commit | [README](actions/contracts/README.md) |
| `actions/validate-config` | yamllint, schema validation of YAML, JSON and TOML config, and the `CARGO_TARGET_DIR` rule | [README](actions/validate-config/README.md) |
| `actions/version-stamp` | write the release version into the checkout, with no commit | [README](actions/version-stamp/README.md) |
| `actions/build-rust` | cargo, cross or cargo-dist build of one target, archives and maturin wheels | [README](actions/build-rust/README.md) |
| `actions/dist-plan` | `dist generate --check` and `dist plan` from a digest-pinned dist, with the plan JSON as an artifact | [README](actions/dist-plan/README.md) |
| `actions/build-python` | `uv build` of wheels and sdists, with a smoke install | [README](actions/build-python/README.md) |
| `actions/build-js` | package build and `pnpm pack` | [README](actions/build-js/README.md) |
| `actions/attest` | SBOM per asset, `SHA256SUMS`, provenance and SBOM attestations | [README](actions/attest/README.md) |
| `actions/release-provenance` | classify a tag, then check its version, ancestry and certified RC | [README](actions/release-provenance/README.md) |
| `actions/release-publish` | stage, verify and publish the App-authored GitHub release | [README](actions/release-publish/README.md) |
| `actions/release-certify` | the T8 certifier and gate that `rc-gate.yml` runs | [README](actions/release-certify/README.md) |
| `actions/test` | one test runner on one shard, failed tests in the summary, JUnit and coverage artifacts | [README](actions/test/README.md) |
| `actions/e2e-web` | Playwright against a served web app | [README](actions/e2e-web/README.md) |
| `actions/e2e-cli` | golden and scripted tests of a built CLI, installed in isolation | [README](actions/e2e-cli/README.md) |
| `actions/e2e-desktop` | Tauri WebDriver tests through nextest, under xvfb on Linux | [README](actions/e2e-desktop/README.md) |
| `actions/sign-minisign` | minisign signatures, checked against the committed public key | [README](actions/sign-minisign/README.md) |
| `actions/sign-macos` | codesign with a Developer ID or self-signed identity, then notarisation | [README](actions/sign-macos/README.md) |
| `actions/sign-windows` | SignPath signing of Windows artifacts | [README](actions/sign-windows/README.md) |
| `actions/publish-pypi` | PyPI trusted publishing, after a metadata check | [README](actions/publish-pypi/README.md) |
| `actions/publish-npm` | npm trusted publishing to the tag's dist-tag | [README](actions/publish-npm/README.md) |
| `actions/publish-crates` | crates.io trusted publishing in dependency order | [README](actions/publish-crates/README.md) |
| `actions/publish-homebrew` | render a formula or cask and open a tap PR | [README](actions/publish-homebrew/README.md) |
| `actions/affected` | the changed packages and their dependents, per language, from one three-dot diff | [README](actions/affected/README.md) |
| `actions/changed-files` | the changed files of a pull request, merge group or push, as a JSON array | [README](actions/changed-files/README.md) |

The publish actions run in a job of the caller's release workflow, never in a reusable workflow
of this repository. [docs/publish.md](docs/publish.md) has one caller job per registry and the
rules that keep a trusted publisher's binding.

lint, security, supply-chain, docs-publish and codeql cache their dependencies and tools. Every
run restores. Only default-branch `push` or `schedule` runs save, and a `merge_group` run saves
only on the pool. Pass `cache: false` to turn a call's caches off. A repository with no `push` CI
warms its caches with [warm-cache.yml](docs/warm-cache.md). See [docs/caching.md](docs/caching.md).

## Quick start

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: ci
on:
  pull_request:
  merge_group:
permissions: {}
jobs:
  supply-chain:
    uses: sjors-agentic/ci-workflows/.github/workflows/supply-chain.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      languages: auto # or '["auto", "!go"]', or '["rust"]'
```

`languages` is `auto` or a JSON array. In the array, `"auto"` detects languages, `"name"` forces
one, and `"!name"` excludes one. Excluding needs `"auto"` in the same array. A forced language
with no files is an error. A workflow ignores a name it does not use, with a notice.
supply-chain, lint and security take `languages`. secrets-scan takes no such input. It does not
need one, because gitleaks reads every file.

The tests of every repository fall into three tiers:

- T1 runs on the PR;
- T2 runs in the merge queue;
- T3, the heavy tier, blocks every release.

[docs/test-tiers.md](docs/test-tiers.md) has the triggers, the queue budget and the merge-queue
settings.

## Shared Taskfiles

`taskfiles/` holds the task entry points that CI and people share: `lint`, `lint-changed`, `check`,
`test`, `test-heavy`, `ci` and `setup`, plus `check-<lang>` and `test-<lang>` per language. A
repository includes them as remote Taskfiles pinned to a release tag and keeps only its own tasks.
[docs/taskfiles.md](docs/taskfiles.md) has the layout, how to override a shared task, the pin and
trust settings and the offline behaviour.

## A full consumer

Jobs run on hosted runners. A public repository needs nothing more. A private repository sets the
repository variable `CI_RUNNER` to a JSON label list of its self-hosted runners, for example
`["self-hosted","linux","x64","pool-x86"]`. It then writes
`runs-on: ${{ fromJSON(vars.CI_RUNNER || '"ubuntu-latest"') }}` on its own jobs and passes
`runs-on: ${{ vars.CI_RUNNER || '"ubuntu-latest"' }}` to the reusable workflows that declare a
`runs-on` input (CodeQL stays hosted). Every `runs-on` input takes JSON; some also take a bare
label ([docs/plan.md](docs/plan.md#runners)). Set `CI_RUNNER` on the
repository, never on an organization that also holds public repositories, and keep fork
workflows off in a private repository that uses it ([docs/plan.md](docs/plan.md#runners)). Jobs that need Docker, secrets or write grants stay on
hosted runners.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: ci
# Code CI starts on a new head or a draft marked ready; the title check is its own workflow
# (docs/test-tiers.md#triggers-and-concurrency).
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  merge_group:
    types: [checks_requested]
permissions: {}
# A new push cancels the PR's older run. Merge-queue runs are never cancelled.
concurrency:
  group: ${{ github.event_name == 'pull_request' && format('ci-pr-{0}', github.event.pull_request.number) || format('ci-{0}-{1}-{2}', github.event_name, github.sha, github.run_id) }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  changes:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions: {contents: read}
    outputs:
      plan: ${{ steps.plan.outputs.plan }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - id: plan # your classifier; one boolean per gated job
        run: echo 'plan={"lint":true,"test":true,"supply-chain":true}' >> "$GITHUB_OUTPUT"

  lint:
    needs: changes
    if: ${{ !cancelled() && fromJSON(needs.changes.outputs.plan).lint }}
    uses: sjors-agentic/ci-workflows/.github/workflows/lint.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
    # A private repository adds:
    # with:
    #   runs-on: ${{ vars.CI_RUNNER || '"ubuntu-latest"' }}

  test:
    needs: changes
    if: ${{ !cancelled() && fromJSON(needs.changes.outputs.plan).test }}
    runs-on: ubuntu-latest # private: ${{ fromJSON(vars.CI_RUNNER || '"ubuntu-latest"') }}
    timeout-minutes: 30
    permissions: {contents: read}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - uses: go-task/setup-task@a00fbb05ce67b35648be3c78cbc9fd85354c757e # v2.2.0
        with: {version: 3.55.0}
      - run: task test

  # Runs on every PR and in the merge queue; it diffs the change itself and audits only the
  # ecosystems whose lockfiles, manifests or workflows changed.
  supply-chain:
    needs: changes
    if: ${{ fromJSON(needs.changes.outputs.plan).supply-chain }}
    uses: sjors-agentic/ci-workflows/.github/workflows/supply-chain.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}

  ci-gate:
    if: ${{ always() }}
    needs: [changes, lint, test, supply-chain]
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate.yml@<40-hex> # vX.Y.Z
    permissions: {}
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.changes.outputs.plan }}
```

A staged caller runs its fast jobs first and skips the slow jobs when a fast job fails. To stage,
mark the slow lanes `stage: slow` and add a fast gate ([docs/test-tiers.md](docs/test-tiers.md#stages)).

### Nightly

`nightly.yml` runs the heavy tier, T3 ([docs/test-tiers.md](docs/test-tiers.md)), and the audits.
It runs on the default branch, so it also saves the caches that pull requests restore (a merge
group's caches are invisible to them).

- `since` calls [nightly-since.yml](docs/nightly-since.md). On a schedule with no commit since the
  last nightly that tested the head, and less than `max-age-hours` (168) after it, plan turns the
  heavy tier off. A daily schedule therefore runs the heavy tier on an unchanged head about once
  a week. Any failure of that check leaves the heavy tier on.
- `heavy` calls the repository's own `heavy.yml`.
- The audit and cache-saving jobs do not need `since`, so they run every night.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: nightly
on:
  schedule:
    - cron: "23 2 * * *"
  workflow_dispatch:
permissions: {}
jobs:
  since:
    uses: sjors-agentic/ci-workflows/.github/workflows/nightly-since.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, actions: read}
  plan:
    needs: since
    if: ${{ !cancelled() }}
    uses: sjors-agentic/ci-workflows/.github/workflows/plan.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
    with:
      nightly-changed: ${{ needs.since.outputs.changed }}
  heavy:
    needs: plan
    if: ${{ !cancelled() && needs.plan.outputs.heavy == 'true' }}
    uses: ./.github/workflows/heavy.yml
    permissions: {contents: read}
  lint:
    uses: sjors-agentic/ci-workflows/.github/workflows/lint.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
  supply-chain:
    uses: sjors-agentic/ci-workflows/.github/workflows/supply-chain.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
  security:
    uses: sjors-agentic/ci-workflows/.github/workflows/security.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, actions: read}
  secrets-scan:
    uses: sjors-agentic/ci-workflows/.github/workflows/secrets-scan.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
  sarif-supply-chain:
    needs: supply-chain
    if: ${{ !cancelled() && needs.supply-chain.outputs.sarif == 'true' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/sarif-upload.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, security-events: write, actions: read}
    with:
      artifact-name: sarif-supply-chain
      category-prefix: supply-chain
  sarif-security:
    needs: security
    if: ${{ !cancelled() && needs.security.outputs.sarif == 'true' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/sarif-upload.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, security-events: write, actions: read}
    with:
      artifact-name: sarif-security
      category-prefix: security
  sarif-secrets-scan:
    needs: secrets-scan
    if: ${{ !cancelled() && needs.secrets-scan.outputs.sarif == 'true' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/sarif-upload.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, security-events: write, actions: read}
    with:
      artifact-name: sarif-secrets-scan
      category-prefix: secrets-scan
  codeql:
    uses: sjors-agentic/ci-workflows/.github/workflows/codeql.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, security-events: write, actions: read}
    with:
      languages: '["actions", "rust"]'  # optional: empty detects them
```

A CodeQL caller triggers on `schedule`, `workflow_dispatch` and `release: {types: [published]}`, and
its job carries `if: github.event_name != 'release' || !github.event.release.prerelease`.

Only the `sarif-*` and `codeql` jobs grant `security-events: write`. Each upload runs only when its scan saved SARIF. CodeQL and Scorecard run on a schedule, on dispatch and, for CodeQL, on a published release.
No ruleset requires them.

## Renovate presets

- `"github>sjors-agentic/ci-workflows//renovate/default"` sets weekly updates, automerge for minor and
  patch updates at 1.0 or later once CI passes (production dependencies included), automerge for
  digest, pin and lock file maintenance updates, and dashboard approval for majors and 0.x minors.
  It also includes the two presets below.
- `"github>sjors-agentic/ci-workflows//renovate/ci-workflows"` bumps the ci-workflows pins at any
  time, with no release-age wait, and automerges minor, patch and digest updates.
- `"github>sjors-agentic/ci-workflows//renovate/cargo-dist"` bumps `cargo-dist-version` in
  the `[dist]` table of `dist-workspace.toml`, or `[workspace.metadata.dist]` in `Cargo.toml`. It waits 7 days, adds the `cargo-dist` label and opens a
  separate PR that never automerges. Run `dist generate` (or the repository's generator script) and
  commit the output in that PR. Majors and 0.x minors wait for dashboard approval.

The ci-workflows pins are a fast lane. They are our own releases, already reviewed in this repository
and gated by its self-test, so Renovate offers a release as soon as it is out. They get their own
`ci-workflows` branch and PR, and the default preset's generic and `github actions` groups exclude
them, so they never wait for the weekly `github actions` PR (before 6am on Monday). A ci-workflows
major still needs dashboard approval; a minor or patch gets `deps:routine` and a major gets `major`.
Those labels come from the default preset only: the standalone `renovate/ci-workflows` preset sets
no labels, so a repository that extends only it gets Renovate's own default labels. The fast lane is a
package rule, so it also beats a repository's own top-level `schedule` and `minimumReleaseAge` (for
example `minimumReleaseAge "7 days"` with `schedule "before 6am on monday"`).

Append `#vX.Y.Z` to a preset to pin it.

Minor and patch updates at 1.0 or later share one PR per manager (`github actions` for GitHub
Actions, which also takes digest and pin updates). 0.x minors and patches are never grouped, not
even in a group an earlier preset sets (`config:recommended`'s monorepo groups, such as
`go-openapi packages`, or the ci-workflows pins): a group's PR automerges only when every member
does and needs approval when any member does, so a 0.x minor would otherwise hold back or relabel
the stable updates. A 0.x minor needs approval and never automerges. A 0.x patch gets its own PR,
labelled `deps:routine`, and does not automerge. Their branches differ (`dependency-0.x` for minors,
`dependency-0.2.x` for patches), so one dependency pinned at two versions in two files never puts a 0.x
minor and a 0.x patch in one PR. A vulnerability fix uses its own `…-vulnerability` branch. Majors keep a monorepo group, so a monorepo's
majors share one PR that needs approval. The version tests accept a `v` prefix and range operators
(`v0.2.0`, `^0.4.0`).

The default preset labels every Renovate PR, so notification filters can tell routine updates
from ones that need a person:

| PR | Labels |
|---|---|
| minor, patch, digest, pin, pinDigest, lock file maintenance | `dependencies`, `deps:routine` |
| major, or a minor of a 0.x version | `dependencies`, `major` |
| vulnerability fix (automerges once CI passes, any version) | `dependencies`, `security` |
| any other update (`replacement`, `rollback`) | `dependencies` |

Vulnerability fixes get their own PR, need no dashboard approval and automerge once CI passes,
through the usual PR automerge and merge queue. Security fixes automerge once CI passes, including a
major fix version or a 0.x minor; CI and the merge queue are the guard. That rule overrides the
major and 0.x rules, and `minimumReleaseAge` is `null` on both paths (`vulnerabilityAlerts` and that rule), so a fix does not wait; the checker asserts it. This covers
Renovate's `vulnerabilityAlerts` and the updates that `config:recommended`'s `security:php2shell`
flags without `force`, through a rule that matches `isVulnerabilityAlert`. A repository opts
out by setting `vulnerabilityAlerts.automerge` to `false`; a `php2shell` update, which does not go
through `vulnerabilityAlerts`, also needs its own package rule with `matchJsonata:
["isVulnerabilityAlert = true"]` and `automerge: false`.

The exception is the cargo-dist pin (depType `cargo-dist`): the last rule stops it from automerging,
even as a vulnerability fix. That rule cannot reach the forced rule of `vulnerabilityAlerts`, which
turns automerge on. Renovate 45.35.2 maps no advisory source to the pin's `github-releases`
datasource, so that path does not raise alerts for it.

Renovate's `labels` option replaces earlier values rather than adding to them. A repository
that sets `labels` in a package rule for minor or patch updates, or sets
`vulnerabilityAlerts.labels`, overrides these. A repository that uses `addLabels` keeps
`deps:routine` on a security PR.

`task renovate` validates the preset files, then runs `scripts/renovate_rules_check.mjs`, which
evaluates the rules with the pinned Renovate's own evaluator over a table of cases (labels,
automerge, approval, group), and checks that no branch mixes `deps:routine` with `major` or
`security`.

To run the same cases against another repository's preset, pass local JSON files; they merge in
order, a later file overriding an earlier one. A `github>sjors-agentic/ci-workflows//renovate/<name>`
extends resolves to this checkout, so a preset that extends this one needs only its own file. Any
other `github>` extends cannot be resolved offline: it is skipped with a note, so add its file to
the list. The check refuses what it cannot evaluate faithfully and exits non-zero: an extends with a
`#ref` pin (pinned presets are not supported; check against the pinned revision's checkout) and a
non-empty `ignorePresets`. `task renovate` runs these refusals as negative cases. The cases expect this preset's behaviour, so an override (for example
`vulnerabilityAlerts.automerge: false`) shows up as failing security cases.

```sh
npx --yes --package renovate@<renovate_version> -- node scripts/renovate_rules_check.mjs \
  /path/to/other-repo/renovate/org.json
```

Layers, from shared to local. Each layer names the one above it in `extends`; Mend's inherited
organisation config is not relied on.

1. This preset holds every shared rule.
2. An organisation that needs its own rules keeps them in an organisation preset
   (`github>sjors-agentic/ci-workflows//renovate/<org>`, or a `<org>/renovate-config` repository),
   which extends this one.
3. A repository's `renovate.json5` extends this preset, or its organisation preset, and keeps
   only the rules that this repository needs.

### Consumer rules

A repository's own package rules come after both presets, so they win. Any repository rule that sets
`groupName` or `schedule` for github-actions must exclude the pins with
`"matchPackageNames": ["!sjors-agentic/ci-workflows"]`. Otherwise the rule takes the pins back: they join
its group's branch (for example `renovate/github-actions-non-major`) and the fast lane is lost. A rule
grouping several managers, such as `"matchManagers": ["npm", "github-actions"]` with
`"groupName": "{{manager}} non-major"`, needs the same exclusion. `scripts/renovate_rules_check.mjs`
tests both the defeated and the excluded form.

## Versioning

Releases are `vX.Y.Z` tags. `v1` follows the latest `v1.Y.Z`. The rules for breaking changes,
new checks and deprecations are in [docs/README.md](docs/README.md). This repository releases
through the release App, so its release PRs run self-test like any other PR.

## Private repositories on GitHub Free

GitHub Free has no rulesets or required checks for private repositories. There, `ci-gate` is a
signal you read, not a merge block. CodeQL and code scanning uploads also need GitHub Code
Security on a private repository.

## License

Apache-2.0. See [LICENSE](LICENSE).
