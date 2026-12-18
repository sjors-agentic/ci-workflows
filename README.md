# ci-workflows

Reusable GitHub Actions workflows for srobroek's repositories. They cover dependency and
security audits, secret scanning, lint, runner selection, the CI gate, releases and docs
publishing. Callers pin each workflow by commit SHA. Each workflow keeps its logic in
`scripts/ciwf`, tested with pytest and embedded into the workflow file. Every release runs
against intentionally broken fixtures first (`self-test.yml`).

## Catalog

| Workflow | Purpose | Events | Caller grants | Secrets | Doc |
|---|---|---|---|---|---|
| `supply-chain.yml` | osv-scanner plus cargo-deny, pip-audit, govulncheck, bundler-audit, zizmor and dependency-review | pull_request (with `paths:`), schedule, dispatch; merge_group refused | `contents: read` | none | [doc](docs/supply-chain.md) |
| `security.yml` | actionlint, zizmor, pin check, trivy config, Scorecard | any | `contents: read, actions: read` | none | [doc](docs/security.md) |
| `secrets-scan.yml` | gitleaks over the PR range or the full history | any | `contents: read` | none | [doc](docs/secrets-scan.md) |
| `sarif-upload.yml` | upload a scanner's SARIF artifact to code scanning | nightly only | `contents: read, security-events: write, actions: read` | none | [doc](docs/sarif-upload.md) |
| `codeql.yml` | CodeQL per language | schedule, dispatch | `contents: read, security-events: write, actions: read` | none | [doc](docs/codeql.md) |
| `ci-gate.yml` | the single required check | any | none | none | [doc](docs/ci-gate.md) |
| `lint.yml` | prek, then a just recipe or built-in checks per language | any | `contents: read` | none | [doc](docs/lint.md) |
| `select-runner.yml` | pool runner, or a hosted or Blacksmith fallback | any | none | `app-private-key` (optional) | [doc](docs/select-runner.md) |
| `pr-title.yml` | Conventional Commits title check | pull_request, merge_group | none | none | [doc](docs/pr-title.md) |
| `release-please.yml` | release PR and releases | push | none (`app`) or `contents, pull-requests: write` | `app-private-key` (`app`) | [doc](docs/release-please.md) |
| `release-plz.yml` | Rust release PR and crates.io publish | push | `contents: read, id-token: write` | `app-private-key` | [doc](docs/release-plz.md) |
| `pages-deploy.yml` | deploy a Pages artifact in the same repository | push | `pages: write, id-token: write` | none | [doc](docs/pages-deploy.md) |
| `docs-publish.yml` | build a site and push it to another repository | push, pull_request (build only) | `contents: read` | `deploy-key` or `app-private-key` | [doc](docs/docs-publish.md) |
| `openwiki.yml` | regenerate OpenWiki pages and open a PR | caller's choice | `contents, pull-requests: write` (+ `id-token: write` for Bedrock) | `llm-api-key`, `langsmith-api-key`, `app-private-key` | [doc](docs/openwiki.md) |

Never pass `secrets: inherit`. Name each secret.

## Quick start

```yaml
jobs:
  supply-chain:
    uses: srobroek/ci-workflows/.github/workflows/supply-chain.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      languages: auto # or '["auto", "!go"]', or '["rust"]'
```

`languages` is `auto` or a JSON array. In the array, `"auto"` detects languages, `"name"` forces
one, and `"!name"` excludes one. Excluding needs `"auto"` in the same array. A forced language
with no files is an error. A name that a workflow does not use is ignored with a notice.

## A full consumer

`ci.yml`:

```yaml
name: ci
on:
  pull_request:
  merge_group:
permissions: {}
jobs:
  changes:
    runs-on: ubuntu-latest
    permissions: {contents: read}
    outputs:
      plan: ${{ steps.plan.outputs.plan }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - id: plan # your classifier; one boolean per gated job
        run: echo 'plan={"lint":true,"supply-chain":true}' >> "$GITHUB_OUTPUT"

  select-runner:
    uses: srobroek/ci-workflows/.github/workflows/select-runner.yml@<40-hex> # vX.Y.Z
    permissions: {}
    secrets:
      app-private-key: ${{ secrets.RUNNER_SELECT_APP_KEY }}

  lint:
    needs: [changes, select-runner]
    if: ${{ fromJSON(needs.changes.outputs.plan).lint }}
    uses: srobroek/ci-workflows/.github/workflows/lint.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
    with:
      runs-on: ${{ needs.select-runner.outputs.runs-on }}

  supply-chain:
    needs: changes
    if: ${{ github.event_name == 'pull_request' && fromJSON(needs.changes.outputs.plan).supply-chain }}
    uses: srobroek/ci-workflows/.github/workflows/supply-chain.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}

  ci-gate:
    if: ${{ always() }}
    needs: [changes, lint, supply-chain]
    uses: srobroek/ci-workflows/.github/workflows/ci-gate.yml@<40-hex> # vX.Y.Z
    permissions: {}
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.changes.outputs.plan }}
```

supply-chain does not run in the merge queue (`merge_group`). Set the classifier's
`supply-chain` key from the paths in [docs/supply-chain-paths.yml](docs/supply-chain-paths.yml),
and make it false on `merge_group`.

`nightly.yml`:

```yaml
name: nightly
on:
  schedule:
    - cron: "23 2 * * *"
  workflow_dispatch:
permissions: {}
jobs:
  supply-chain:
    uses: srobroek/ci-workflows/.github/workflows/supply-chain.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
  security:
    uses: srobroek/ci-workflows/.github/workflows/security.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, actions: read}
  secrets-scan:
    uses: srobroek/ci-workflows/.github/workflows/secrets-scan.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read}
  sarif:
    needs: [supply-chain, security, secrets-scan]
    if: ${{ !cancelled() }}
    strategy:
      fail-fast: false
      matrix:
        source: [supply-chain, security, secrets-scan]
    uses: srobroek/ci-workflows/.github/workflows/sarif-upload.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, security-events: write, actions: read}
    with:
      artifact-name: sarif-${{ matrix.source }}
      category-prefix: ${{ matrix.source }}
  codeql:
    uses: srobroek/ci-workflows/.github/workflows/codeql.yml@<40-hex> # vX.Y.Z
    permissions: {contents: read, security-events: write, actions: read}
    with:
      languages: '["actions", "rust"]'
```

Only the `sarif` and `codeql` jobs grant `security-events: write`.

## Renovate presets

- `"github>srobroek/ci-workflows//renovate/default"` sets weekly grouped updates, automerge for
  minor and patch dev dependencies at 1.0 or later, and dashboard approval for majors. It also
  includes the preset below.
- `"github>srobroek/ci-workflows//renovate/ci-workflows"` bumps the ci-workflows pins at any
  time after one day, and automerges minor, patch and digest updates.

Append `#vX.Y.Z` to a preset to pin it.

## Versioning

Releases are `vX.Y.Z` tags. `v1` follows the latest `v1.Y.Z`. The rules for breaking changes,
new checks and deprecations are in [docs/README.md](docs/README.md). A release PR opened with
`GITHUB_TOKEN` does not trigger CI. A maintainer runs
`gh workflow run self-test.yml --ref release-please--branches--main` on it before merging.

## Private repositories on GitHub Free

GitHub Free has no rulesets or required checks for private repositories. There, `ci-gate` is a
signal you read, not a merge block. CodeQL and code scanning uploads also need GitHub Code
Security on a private repository.

## License

Apache-2.0. See [LICENSE](LICENSE).
