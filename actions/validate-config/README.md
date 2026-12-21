# actions/validate-config

Lints YAML and validates config files against their schemas. It also checks that no workflow
points `CARGO_TARGET_DIR` outside the workspace.

```yaml
steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with: {persist-credentials: false}
  - uses: sjors-agentic/ci-workflows/actions/validate-config@<40-hex> # vX.Y.Z
    with:
      extra: '[{"glob": "deploy/*.yml", "schema": "schemas/deploy.json"}]'
```

`lint.yml` runs the same action as its `config` part (`parts: '["config"]'`). The job needs
`permissions: contents: read`. The action takes no secrets.

## Sub-checks

Each sub-check has an input of the same name that turns it off.

| Sub-check | Files | Tool |
|---|---|---|
| `yamllint` | every `*.yml` and `*.yaml` under `root` | yamllint 1.38.0, with the root's `.yamllint`, `.yamllint.yml` or `.yamllint.yaml`, else [presets/yamllint/yamllint.yml](../../presets/yamllint/yamllint.yml) |
| `schemastore` | the catalog's YAML and JSON globs, and `Cargo.toml` | Sourcemeta `jsonschema validate` 17.3.3 |
| `taplo` | the catalog's TOML globs | `taplo lint --schema` 0.10.0 |
| `cargo-target-dir` | `.github/workflows/*.y*ml` and `action.y*ml` | the `env:` of the workflow, each job and each step |

- A file that a glob maps and that fails to parse fails its sub-check. It is never skipped.
- Sourcemeta reads YAML 1.2: an `on:` key stays the string `on`, and `yes` and `no` stay
  strings. Each document of a multi-document file is validated on its own.
- yamllint errors fail the check. Its warnings, such as a `truthy` value, are annotations only.
- `cargo-target-dir` accepts a relative path inside the workspace, or one under
  `${{ github.workspace }}` or `$GITHUB_WORKSPACE`. An absolute path, `~`, another variable or a
  path that leaves the workspace fails.

actionlint and the action-pin check stay in `security.yml`, and zizmor in `supply-chain.yml`.
This action does not validate Renovate config.

## Catalog

[presets/schemas/catalog.json](../../presets/schemas/catalog.json) maps globs, relative to
`root`, to schemas vendored under `presets/schemas/`. `scripts/vendor_schemas.py` pins each
schema to a commit or tag and checks its sha256. The vendored files are never edited.

| Files | Schema |
|---|---|
| `.github/workflows/*.{yml,yaml}` | SchemaStore `github-workflow.json` |
| `**/action.{yml,yaml}` | SchemaStore `github-action.json` |
| `.github/ISSUE_TEMPLATE/*.{yml,yaml}`, except `config.*` | SchemaStore `github-issue-forms.json` |
| `.github/ISSUE_TEMPLATE/config.{yml,yaml}` | SchemaStore `github-issue-config.json` |
| `.github/dependabot.{yml,yaml}` | SchemaStore `dependabot-2.0.json` |
| `compose.yml`, `compose.*.yml`, `docker-compose.yml`, `docker-compose.*.yml`, in any directory and with either extension | compose-go v2.18.0 `compose-spec.json` |
| `.pre-commit-config.{yml,yaml}` | SchemaStore `pre-commit-config.json` |
| `**/.pre-commit-hooks.{yml,yaml}` | SchemaStore `pre-commit-hooks.json` |
| `Cargo.toml`, in any directory | SchemaStore `cargo.json`, with the 5 schemas it references |
| `pyproject.toml`, in any directory | validate-pyproject 0.27 and its bundled schemas |
| `release-please-config.json` | release-please v17.13.1 `config.json` |
| `.yamllint.{yml,yaml}` | SchemaStore `yamllint.json` |
| `mise.toml`, `.mise.toml`, `mise.*.toml`, `.mise.*.toml`, `.config/mise.toml`, `.config/mise/config.toml`, `**/.mise/config.toml` | mise v2026.12.12 `mise.json` |
| `taplo.toml`, `.taplo.toml` | SchemaStore `taplo.json` |
| `gitleaks.toml`, `.gitleaks.toml` | SchemaStore `gitleaks.json` |

