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

[srobroek/repo-template](https://github.com/srobroek/repo-template) owns the copier side. It
copies these files into a repository and writes `.config/ciwf/MANIFEST.json`.

| Preset | Repository path | Mechanism | Doc |
| --- | --- | --- | --- |
| `biome/biome-base.json` | `.config/ciwf/biome-base.json` | extends (`biome.json`) | [biome.md](biome.md) |
| `ruff/ruff.toml` | `.config/ciwf/ruff.toml` | extends (`[tool.ruff]`) | [ruff.md](ruff.md) |
| `gitleaks/gitleaks.toml` | `.config/ciwf/gitleaks.toml` | extends (`.gitleaks.toml`) | [gitleaks.md](gitleaks.md) |
| `markdownlint/markdownlint.yaml` | `.config/ciwf/markdownlint.yaml` | extends (`.markdownlint-cli2.yaml`) | [markdownlint.md](markdownlint.md) |
| `pyright/pyright.json` | `.config/ciwf/pyright.json` | extends (`pyrightconfig.json`) | [pyright.md](pyright.md) |
| `tsconfig/tsconfig.base.json` | `.config/ciwf/tsconfig.base.json` | extends (`tsconfig.json`) | [tsconfig.md](tsconfig.md) |
| `rust/rustfmt.toml` | `rustfmt.toml` | synced, or verified | [rust.md](rust.md) |
| `rust/clippy.toml` | `clippy.toml` | synced, or verified | [rust.md](rust.md) |
| `rust/lints.toml` | `Cargo.toml` `[lints]` | verified | [rust.md](rust.md) |
| `rust/deny.toml.jinja` | `deny.toml` | synced (rendered from answers) | [rust.md](rust.md) |
| `editorconfig/.editorconfig` | `.editorconfig` | synced | [editorconfig.md](editorconfig.md) |
| `golangci/golangci.yml` | `.golangci.yml` | synced | [golangci.md](golangci.md) |
| `mypy/mypy.ini` | `mypy.ini` | synced | [mypy.md](mypy.md) |

The remote prek hooks that check these files are in [hooks.md](hooks.md).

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
| `rendered` | `sha256` must match. A workflow can record `shape` instead. `shape` is the sha256 of the parsed YAML with every `with:` mapping emptied. A changed `with:` value passes. A change to job logic fails. |
| `verified` | The file must hold every key of `preset`. |
| `local` | The repository owns the file. Nothing is checked. |

An entry can name `override`, the repository file that takes a change to it. The drift error
names that file.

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

- the clean fixture must pass;
- the bad fixture must fail, and the output must name a rule that only the preset enables.

If the consumer config does not load the preset, the bad fixture passes and the self-test fails.
Run it locally:

```bash
mise install -C fixtures/presets
eval "$(mise -C fixtures/presets env -s bash)"
git commit   # the hook cases install the hooks from HEAD
just presets            # every case
just presets ruff deny  # some cases
```

`fixtures/presets/mise.toml` pins the tools. The script pins the tools that run through `npx`
and `uvx`:

- markdownlint-cli2 and TypeScript (`npx`);
- pyright and mypy (`uvx`).
