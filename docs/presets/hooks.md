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

A repository without `.config/ciwf/MANIFEST.json` has no managed files:

- `ciwf-presets-drift` passes;
- `ciwf-header` fails any workflow that starts with the header.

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
