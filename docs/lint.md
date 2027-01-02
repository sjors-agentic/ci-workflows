# lint.yml

1. prek runs the repository's hooks: on `pull_request` from the base to `HEAD`, otherwise on
   all files. It is skipped with a notice when `root` has no `.pre-commit-config.yaml`.
   `skip-hooks` names hook ids prek skips (it sets `SKIP`, as pre-commit reads it), for a hook that
   another job runs or that cannot run on the runner: `skip-hooks: cargo-deny, lychee`.
2. When `task` is set and `task --list-all --json` lists it, `task <name>` replaces the built-in
   checks. When it does not (the listing failed, for example a remote include that could not be
   fetched, or the Taskfile lacks the task), a notice says so and the built-in checks run.
   With `task-required: true` that case is an error instead: an error annotation names the
   cause, no built-in check and no other repository command runs (the typecheck, config and tool
   parts are skipped too), and `results` holds one `task-required` entry with status `error`. The verdict is `error`, so the job fails when
   `enforce` is true. On a release PR the `cargo-lock` check has run by then; its result is not
   counted and no further checks run.
   Set `task-required: true` in every caller whose Taskfile has remote includes
   ([taskfiles.md](taskfiles.md)).
   The task runs in the `lang` part, so `task-required: true` with `parts` that omit `lang` fails
   in the first step, before any setup and whatever `enforce` says: nothing would run the task.
3. Otherwise the built-in checks run for each resolved language:
   - rust: `cargo fmt --check` and `clippy -D warnings` per workspace root;
   - js: `biome ci .` (Biome 2.6.10 lint and format check), then a frozen install without
     scripts and `tsc --noEmit` per `tsconfig.json`. Biome reads the repository's `biome.json`
     when one exists, and its defaults (tab indentation) otherwise. tsc stays the type check;
   - python: `ruff check`, `ruff format --check`, and pyright when it is configured;
   - go: `go vet` and `golangci-lint`.