`cargo.json` references 5 other SchemaStore schemas by URL, which taplo would fetch over the
network. So the action parses each `Cargo.toml` with Python's `tomllib` and validates the result
with Sourcemeta, which loads the vendored copies with `--resolve`. Those annotations name the
file but no line.

`pyproject.toml` goes to validate-pyproject 0.27 (with its `all` extra), not to Sourcemeta. It
checks `[project]` and `[build-system]` against the PyPA schemas it bundles, offline, plus the
`[tool.setuptools]` and `[tool.distutils]` sections. It does not check other `[tool.*]` sections.
The SchemaStore schema does not work here. It references 37 schemas, and one of them,
`maturin.json`, uses the JSON Schema 2019-09 keyword `$defs` in a JSON Schema 7 schema.
Sourcemeta rejects that schema.

The catalog also leaves out `biome.json`, `tspconfig.yaml`,
`buf.yaml` and `redocly.yaml`, because each tool validates its own config.

## Schemas: CI and hooks

CI validates with Sourcemeta `jsonschema`, and this action stays the check that decides a pull
request. For editors and local runs, use [check-jsonschema](https://github.com/python-jsonschema/check-jsonschema)
as a pre-commit hook. Add the hooks that match the files the repository has:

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

Both tools read SchemaStore schemas, except for Compose. The catalog vendors the SchemaStore ones under
[presets/schemas](../../presets/schemas) at a pinned commit, and check-jsonschema bundles its own
copy. A pinned snapshot can differ from a newer bundle, so a file that passes the hook can still
fail here. For Compose, the catalog vendors the `compose-spec/compose-go` schema and
`check-compose-spec` bundles the one from `compose-spec/compose-spec`. Fix it to the CI verdict. check-jsonschema has no hook for the catalog's other files,
such as `.pre-commit-config.yaml` and `mise.toml`. For a repository's own schema, run
`check-jsonschema --schemafile <path> <files>` from a `local` hook.

## Tools

The action installs its tools with `mise exec`: `aqua:sourcemeta/jsonschema`,
`aqua:tamasfe/taplo` and `uv`, which runs yamllint. It checks that the installed versions match
the pins. When `mise` is not on `PATH`, it runs `jdx/mise-action` first with `install: false`
and `cache: false`. The tools run from `$RUNNER_TEMP`, so the repository's `mise.toml` does not
change their versions. The presets resolve from `$GITHUB_ACTION_PATH/../../presets`. That path
works for a direct composite call and for lint.yml's checkout of this repository.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the action's inputs and outputs; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `root` | string | `.` | Directory to check, relative to the repository root. Globs and exclude are relative to it. |
| `catalog` | string | `""` | Catalog JSON mapping globs to schemas. Empty uses presets/schemas/catalog.json. |
| `extra` | string | `[]` | JSON array of {"glob", "schema"} added to the catalog; schema is a path in the repository. |
| `exclude` | string | `archive/**,**/fixtures/**,**/node_modules/**` | Comma-separated globs, relative to root, that no sub-check reads. |
| `yamllint-config` | string | `auto` | auto: the root's .yamllint, .yamllint.yml or .yamllint.yaml, else presets/yamllint/yamllint.yml. Or a path. |
| `yamllint` | string | `true` | Run yamllint on every YAML file. |
| `schemastore` | string | `true` | Validate the catalog's YAML and JSON files with Sourcemeta jsonschema. |
| `taplo` | string | `true` | Validate the catalog's TOML files with taplo lint. |
| `cargo-target-dir` | string | `true` | Fail a workflow or action env that points CARGO_TARGET_DIR outside the workspace. |
| `enforce` | string | `true` | false reports the verdict but never fails the step. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass, fail, error or empty. |
| `results` | JSON: sub-check -> {"status": pass\|fail\|error\|empty\|off, "files", "failed": [paths]}. |

<!-- interface:end -->
