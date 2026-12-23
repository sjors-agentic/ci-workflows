# Remote prek hooks

`.pre-commit-hooks.yaml` publishes four hooks. prek installs this repository as a Python
package and runs `ciwf-hook <name>`.

| Hook | Stage | Check |
| --- | --- | --- |
| `ciwf-header` | pre-commit | A managed workflow (`synced` or `rendered` in the manifest) starts with the managed-CI header, then the version line with the manifest's `ciwf` version. No other workflow starts with the header line. |
| `ciwf-presets-drift` | pre-commit | Each manifest entry passes its mode's check ([README.md](README.md#manifest)). |
| `close-keywords` | commit-msg | Rewrites `Closes #1, #2` to `Closes #1, closes #2`, because GitHub closes only the first issue of a list. It exits 0 after a rewrite. |
| `no-ai-attribution` | commit-msg | Fails when the message names an AI agent as an author, for example in a co-author trailer or a "Generated with" line. A trailer must name the agent itself or an agent address. A person named Claude and a `dependabot[bot]` trailer pass. |

The managed-CI header and the version line are:

```text
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
# ciwf: template vX.Y.Z (copier update to regenerate)
```

## Baseline

`presets/prek/` holds the baseline `.pre-commit-config.yaml` as one fragment per language. Each
fragment is a `repos:` list. repo-template merges `base.yaml` and the repository's language
fragments, and replaces `CIWF_VERSION` with the manifest's `ciwf` version. A repository that is not
on the template copies the fragments by hand.

