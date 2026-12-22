# Shared config presets

`presets/` holds one central copy of each tool configuration that repositories share. A
repository takes a preset in one of these ways:

- **extends:** the template copies the preset to `.config/ciwf/`, and the repository's own
  config extends it with the tool's native `extends`. Repository settings go in the repository's
  own config.
- **synced:** the tool cannot extend, so the template copies the whole file to the repository
  root.
- **verified:** the repository owns the file, and the `ciwf-presets-drift` hook checks that it
  holds the preset's keys.
- **copy:** the tool reads one config and merges nothing, so the template copies the preset once.
  The repository edits its copy, and the manifest records it as `local`.
- **template:** the preset is a Jinja or JSONC file that names the repository's own packages or
  paths. The template renders it once, and the repository owns the result.

[srobroek/repo-template](https://github.com/srobroek/repo-template) owns the copier side. It
copies these files into a repository and writes `.config/ciwf/MANIFEST.json`.

| Preset | Repository path | Mechanism | Doc |
| --- | --- | --- | --- |
| `biome/biome-base.json` | `.config/ciwf/biome-base.json` | extends (`biome.json`) | [biome.md](biome.md) |
| `ruff/ruff.toml` | `.config/ciwf/ruff.toml` | extends (`[tool.ruff]`) | [ruff.md](ruff.md) |
| `gitleaks/gitleaks.toml` | `.config/ciwf/gitleaks.toml` | extends (`.gitleaks.toml`) | [gitleaks.md](gitleaks.md) |
| `nextest/nextest.toml` | `.config/ciwf/nextest.toml` | extends (nextest tool config) | [nextest.md](nextest.md) |
| `vitest/vitest.junit.ts` | `.config/ciwf/vitest.junit.ts` | extends (`mergeConfig`) | [vitest.md](vitest.md) |
| `markdownlint/markdownlint.yaml` | `.config/ciwf/markdownlint.yaml` | extends (`.markdownlint-cli2.yaml`) | [markdownlint.md](markdownlint.md) |
| `pyright/pyright.json` | `.config/ciwf/pyright.json` | extends (`pyrightconfig.json`) | [pyright.md](pyright.md) |
| `tsconfig/tsconfig.base.json` | `.config/ciwf/tsconfig.base.json` | extends (`tsconfig.json`) | [tsconfig.md](tsconfig.md) |
| `rust/rustfmt.toml` | `rustfmt.toml` | synced, or verified | [rust.md](rust.md) |
| `rust/clippy.toml` | `clippy.toml` | synced, or verified | [rust.md](rust.md) |
| `rust/lints.toml` | `Cargo.toml` `[lints]` | verified | [rust.md](rust.md) |
| `rust/deny.toml.jinja` | `deny.toml` | synced (rendered from answers) | [rust.md](rust.md) |
| `editorconfig/.editorconfig` | `.editorconfig` | synced | [editorconfig.md](editorconfig.md) |
| `ruff/ruff-hygiene.toml` | `.config/ciwf/ruff-hygiene.toml` | extends (`[tool.ruff]`), opt-in | [ruff.md](ruff.md#hygiene-rules-opt-in) |
| `ruff/ruff-hygiene-report.toml` | `.config/ciwf/ruff-hygiene-report.toml` | standalone config (`ruff check --config`), opt-in | [ruff.md](ruff.md#hygiene-rules-opt-in) |
| `jscpd/.jscpd.json` | `.jscpd.json` | synced, opt-in | [jscpd.md](jscpd.md) |
| `golangci/golangci.yml` | `.golangci.yml` | synced | [golangci.md](golangci.md) |
| `mypy/mypy.ini` | `mypy.ini` | synced | [mypy.md](mypy.md) |
| `shellcheck/shellcheckrc` | `.shellcheckrc` | synced | [shellcheck.md](shellcheck.md) |
| `lychee/lychee.toml` | `.config/ciwf/lychee.toml` + `lychee.toml` | extends (repeated `--config`) | [lychee.md](lychee.md) |
| `typos/typos.toml` | `.config/ciwf/typos.toml` + `_typos.toml` | extends (`--config`) | [typos.md](typos.md) |
| `ast-grep/sgconfig.yml` | `sgconfig.yml` | copy | [ast-grep.md](ast-grep.md) |
| `ast-grep/rules/*.yml`, `ast-grep/tests/*.yml` | `.config/ciwf/ast-grep/rules/`, `.config/ciwf/ast-grep/tests/` | extends (`ruleDirs`) | [ast-grep.md](ast-grep.md) |
| `hadolint/hadolint.yaml` | `.hadolint.yaml` | copy | [hadolint.md](hadolint.md) |
| `templates/importlinter.jinja` | `.importlinter` | template (variable `package_name`) | [Templates](#templates) |
| `templates/markdownlint-cli2.jsonc` | `.markdownlint-cli2.jsonc` | template | [Templates](#templates) |
| `zizmor/zizmor.yml` | `.github/zizmor.yml` | verified | [zizmor.md](zizmor.md) |
| `prek/*.yaml` | `.pre-commit-config.yaml` | verified (hooks and revs) | [hooks.md](hooks.md#baseline) |
| `prek/markdownlint-cli2.jsonc` | `.markdownlint-cli2.jsonc` | copy | [hooks.md](hooks.md#baseline) |

The remote prek hooks that check these files are in [hooks.md](hooks.md).

## Templates

A template names things only the repository knows. The template cannot sync or verify it.

- `templates/importlinter.jinja` renders `.importlinter` from one variable, `package_name`, the
  top-level Python package. It holds a commented `layers` contract to edit. The `imports` part of
  [lint.yml](../lint.md#tool-parts) runs the contracts.
- `templates/markdownlint-cli2.jsonc` is the repository's `.markdownlint-cli2.jsonc`. It extends
  `.config/ciwf/markdownlint.yaml` ([markdownlint.md](markdownlint.md)) and ignores `CHANGELOG.md`
  and `node_modules/`. The `markdown` part runs markdownlint-cli2 with this config.

## Manifest

`.config/ciwf/MANIFEST.json` lists each file the template wrote and how it is checked:

```json
{
  "ciwf": "v2.1.0",
  "files": [
    {"path": ".editorconfig", "mode": "synced", "sha256": "<hex>"},
    {"path": ".github/workflows/ci.yml", "mode": "rendered", "shape": "<hex>"},
    {"path": "Cargo.toml", "mode": "verified", "preset": "rust/lints.toml"},
    {"path": "rustfmt.toml", "mode": "local"}
  ]
}
```

| Mode | Check |
| --- | --- |
| `synced` | `sha256` of the file must match. |
| `rendered` | `sha256` must match. A workflow can record `shape` instead. `shape` is the sha256 of the parsed YAML without the `jobs.<id>.with` and `jobs.<id>.steps[*].with` inputs. A changed input passes. A change to job logic fails. A plain scalar counts by its exact text, so `on` and `yes` differ, and `false` and `"false"` differ. |
| `verified` | The file must hold every key of `preset` with the preset's value, and every item of a preset list. Extra keys and items pass. TOML, JSON, YAML and `.editorconfig` presets can be verified. |
| `local` | The repository owns the file. Nothing is checked. |

An entry can name `override`, the repository file that takes a change to it. The drift error
names that file. Every `path` must stay inside the repository, and every `preset` inside
`presets/`. The hooks reject a manifest that breaks this rule.

The template writes the manifest with `ciwf-hook manifest`, which the hooks install:

```bash
ciwf-hook manifest --version v2.1.0 \
  --synced .editorconfig .config/ciwf/ruff.toml \
  --rendered .github/workflows/ci.yml \
  --verified Cargo.toml=rust/lints.toml clippy.toml=rust/clippy.toml \
  --local rustfmt.toml
```

## Versions

Presets share the ci-workflows version tags. A repository on ci-workflows 2.1.0 has
`"ciwf": "v2.1.0"` in its manifest and `rev: v2.1.0` for the prek hooks. A preset change is a
minor release when it adds a rule at `warn` or a new preset. It is a major release when it
raises a rule to `error`, or removes or renames a preset file or a `.config/ciwf/` path.

## Self-test

`self-test-presets.yml` runs `scripts/preset_selftest.py`. For each case, the script does these steps:

1. It copies the consumer fixtures `fixtures/presets/<case>/clean/` and `bad/` to temporary repositories.
2. It puts the preset where the template puts it.
3. It runs the tool as a consumer runs it.

The results must be:

- the clean fixture passes;
- the bad fixture fails, and the output names the expected rule.

Each case also runs controls: the same fixture with the preset replaced by a neutral base, or
removed. A control must flip the result:

- For a preset that adds a rule, the bad fixture passes without the preset.
- For a preset that relaxes a default, the clean fixture fails without the preset.

A consumer config that stops loading the preset therefore fails the self-test.
Run it locally:

```bash
mise install -C fixtures/presets
eval "$(mise -C fixtures/presets env -s bash)"
git commit   # the hook cases install the hooks from HEAD
task presets               # every case
task presets -- ruff deny  # some cases
```

`fixtures/presets/mise.toml` pins the tools. The script pins the tools that run through `npx`
and `uvx`:

- markdownlint-cli2 and TypeScript (`npx`);
- pyright and mypy (`uvx`).
