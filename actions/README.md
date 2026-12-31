# Composite actions

One composite action per directory:

```text
actions/
  <name>/
    action.yml   # runs: using: composite
    README.md    # what it does, a caller example, and the generated interface table
```

| Action | Purpose | Doc |
|---|---|---|
| `setup-ci` | tools through mise, the project install, and caches that only trusted runs save | [README](setup-ci/README.md) |
| `contracts` | the contract gates per kind: TypeSpec, JSON Schema, OpenAPI, protobuf, JSON-RPC and CEL | [README](contracts/README.md) |
| `validate-config` | yamllint, schema validation of YAML, JSON and TOML config, and the `CARGO_TARGET_DIR` rule | [README](validate-config/README.md) |
| `version-stamp` | write the release version into the checkout, with no commit | [README](version-stamp/README.md) |
| `build-rust` | cargo, cross or cargo-dist build of one target, archives and maturin wheels | [README](build-rust/README.md) |
| `build-python` | `uv build` of wheels and sdists, with a smoke install | [README](build-python/README.md) |
| `build-js` | package build and `pnpm pack` | [README](build-js/README.md) |
| `dist-plan` | `dist generate --check` and `dist plan` from a digest-pinned dist, with the plan JSON as an artifact | [README](dist-plan/README.md) |
| `attest` | SBOM per asset, `SHA256SUMS`, provenance and SBOM attestations | [README](attest/README.md) |
| `release-provenance` | classify a tag, then check its version, ancestry and certified RC | [README](release-provenance/README.md) |
| `release-publish` | stage, verify and publish the App-authored GitHub release | [README](release-publish/README.md) |
| `release-certify` | the T8 certifier and gate that `rc-gate.yml` runs | [README](release-certify/README.md) |
| `test` | one test runner on one shard, failed tests in the summary, JUnit and coverage artifacts | [README](test/README.md) |
| `e2e-web` | Playwright against a served web app | [README](e2e-web/README.md) |
| `e2e-cli` | golden and scripted tests of a built CLI, installed in isolation | [README](e2e-cli/README.md) |
| `e2e-desktop` | Tauri WebDriver tests through nextest, under xvfb on Linux | [README](e2e-desktop/README.md) |
| `sign-minisign` | minisign signatures, checked against the committed public key | [README](sign-minisign/README.md) |
| `sign-macos` | codesign with a Developer ID or self-signed identity, then notarisation | [README](sign-macos/README.md) |
| `sign-windows` | SignPath signing of Windows artifacts | [README](sign-windows/README.md) |
| `publish-pypi` | PyPI trusted publishing, after a metadata check | [README](publish-pypi/README.md) |
| `publish-npm` | npm trusted publishing to the tag's dist-tag | [README](publish-npm/README.md) |
| `publish-crates` | crates.io trusted publishing in dependency order | [README](publish-crates/README.md) |
| `publish-homebrew` | render a formula or cask and open a tap PR | [README](publish-homebrew/README.md) |
| `affected` | the changed packages and their dependents, per language, from one three-dot diff | [README](affected/README.md) |
| `plan` | the plan.yml planner as a step: lanes, stages, tiers and the contracts plan, matched with dorny/paths-filter | [README](plan/README.md) |
| `changed-files` | the changed files of a pull request, merge group or push, as a JSON array | [README](changed-files/README.md) |
| `supply-chain` | the supply-chain.yml audit as steps, shared by supply-chain.yml and static-checks.yml | [README](supply-chain/README.md) |
| `security` | the security.yml checks as steps, shared by security.yml and static-checks.yml | [README](security/README.md) |
| `secrets-scan` | the secrets-scan.yml gitleaks scan as a step, shared by secrets-scan.yml and static-checks.yml | [README](secrets-scan/README.md) |

A caller pins one the same way as a workflow:

```yaml
- uses: sjors-agentic/ci-workflows/actions/<name>@<40-hex sha> # vX.Y.Z
```

The rules that hold for the workflows hold here too:

- Shared logic stays in `scripts/ciwf/`, tested with pytest. An action runs it from its own tree,
  `$GITHUB_ACTION_PATH/../../scripts`, so it does not need `scripts/embed.py`.
- An action never uses another composite from this repository. A caller that needs several runs
  `setup-ci` first, then the others.
- Every external `uses:` is pinned to a commit SHA with the version in a comment.
- No Docker actions: the self-hosted pool has no Docker.
- `scripts/gen_docs.py` writes the interface table in each README from `action.yml`.
