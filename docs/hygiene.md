# hygiene.yml

Dead code, unused dependencies, duplication and cognitive complexity, in one `check` job. It is
off by default. A repository opts in by calling it, and **no check fails the job until you name it in
`enforce`**. Never list it as a required check in a ruleset. A new auditor turns on by default only
in a major release ([README](README.md) "New strictness").

| Check | Language | What it finds | Runs when | Fails on |
|---|---|---|---|---|
| `shear`: cargo-shear 1.14.1 | `rust` | unused dependencies | a `Cargo.toml`, `Cargo.lock` or `.rs` file changed | an unused dependency, if enforced |
| `vulture` 2.16 | `python` | dead code at 100% confidence, over `src` | a `.py` file changed | a finding, if enforced |
| `deptry` 0.25.1 | `python` | unused, missing and transitive dependencies | `pyproject.toml`, `uv.lock` or a `.py` file changed; needs a `uv.lock` | a finding, if enforced |
| `knip` 6.57.0 | `js` | unused files, exports and dependencies | a JS or TS file, a manifest or a lockfile changed | a finding, if enforced |
| `deadcode` v0.54.0 | `go` | unreachable functions (`-test`) | `mode: full` only | a finding, if enforced |
| `jscpd` 5.4.4 | any | duplicated blocks of 50 tokens or more | a source file changed | never: report-only |
| `lizard` 1.26.2 | any | functions over cognitive complexity 15 | a source file changed | never: report-only |

A check that does not run still appears in `results`, as `skipped` with its reason. The `verdict` is:

- `pass`: every enforced check is clean.
- `fail`: an enforced check has a finding.
- `error`: an enforced check's tool could not run.
- `empty`: nothing ran.

A tool error in a check you did not enforce is a warning annotation and nothing more.

## Call it

On pull requests, report only. This is the whole opt-in:

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
on:
  pull_request:
  merge_group:
permissions: {}
jobs:
  hygiene:
    uses: sjors-agentic/ci-workflows/.github/workflows/hygiene.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
```

Nightly, whole repository, with the Python and Rust gates on and SARIF for code scanning:

```yaml
on:
  schedule:
    - cron: "41 3 * * *"
jobs:
  hygiene:
    uses: sjors-agentic/ci-workflows/.github/workflows/hygiene.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      mode: full
      enforce: shear vulture
      vulture-whitelist: whitelist.py
      sarif: true
```

`mode: auto` (the default) is `pr` on `pull_request` and `merge_group`, and `full` on every other event.
A `pr` run with no diff to take (a push, or a missing merge-group base) is a `full` run, and says so in
`mode-reason`.

## How each check behaves

- **Which directories.** A check runs once in each project that holds its manifest
  (`Cargo.toml`, `pyproject.toml`, `package.json` or `go.mod`). A nested manifest is its own
  project, except that a workspace root covers the members its `members` or `workspaces` globs list.
  A `*` stays inside one path segment. Cargo members that only a path dependency implies are not seen.
  Without a `pyproject.toml`, the root is the Python project.
  `jscpd` and `lizard` run once over `root`, and need only a source file in any language.
- **`pr` mode.** `shear` and `deptry` run in each project that has a changed file. They report every
  finding of that project. `vulture`, `jscpd` and `knip` read the whole repository.
  They then keep the findings in files the PR changed. A `jscpd` clone counts when either side changed.
  Dead code that a PR creates in an unchanged file is for the nightly `full` run.
  `lizard` measures only the changed files.
- **Trusted runs only.** Three checks run the repository's code:
  - `knip` loads the repository's config and plugins.
  - `deadcode` compiles the module.
  - `deptry` needs the synced environment, which runs the project's build backend.

  A pull request from a fork, and any `pull_request_target` run, skips them. The job holds
  `contents: read` and no secrets either way.
- **vulture.** `vulture-paths` (default `src`) is resolved beside each `pyproject.toml`. A
  `vulture-whitelist` file, relative to `root`, is passed as an extra path: a name used there counts as
  used. Confidence 100 is the gate (unused arguments, unreachable code). Run 80 as a nightly lead list
  with `vulture-min-confidence: 80`.
- **deptry.** It needs the project's locked environment to map imports to distributions, so a project
  without a `uv.lock` reports `empty`. The job runs `uv sync --locked`, then deptry with `--no-sync`.
  Suppress with `[tool.deptry]` in `pyproject.toml`.
- **knip.** The job first runs the frozen, script-free install for the project's lockfile (npm, pnpm,
  yarn or bun), then `knip --reporter json`. Configure entry points in `knip.json`.
- **deadcode.** `go tool deadcode -test ./...` when the module's `go.mod` has a `tool` directive for
  `golang.org/x/tools/cmd/deadcode`, else the pinned `go run golang.org/x/tools/cmd/deadcode@v0.54.0`.
  A module with a `tool` directive runs the version its `go.mod` and `go.sum` pin, not the workflow's.
  It reports unreachable functions from `main` and the tests. For a library with no `main`, almost every
  exported function looks dead: leave `deadcode` out of `checks`.
- **jscpd.** Without a `.jscpd.json` at `root`, it runs with `jscpd-min-tokens` and a built-in ignore
  list for generated code (`*.pb.go`, `*_pb2.py`, `*.min.js`, `dist`, `vendor`, lockfiles and the
  like). A `.jscpd.json` at `root` replaces both, and `jscpd-min-tokens` is then unused.
- **lizard.** `lizard -Ecognitive --CogC 15`, filtered to functions over `lizard-cogc`.
- **Install failures.** A tool that does not install fails only its own check, with status `error`.
  A failed `setup-uv` still stops the job, and so does a failed checkout.
- **Failing fast.** A tool that cannot start or exits with an unexpected code ends its check at once
  with status `error`; the other checks still run.

## Where each analyzer belongs

This workflow is the (b) and (c) column. The others are listed so a repository knows what it is not
getting from CI.

| Language | (a) pre-commit | (b) pull request | (c) nightly | (d) skill and agent only |
|---|---|---|---|---|
| Rust | `cargo fmt`, typos. Keep `cargo shear` out of hooks: it calls `cargo metadata`. | clippy (`lint.yml`), **shear**, cargo-deny (`supply-chain.yml`) | `jscpd`, `lizard`; `cargo-udeps` (nightly toolchain) only to settle a shear dispute | cargo-geiger, cargo-vet, Miri; machete as a local quick pass, never a second gate |
| Python | ruff check and format, typos | ruff with the hygiene rule set, **deptry**, **vulture** at 100, import-linter (`lint.yml` `imports`) | **vulture** at 80 as a lead list, `jscpd`, `lizard` | pylint design codes, radon and xenon (stale), bandit (superseded by ruff `S`) |
| TypeScript | biome-ci, typos | **knip** on trusted PRs, biome cognitive complexity, `tsc` (`lint.yml` `typecheck`) | `jscpd`, dependency-cruiser cycles when the repository has a config | ESLint with sonarjs (only for a named gap), madge, ts-prune |
| Go | gofmt, typos | golangci-lint (`lint.yml`), govulncheck (`supply-chain.yml`) | **deadcode** `-test` (executables only), `jscpd`, `lizard` | gocyclo, gocognit and staticcheck standalone (redundant inside golangci-lint), gosec |
| All | typos | `jscpd` and `lizard`, report-only | both, whole repository | semgrep or opengrep, CodeQL |

## Pins

The workflow's `env` pins every tool.

- cargo-shear is a release binary. The job checks it against the sha256 from the release's published digest.
- vulture, deptry and lizard are exact PyPI versions. The job installs them with `uv tool install`, and deptry through `uv run --with`.
- knip and jscpd are exact npm versions, installed with `--ignore-scripts`.

Their dependencies resolve as of `UV_EXCLUDE_NEWER` and `NPM_BEFORE`. A release published after that
date cannot enter the run. A tool bump is a minor release. It moves both dates to at least the new
version's release date. The version lines carry `# renovate:` comments, but Renovate cannot move the
two dates. Bump them in the same pull request.