On a release-please PR from this repository (a `pull_request` run with head branch
`release-please--*`, not a fork) where Rust is selected, `cargo metadata --locked` runs in `root`,
with or without a `task`, in a step of its own before any step loads a Taskfile. Its result is
`cargo-lock` in the verdict, so `enforce` applies
([release-please.md](release-please.md#cargo-workspaces)). When a required task is missing (step 2),
that result is not counted and no further checks run.

Known limitation: with the mise toolchain, the mise install step runs before the lock check. It
reads and trusts the repository's mise config, which can run repository code and set `PATH` and
environment variables for later steps. Such a config can rewrite `Cargo.lock` or replace `cargo`,
so that a stale lock passes. Every other lint check has the same exposure.

## Parts

`parts` selects what runs. It is a JSON array of `prek`, `lang`, `typecheck`, `config` and the
tool parts `shell`, `spell`, `docker`, `patterns`, `imports`, `markdown` and `links`. The default is
an empty string, which means `["prek","lang"]`. Those are the v1 checks above. Every other part is
a new check, so it is opt-in until the next major release (see [README.md](README.md)). They all run
this repository's scripts and composites from a checkout of ci-workflows at `job.workflow_sha`, the
commit the caller pinned. The checkout sits in `.ci-workflows/` and is listed in `.git/info/exclude`.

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
    prek hook, no task, no lang or typecheck check, and no Rust cache step. The `results` output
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

With any part beyond `prek` and `lang` on, the verdict covers every part, and the job fails at the end
when `enforce` is true.

### Tool parts

Each tool part wraps one standard tool and runs as one step named after it. The tool is installed
only when its part is selected. Each part records `results.<part>` as `{"status", "reason",
"checks"}`. The status is `pass`, `fail`, `error` (the tool could not start) or `not-run` (nothing to
check). `not-run` never counts as a pass. A run of only `not-run`
parts has the verdict `empty`. The release PR's `cargo-lock` check counts independently of `parts`:
with a current lock, such a run is `pass`, not `empty`.

| Part | Tool | Checks | Configuration it reads |
|---|---|---|---|
| `shell` | shellcheck, `shfmt -d` | `*.sh`, `*.bash` and files with a `sh`, `bash`, `dash` or `ksh` shebang | `.shellcheckrc`, `.editorconfig` |
| `spell` | typos | every file under `root`, hidden directories included | the shared base, then the repository's `typos.toml`, `_typos.toml`, `.typos.toml` or `pyproject.toml` |
| `docker` | hadolint | each `Dockerfile*`, `Containerfile*` and `*.Dockerfile` | `.hadolint.yaml` |
| `patterns` | ast-grep scan | the repository's rules; `not-run` without `sgconfig.yml` | `sgconfig.yml` |
| `imports` | import-linter | Python import contracts; `not-run` without `.importlinter` or `[tool.importlinter]` in `pyproject.toml` (a `setup.cfg` section alone does not select it) | that file |
| `markdown` | markdownlint-cli2 | every tracked `*.md` and `*.markdown` | the repository's markdownlint-cli2 config |
| `links` | lychee | every tracked Markdown and HTML file | the shared base, then `lychee.toml` |

`parts-config` is a JSON object of options per part. An unknown part, option or value fails each tool-part step:

```yaml
parts: '["prek","lang","shell","spell","links"]'
parts-config: '{"shell": {"shfmt-args": "-i 2 -ci"}, "links": {"online": "schedule"}, "docker": {"failure-threshold": "warning"}}'
```

| Option | Values | Effect |
|---|---|---|
| `shell.shfmt-args` | a string | Flags for `shfmt -d`. Without style flags, shfmt reads `.editorconfig`. |
| `docker.failure-threshold` | `error`, `warning`, `info`, `style`, `ignore`, `none` | Overrides the threshold in `.hadolint.yaml`. |
| `links.online` | `schedule` (default), `never` | `never` keeps the part offline on every event. |

Notes per part:

- `shell` passes shellcheck and shfmt the same files. It skips symlinks, so a link can't send
  the job outside the checkout. Workflow `run:` blocks stay with actionlint.
- `spell` runs `typos --hidden --config <ci-workflows>/presets/typos/typos.toml`. typos merges that
  file with the repository's own config ([typos.md](presets/typos.md)).
- `docker` runs hadolint once over every Dockerfile. On a `schedule` run it runs again with
  `-f sarif`, which never fails, and saves the result as the `sarif-lint` artifact. The workflow
  output `sarif` is `true` only when that run passed and the artifact upload succeeded. Then
  `sarif-upload.yml` uploads the file. Paths in it are relative to the repository root, also when
  `root` is a subdirectory. A workflow run can hold one artifact of that name, so call the docker part once per run.
- `patterns` runs `ast-grep scan --format github` through `uvx` at a pinned version. Only rules with
  `severity: error` fail. A rule directory that does not exist is an error in ast-grep itself.
- `imports` runs `lint-imports` inside the project's environment, because it must import the
  package: `uv run --locked` with `uv.lock`, plain `uv run` without one. It always adds the pinned
  import-linter with `--with`, because a lock entry can sit in an optional group that `uv run` does
  not install.
- `markdown` runs `npx markdownlint-cli2@<pinned>` on the tracked files, so the repository's
  `ignores` and rule settings apply. It needs Node 22 and later. On the built-in toolchain, the job
  installs Node 24 when the runner has no Node 22 or later.
- `links` runs `lychee --config <ci-workflows>/presets/lychee/lychee.toml`, then `--config
  lychee.toml` if `root` contains one. It is offline (`--offline`: file links and nothing else) on every
  event except `schedule` and `workflow_dispatch`. Those run fully online with `--cache`, restore
  `.lycheecache` and save it on trusted runs only ([caching.md](caching.md)). Links such as
  `/docs/a.md` resolve against `root`.

No part writes to the repository or needs a secret. hadolint and lychee are release binaries.
Each is checked against a sha256 and installed under `$RUNNER_TEMP`. `taiki-e/install-action`
installs shellcheck, shfmt and typos. It checks them too. `uvx`, `uv run` and `npx` run ast-grep,
import-linter and markdownlint-cli2 at exact versions.

`typecheck-job: true` runs the typecheck part in a second leg of the lint job, in parallel. Use it
when `tsc -b` takes most of the lint time, as in a large TypeScript monorepo. The legs are named
`lint (lint)` and `lint (typecheck)`. Rust stays `covered` by the lint leg's clippy, unless a
`task` replaces the built-in checks. Each leg fails on its own result when `enforce` is true. A
`verdict` job merges the two legs into the `verdict` and `results` outputs. Without
`typecheck-job`, the job keeps its v1 name, `lint`.

With `toolchain: auto`, a `mise.toml` under `root` installs the tools through mise. Otherwise
the tools come from pinned and checksummed installs.

Biome replaces ESLint and Prettier for JavaScript and TypeScript. It is installed whatever the
toolchain, from a release binary checked against a sha256.

uv, prek, the JS package store, Go, Rust (rust-cache and sccache) and mise are cached, and saved on
trusted runs only ([caching.md](caching.md)). Biome skips git-ignored files, so a `target/` that
rust-cache restores under `root` is not linted.

## Hygiene

`hygiene` (v3.6.0) runs the [hygiene checks](hygiene.md) after the lint task, in the same job: dead
code, unused dependencies, duplication and cognitive complexity, through `actions/hygiene`. It adds no
job and no check name. Empty (the default) runs none:

```yaml
with:
  hygiene: all              # or e.g. "vulture complexity"
  hygiene-enforce: ""       # warn only (the default); name checks, or `all`, to fail the job
```

- **Warn mode** (`hygiene-enforce` empty): each finding is a warning annotation and a row in the job
  summary, and the job passes. A tool that cannot run is a warning too. GitHub shows at most 10
  annotations per level from the step. The summary lists every finding.
- **Enforce mode:** a finding of a named check, or that check's tool failing, fails the job. `jscpd`
  never fails. `enforce: false` (the lint verdict's own switch) makes the hygiene steps report only as well.
- **Rules per event:** always hygiene.yml's `policy: ratchet` ([Policies](hygiene.md#policies)): a pull
  request and the merge queue fail only on what their base does not have.
  Push, schedule and release PRs judge everything, with complexity against
  `.ciwf/complexity-baseline.json` ([Event rules](hygiene.md#event-rules)). A merge group with
  `hygiene` set checks out full history to reach its base.
- **Where:** the lint leg only, never the `typecheck-job` leg. Skipped after a Taskfile error, and when
  the Cargo target guard has blocked the run (deptry's `uv sync` runs repository code). The
  `hygiene-verdict` and `hygiene-results` outputs carry the result. knip, deptry and deadcode skip a
  fork's pull request, as in hygiene.yml.
- **Tuning:** `hygiene-mode` (`auto`, `pr` or `full`), `hygiene-vulture-paths`, `hygiene-vulture-whitelist`, `hygiene-jscpd-min-tokens`,
  `hygiene-complexity-limit` (default 15), `hygiene-node-version` and `hygiene-go-version` pass
  through to the action. `hygiene-exclude-paths` (empty by default) passes through as `exclude-paths`: frozen,
  generated, vendored and reference trees are excluded by path, not baselined
  ([Excluding paths](hygiene.md#excluding-paths)). Node and Go default to the ones the lint job already set up.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `languages` | string | `auto` | auto, or a JSON array to force ("rust"), exclude ("!go") or detect ("auto"). Names: rust, python, js, go. Others are ignored with a notice. |
| `task` | string | `""` | A task that replaces the built-in checks when the Taskfile lists it. Empty means built-ins. |
| `task-required` | boolean | `false` | When true and task is set, a Taskfile that cannot be listed (a remote include that failed to fetch) or that lacks the task is an error with an annotation naming the cause, not a fall back to the built-in checks. Set it in every caller with remote includes. The task runs in the lang part, so parts must include lang or the job fails at once. No built-in check or other repository command runs after the error (no typecheck, config or tool part); the verdict is error, and the job fails when enforce is true. |
| `toolchain` | string | `auto` | auto: mise when mise.toml exists under root, else builtin. mise: jdx/mise-action. builtin: the installs listed above. |
| `install-args` | string | `""` | Passed to mise-action install_args (for example the lint tool set only). Empty installs everything in mise.toml. |
| `root` | string | `.` | Directory to lint, relative to the repository root. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `enforce` | boolean | `true` | false reports the verdict but never fails the job. |
| `skip-hooks` | string | `""` | prek hook ids to skip, separated by commas or spaces (prek reads them as SKIP). For a hook that another job of the caller runs, or that cannot run on the CI runner. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `20` | Job timeout. |
| `cache` | boolean | `true` | Restore the dependency and tool caches. Only trusted runs save them (docs/caching.md). false disables every GitHub cache. |
| `parts` | string | `""` | JSON array of prek, lang, typecheck, config, shell, spell, docker, patterns, imports, markdown and links. Empty means v1: ["prek","lang"]. |
| `parts-config` | string | `{}` | JSON object of options per tool part, for example {"shell":{"shfmt-args":"-i 2 -ci"},"docker":{"failure-threshold":"warning"}}. An unknown part or option fails the step. |
| `typecheck-required` | boolean | `false` | Fail when a detected language has no configured type checker (not run). false reports it as not run. |
| `typecheck-job` | boolean | `false` | true runs the typecheck part in a parallel leg, lint (typecheck). The verdict and results outputs cover both legs. |
| `clippy-features` | string | `""` | Cargo features for the built-in clippy: empty (the default features, as before), 'all' for --all-features, or a comma-separated list for --features. Ignored when a listed task replaces the built-ins. |
| `config` | string | `{}` | JSON object of actions/validate-config inputs for the config part: extra, exclude, yamllint-config, and the yamllint, schemastore, taplo and cargo-target-dir switches. |
| `hygiene` | string | `""` | Dead-code and complexity checks (actions/hygiene, docs/hygiene.md) to run after the lint task, in this job: space or comma separated shear, vulture, deptry, knip, deadcode, jscpd, complexity, or `all`. Empty (the default) runs none. |
| `hygiene-enforce` | string | `""` | The hygiene checks whose findings fail the job, or `all`. Empty (the default) or `none` only warns: findings are warning annotations and a job-summary table, and the job passes. |
| `hygiene-mode` | string | `auto` | auto: the diff rules on pull_request and merge_group (not a release PR), the full rules on every other event. pr or full forces one (docs/hygiene.md#event-rules). |
| `hygiene-exclude-paths` | string | `""` | Newline-separated fnmatch globs (repository-relative, `*` crosses `/`) whose findings are dropped. |
| `hygiene-vulture-paths` | string | `src` | Space separated paths, relative to each pyproject.toml directory, that vulture scans. |
| `hygiene-vulture-whitelist` | string | `""` | Optional vulture whitelist file, relative to `root`. A name used there counts as used. |
| `hygiene-jscpd-min-tokens` | number | `50` | Smallest duplicated block jscpd reports. |
| `hygiene-complexity-limit` | number | `15` | Cognitive complexity above which a function is over the limit. |
| `hygiene-node-version` | string | `""` | Node to set up for knip and jscpd. Empty uses the Node this job already has. |
| `hygiene-go-version` | string | `""` | Go to set up for deadcode and gocognit. Empty uses the Go this job already has. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass, fail, error or empty, over every part that ran. |
| `languages` | The resolved languages, as a JSON array. |
| `results` | JSON: check -> {"status": pass\|fail\|error, "cwd", "rc"}. With the typecheck or config part, also "typecheck" ({"status", "languages"}) and "config" ({"status", "checks"}). Each tool part adds <part> ({"status": pass\|fail\|error\|not-run, "reason", "checks"}). |
| `cache` | JSON: {"enabled", "save", "pool", "caches": {name: hit\|partial\|miss\|off}} (docs/caching.md). |
| `sarif` | 'true' when the docker part saved hadolint SARIF in the `sarif-lint` artifact (schedule runs). A caller uploads it only then. |
| `hygiene-verdict` | The hygiene checks' verdict, pass, fail, error or empty. Empty when `hygiene` is empty. |
| `hygiene-results` | The hygiene checks, JSON: check -> {"status": ran\|empty\|skipped\|error, "count", "ids", "reason", "report_only"}. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
