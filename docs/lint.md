# lint.yml

1. prek runs the repository's hooks: on `pull_request` from the base to `HEAD`, otherwise on
   all files. It is skipped with a notice when `root` has no `.pre-commit-config.yaml`.
2. When `recipe` is set and `just --summary` lists it, `just <recipe>` replaces the built-in
   checks.
3. Otherwise the built-in checks run for each resolved language:
   - rust: `cargo fmt --check` and `clippy -D warnings` per workspace root;
   - js: `biome ci .` (Biome 2.6.10 lint and format check), then a frozen install without
     scripts and `tsc --noEmit` per `tsconfig.json`. Biome reads the repository's `biome.json`
     when one exists, and its defaults (tab indentation) otherwise. tsc stays the type check;
   - python: `ruff check`, `ruff format --check`, and pyright when it is configured;
   - go: `go vet` and `golangci-lint`.

## Parts

`parts` selects what runs. It is a JSON array of `prek`, `lang`, `typecheck` and `config`. The
default is an empty string, which means `["prek","lang"]`. Those are the v1 checks above. `typecheck` and `config`
are new checks, so they are opt-in until the next major release (see [README.md](README.md)).
Both run this repository's scripts and composites from a checkout of ci-workflows at
`job.workflow_sha`, the commit the caller pinned. The checkout sits in `.ci-workflows/` and is
listed in `.git/info/exclude`.

- `typecheck` runs one step per language, named `typecheck / <language>`, and takes tsc, pyright
  and go vet out of `lang`:
  - ts: the `typecheck` script when `package.json` defines it. Otherwise `tsc -b` when
    `tsconfig.json` has `references`, else `tsc --noEmit -p tsconfig.json`, plus `vue-tsc
    --noEmit` for `.vue` files and `astro check` beside an `astro.config.*`. The framework
    checkers also run beside a `typecheck` script that does not call them. A `typecheck` script
    of `tsc --noEmit` on a config with `"files": []` and `references` fails, with or without
    `-p`, because it checks nothing. A lockfile directory without `node_modules` gets a frozen
    install first;
  - python: `uv sync --locked` (with `--all-packages` in a uv workspace), then pyright when
    `pyrightconfig.json` or `[tool.pyright]` exists, and mypy when `[tool.mypy]`, `mypy.ini`,
    `.mypy.ini` or a `setup.cfg` `[mypy]` section exists. A checker in `uv.lock` runs from the
    lock (`uv run --locked pyright`). Otherwise the pinned version runs (`PYRIGHT_VERSION`,
    `MYPY_VERSION`). mypy gets `.` unless its config names `files`;
  - rust: `cargo check --workspace --all-targets --locked` per workspace. With `typecheck` or
    `config` in `parts`, a Cargo target guard step runs before the Rust cache restore and before
    clippy. It applies setup-ci's check to every Cargo build root under `root`. A target directory
    outside the workspace makes the verdict `error`. No repository command runs after that: no
    prek hook, no recipe, no lang or typecheck check, and no Rust cache step. The `results` output
    holds one `cargo-target-dir` entry. When the `lang` part ran clippy, the language is `covered` instead, because clippy
    type-checks every target;
  - go: `go build ./...` then `go vet ./...` per module, or `go build work` and `go vet work` in a
    `go.work` root;
  - shell: `bash -n`, `sh -n` or `zsh -n`, chosen by the shebang or the `.sh`, `.bash` or `.zsh`
    extension;
  - terraform: `init -backend=false` then `validate` per directory, with `terraform` or `tofu`.

  A language with no configured checker is `not-run`, which never counts as a pass. With
  `typecheck-required: true` it fails. `results.typecheck` holds `{"status", "languages":
  {<language>: {"status", "reason", "checks"}}}`.
- `config` runs [actions/validate-config](../actions/validate-config/README.md) on `root`. The
  `config` input passes its options as JSON, for example
  `'{"extra": [{"glob": "deploy/*.yml", "schema": "schemas/deploy.json"}], "taplo": false}'`.
  `results.config` holds `{"status", "checks"}`.

With either part on, the verdict covers every part, and the job fails at the end when `enforce`
is true.

`typecheck-job: true` runs the typecheck part in a second leg of the lint job, in parallel. Use it
when `tsc -b` takes most of the lint time, as in a large TypeScript monorepo. The legs are named
`lint (lint)` and `lint (typecheck)`. Rust stays `covered` by the lint leg's clippy, unless a
`recipe` replaces the built-in checks. Each leg fails on its own result when `enforce` is true. A
`verdict` job merges the two legs into the `verdict` and `results` outputs. Without
`typecheck-job`, the job keeps its v1 name, `lint`.

With `toolchain: auto`, a `mise.toml` under `root` installs the tools through mise. Otherwise
the tools come from pinned and checksummed installs.

Biome replaces ESLint and Prettier for JavaScript and TypeScript. It is installed whatever the
toolchain, from a release binary checked against a sha256.

This is the job to route to the pool with [select-runner.yml](select-runner.md).

uv, prek, the JS package store, Go, Rust (rust-cache and sccache) and mise are cached, and saved on
trusted runs only ([caching.md](caching.md)). Biome skips git-ignored files, so a `target/` that
rust-cache restores under `root` is not linted.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `languages` | string | `auto` | auto, or a JSON array to force ("rust"), exclude ("!go") or detect ("auto"). Names: rust, python, js, go. Others are ignored with a notice. |
| `recipe` | string | `""` | A just recipe that replaces the built-in checks when the justfile lists it. Empty means built-ins. |
| `toolchain` | string | `auto` | auto: mise when mise.toml exists under root, else builtin. mise: jdx/mise-action. builtin: the installs listed above. |
| `install-args` | string | `""` | Passed to mise-action install_args (for example the lint tool set only). Empty installs everything in mise.toml. |
| `root` | string | `.` | Directory to lint, relative to the repository root. |
| `enforce` | boolean | `true` | false reports the verdict but never fails the job. |
| `runs-on` | string | `ubuntu-latest` | Runner label, or JSON (a select-runner output). This is the job the pool selector routes. |
| `timeout-minutes` | number | `20` | Job timeout. |
| `cache` | boolean | `true` | Restore the dependency and tool caches. Only trusted runs save them (docs/caching.md). false disables every GitHub cache. |
| `parts` | string | `""` | JSON array of prek, lang, typecheck and config. Empty means v1: ["prek","lang"]. |
| `typecheck-required` | boolean | `false` | Fail when a detected language has no configured type checker (not run). false reports it as not run. |
| `typecheck-job` | boolean | `false` | true runs the typecheck part in a parallel leg, lint (typecheck). The verdict and results outputs cover both legs. |
| `clippy-features` | string | `""` | Cargo features for the built-in clippy: empty (the default features, as before), 'all' for --all-features, or a comma-separated list for --features. Ignored when a listed recipe replaces the built-ins. |
| `config` | string | `{}` | JSON object of actions/validate-config inputs for the config part: extra, exclude, yamllint-config, and the yamllint, schemastore, taplo and cargo-target-dir switches. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass, fail, error or empty, over every part that ran. |
| `languages` | The resolved languages, as a JSON array. |
| `results` | JSON: check -> {"status": pass\|fail\|error, "cwd", "rc"}. With the typecheck or config part, also "typecheck" ({"status", "languages"}) and "config" ({"status", "checks"}). |
| `cache` | JSON: {"enabled", "save", "pool", "caches": {name: hit\|partial\|miss\|off}} (docs/caching.md). |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