## SARIF and the verdict

`sarif: true` writes one SARIF file per check that ran, off `pull_request`, into the `sarif-artifact`
artifact (`sarif-hygiene` by default; two calls in one run need two names) for [sarif-upload.yml](sarif-upload.md). Findings of a check that is not enforced have level
`warning`. The `uv` cache that holds the Python tools is saved on trusted runs only
([caching.md](caching.md)).

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `languages` | string | `auto` | auto, or a JSON array to force ("go"), exclude ("!rust") or detect ("auto"). Names: rust, python, js, go. Others are ignored with a notice. |
| `root` | string | `.` | Directory to check, relative to the repository root. |
| `exclude-paths` | string | `""` | Newline-separated fnmatch globs (repository-relative, `*` crosses `/`) whose findings are dropped. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `mode` | string | `auto` | auto: pr on pull_request and merge_group, else full. pr: a check runs when the diff touches its files. full: every check. |
| `checks` | string | `all` | Space or comma separated checks to run, or `all`: shear, vulture, deptry, knip, deadcode, jscpd, lizard. |
| `enforce` | string | `""` | Space or comma separated checks whose findings (and tool errors) fail the verdict, or `all`. Empty: every check only reports. jscpd and lizard never fail. |
| `dry-run` | boolean | `false` | true computes the verdict but never fails the job (self-test, adoption dry runs). |
| `vulture-paths` | string | `src` | Space separated paths, relative to each pyproject.toml directory, that vulture scans. Missing ones are skipped. |
| `vulture-whitelist` | string | `""` | Optional vulture whitelist file, relative to `root`. A name used there counts as used. |
| `vulture-min-confidence` | number | `100` | Lowest vulture confidence reported. 100 is the gate; use 80 for a lead list. |
| `jscpd-min-tokens` | number | `50` | Smallest duplicated block jscpd reports. A .jscpd.json at `root` replaces this and the generated-code ignores. |
| `lizard-cogc` | number | `15` | Cognitive complexity above which lizard reports a function. |
| `go-version` | string | `1.27.5` | Go toolchain for deadcode. |
| `node-version` | string | `24` | Node for knip and jscpd. |
| `sarif` | boolean | `false` | Off pull_request, write SARIF per check into an artifact. Upload it with sarif-upload.yml. |
| `sarif-artifact` | string | `sarif-hygiene` | Name of the SARIF artifact. Two calls in one workflow run need two names. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `20` | Job timeout. |
| `cache` | boolean | `true` | Restore the uv cache that holds vulture, lizard and deptry. Only trusted runs save it (docs/caching.md). false disables it. |

#### Outputs

| Output | Description |
|---|---|
| `sarif` | 'true' when the run saved SARIF in the `sarif-artifact` artifact. A caller uploads it only then. |
| `verdict` | pass, fail, error or empty (nothing ran). Only a check named in `enforce` can make it fail or error. |
| `findings` | Findings summed over every check that ran, report-only ones included. |
| `failed` | Comma-separated enforced checks that failed the verdict. |
| `languages` | The resolved languages, as a JSON array. |
| `mode` | The plan the run follows, pr or full. |
| `mode-reason` | The reason for the plan in mode. |
| `results` | JSON: check -> {"status": ran\|empty\|skipped\|error, "count", "ids", "reason", "report_only"}. |
| `cache` | JSON: {"enabled", "save", "pool", "caches": {name: hit\|partial\|miss\|off}} (docs/caching.md). |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