| Fragment | Hooks | Pinned to |
| --- | --- | --- |
| `base.yaml` | trailing-whitespace and end-of-file-fixer (prek built-ins), typos, markdownlint-cli2, check-jsonschema (workflows, actions, renovate), actionlint, zizmor, gitleaks-staged, the four ciwf hooks | `TYPOS_VERSION` and `MARKDOWNLINT_CLI2_VERSION` of lint.yml |
| `shell.yaml` | shellcheck, shfmt | `SHELLCHECK_VERSION`, `SHFMT_VERSION` |
| `docker.yaml` | hadolint | `HADOLINT_VERSION` |
| `python.yaml` | ruff check and format | `RUFF_VERSION` |
| `ts.yaml` | biome check | `BIOME_VERSION` |
| `go.yaml` | golangci-lint fmt (gofmt), on the staged files | `GOLANGCI_LINT_VERSION` |
| `rust.yaml` | cargo fmt --check | the repository's toolchain |
| `pre-push.yaml` | `generated-drift`, optional | the repository's own `entry` |
| `hygiene.yaml` | `hygiene-staged` (pre-commit) and `hygiene-deps` (pre-push), optional ([below](#hygiene)) | the `taskfiles/hygiene.yml` include |

`pre-push.yaml` holds one local hook on the `pre-push` stage. It runs the repository's single generated-artifact check, for example `just contracts-drift` or `just check-generated`. A system hook runs one command without a shell, so wrap a chain: `sh -c 'task generate && git diff --exit-code'`. Take it only where that check runs in about 60 s or less. The repository sets `entry`. CI runs the same check as its own step, and prek in CI runs the pre-commit stage only, so the hook never runs there. Install it with `prek install --hook-type pre-push`.

`markdownlint-cli2.jsonc` is the `.markdownlint-cli2.jsonc` for a repository without the shared
markdownlint base: the same rules, inline.

<a id="hygiene"></a>`hygiene.yaml` is an opt-in fragment with two local hooks. Both run tasks of the shared
[`taskfiles/hygiene.yml`](../taskfiles.md), so the repository's `Taskfile.yml` must include it.
`ciwf-presets-drift` reports a missing include and names the line to add.

- `hygiene-staged` (pre-commit) runs `task hygiene:staged`: complexity only, on the staged files, and
  a function new over the limit or worse than at `HEAD` fails. It takes about 1.5 s on a 6,900-file
  repository. It exits at once under `CI`, where lint.yml's `hygiene` input does the same job.
- `hygiene-deps` (pre-push) runs `task hygiene:diff "HYGIENE_CHECKS=shear vulture"`: a push fails
  only on an unused Rust dependency or Python dead code that `origin/<default branch>` does not have.
  knip and deptry need the installed dependencies, so they stay in CI. Install it with
  `prek install --hook-type pre-push`.

The pre-commit budget is 10–15 s for every hook together. Set `HYGIENE_ENFORCE` in the Taskfile's
`vars:` to make the hooks warn on some checks only. Set `HYGIENE_ENFORCE: none` to make the hooks warn only,
matching an empty `hygiene-enforce` in CI. An empty value would mean `all`.

A hook is a static check of the changed files that takes about 5 s or less. These checks stay in CI only, because they need a full build, the network or a secret:

- clippy over the workspace.
- tsc over the project.
- Pyright.
- The golangci-lint linters.
- lychee.

A warm `prek run --all-files` over a small repository takes about one second.

Some hooks fix the files they check: whitespace, end of file, ruff, biome, shfmt and golangci-lint fmt. The Rust hook only checks, because cargo fmt formats whole crates and would rewrite files outside the commit. Run `cargo fmt --all` to fix a failure. In CI, a rewrite fails the job, as it does in a local run. typos and markdownlint only report.

gitleaks is a local hook, `gitleaks-staged`, that scans the staged diff. It does nothing in CI, where `secrets-scan.yml` scans the commit range, and warns on a machine without the binary. The repository's `mise.toml` pins the version.

actionlint runs without shellcheck (`-shellcheck=`), because it starts shellcheck once per `run:` block. `shell.yaml` checks the script files.

### Generated files

release-please writes `CHANGELOG.md` and `.release-please-manifest.json`. The package managers write the lock files (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lock`, `uv.lock`, `poetry.lock`, `Cargo.lock` and `go.sum`). The baseline excludes all of them for every hook, with the top-level `exclude` of `base.yaml`. It does not configure each tool to accept the output. Dependency manifests such as `package.json` stay in scope.

CI lint runs prek on a release pull request too. The release pull requests of benchhand-next rc.4 failed lint twice on generated files. `markdownlint-cli2.jsonc` and `presets/typos/typos.toml` ignore the changelog as well, for the CI parts.

### Agreement

`ciwf-presets-drift` checks a repository's config against each fragment that the manifest lists as `verified`:

```json
{"path": ".pre-commit-config.yaml", "mode": "verified", "preset": "prek/base.yaml"},
{"path": ".pre-commit-config.yaml", "mode": "verified", "preset": "prek/shell.yaml"}
```

- Every hook of the fragment is present, under the same repository URL.
- A `rev` is the fragment's or later, so Renovate may move ahead of the baseline. An older tag, a prerelease of the baseline tag, and a branch such as `main` are drift. A commit SHA has no order and passes.
- Only an entry that supplies the hook counts. An older pin of the same repository that supplies other hooks does not fail the check.
- The `rev` of the ciwf hooks equals the manifest's `ciwf` version.
- `default_install_hook_types` lists `commit-msg`, and `default_stages` is the baseline's, so formatters do not run on a push.
- A hook that the fragment gives `stages` has the same `stages` in the repository. The pre-push hook stays on `pre-push`, so it never runs in CI. The top-level `exclude` is compared by what it matches: it skips every generated file above and none of the owned sources. An equivalent pattern passes.
- A hook's own `args`, `exclude` and `files` belong to the repository. Extra hooks pass.

Renovate's `pre-commit` manager bumps each `rev`, except for hadolint and golangci-lint.

Their `lint.yml` pins carry checksums and no Renovate annotation. Bump hook, pin and checksums by hand.

`renovate.json` of this repository groups every other hook with the lint.yml pin it pairs with. `tests/test_prek_presets.py` fails when a pair disagrees. So one pull request moves both.

## Use them

```yaml
repos:
  - repo: https://github.com/sjors-agentic/ci-workflows
    rev: v2.1.0
    hooks:
      - id: ciwf-header
      - id: ciwf-presets-drift
      - id: close-keywords
      - id: no-ai-attribution
```

Install the commit-msg hooks as well as the pre-commit ones:

```bash
prek install --hook-type pre-commit --hook-type commit-msg
```

Keep `rev` equal to the manifest's `ciwf` version. Renovate's `pre-commit` manager bumps it when the repository's Renovate config enables that manager, as the repo-template config does.

A repository without `.config/ciwf/MANIFEST.json` is not on the template and has no managed files:

- `ciwf-presets-drift` passes;
- `ciwf-header` passes, because nothing lists the workflows that may claim the header. A workflow that starts with the header, or
  does not, passes. Once a manifest exists, the header check applies.

## Schemas: CI and hooks

CI validates config files with Sourcemeta `jsonschema` in
[validate-config](../../actions/validate-config/README.md). It stays the check that decides a pull
request. For editors and local runs, add check-jsonschema, which is not a ci-workflows hook:

```yaml
repos:
  - repo: https://github.com/python-jsonschema/check-jsonschema
    rev: 0.40.0
    hooks:
      - id: check-github-workflows
      - id: check-github-actions
      - id: check-dependabot
      - id: check-github-issue-forms
      - id: check-github-issue-config
      - id: check-compose-spec
```

Both tools read SchemaStore schemas, except for Compose. validate-config vendors the SchemaStore
ones under [presets/schemas](../../presets/schemas) at a pinned commit, and check-jsonschema
bundles its own copy. For Compose, validate-config vendors the `compose-spec/compose-go` schema
and `check-compose-spec` bundles the one from `compose-spec/compose-spec`. If the two differ, fix
the file to the CI verdict.

## Errors

| Message | Fix |
| --- | --- |
| `<file> differs from ci-workflows <version>; put the change in <file> or upstream it` | Revert the edit and make it in the named file, or change the preset in ci-workflows. |
| `<file> differs outside its with: values ...` | Only `with:` values of a rendered workflow are parameters. Change the template answers for anything else. |
| `<file> [lints].clippy.<lint> is allow, below the baseline warn` | Raise the lint to the baseline level or above. |
| `<file> [lints].clippy.pedantic has priority 0, above the baseline -1` | Set the group's priority to the baseline value or lower. |
| `<file>: lacks <key> = <value>` | Add the preset key to the verified file. |
| `<file>: <key> is <value>, the shared value is <value>` | Set the shared value. |
| `<file>:1: claims to be managed ...` | Remove the header from a workflow the template did not render. |
