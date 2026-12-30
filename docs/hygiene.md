# hygiene.yml

Dead code, unused dependencies, duplication and cognitive complexity. The steps are the
[`actions/hygiene`](../actions/hygiene/action.yml) composite. Run them in one of two places:

- inside the lint job, through [lint.yml](lint.md)'s `hygiene` input (v3.6.0). This needs no new job and
  no new required check. `hygiene-exclude-paths` (v3.7.0) is lint.yml's name for `exclude-paths`: frozen,
  generated, vendored and reference trees are [excluded by path](#excluding-paths), not baselined;
- as their own `check` job, by calling hygiene.yml.

Both are off by default. A repository opts in, and **no check fails the job until you name it in
`enforce`** (`hygiene-enforce` in lint.yml). Never list it as a required check in a ruleset. A new auditor turns on by default only
in a major release ([README](README.md) "New strictness").

| Check | Language | What it finds | Runs when | Fails on |
|---|---|---|---|---|
| `shear`: cargo-shear 1.14.1 | `rust` | unused dependencies | a `Cargo.toml`, `Cargo.lock` or `.rs` file changed | an unused dependency, if enforced |
| `vulture` 2.16 | `python` | dead code at 100% confidence, over `src` | a `.py` file changed | a finding, if enforced |
| `deptry` 0.25.1 | `python` | unused, missing and transitive dependencies | `pyproject.toml`, `uv.lock` or a `.py` file changed; needs a `uv.lock` | a finding, if enforced |
| `knip` 6.57.0 | `js` | unused files, exports and dependencies | a JS or TS file, a manifest or a lockfile changed | a finding, if enforced |
| `deadcode` v0.54.0 | `go` | unreachable functions (`-test`) | legacy: `mode: full` only. ratchet: also a `.go`, `go.mod` or `go.sum` change, on a trusted run | a finding, if enforced |
| `jscpd` 5.4.4 | any | duplicated blocks of 50 tokens or more | a source file changed | never: report-only |
| `lizard` 1.26.2 (legacy) | any lizard reads | functions over cognitive complexity 15 | a source file changed | never: report-only |
| `complexity` (ratchet) | any, one tool per language ([below](#complexity)) | functions over cognitive complexity 15 | a file its tools measure changed | a new or worse function (`pr`), or one the baseline does not allow (`full`), if enforced |

## Policies

`policy` picks the rule set. lint.yml's `hygiene` input always uses `ratchet`; hygiene.yml defaults to
`legacy`, so moving a hygiene.yml pin to v3.6 changes no result.

| | `legacy` (hygiene.yml's default) | `ratchet` (lint.yml, or `policy: ratchet`) |
|---|---|---|
| Checks | v3.5's: `lizard` is its own check, `results.lizard` | `complexity` replaces `lizard`; `lizard` still names it in `checks` and `enforce` |
| Complexity | lizard alone, report-only whatever `enforce` says; no complexipy install | one tool per language, enforceable ([below](#complexity)) |
| `pull_request`, `merge_group` | a check runs when the diff touches its files; vulture, knip and jscpd keep findings in the changed files | dead-code checks compare with the base ([Event rules](#event-rules)) |
| `deadcode` | full mode only | also base-diffed on trusted pull requests and in the queue; never on a fork's pull request |
| A release-please PR | the pull request rules: a changelog-only PR skips vulture | full mode: it certifies the release |
| Other events | every finding | every finding; complexity against the baseline |

The Event rules and the baseline below are the `ratchet` rules.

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

`mode: auto` (the default) is `pr` on `pull_request` and `merge_group`, and `full` on every other event
(under `ratchet`, a release-please PR too). A `pr` run with no diff to take (a push, or no merge-group base) is a
`full` run, and says so in `mode-reason`.

## Event rules

Under `policy: ratchet`:

| Event | Complexity | Dead code and unused dependencies |
|---|---|---|
| `pull_request`, `merge_group` (`pr`) | The tool runs on the head and the base version of each changed file, and matches functions by file and name through renames. A function over the limit fails if it is new or its score rose. One that is unchanged or lower passes, with a warning that names it. | `shear`, `vulture`, `deptry`, `knip` and `deadcode` run on the whole project at the head and at the base, and fail only on findings absent at the base: deleting the last caller in file A makes a function in file B dead, so a changed-files filter would miss it. A finding is its rule, file (followed through a rename) and message, so a shifted line is the same finding. |
| push, `schedule`, `workflow_dispatch`, a release PR (`full`) | Every function, against `.ciwf/complexity-baseline.json`. | Every finding. |

The base is the PR's base (`HEAD^1` of the test merge commit, or the merge base with the PR base for an
exact-head checkout), or the [merge_group diff base](plan.md#the-merge_group-diff-base) in the queue. That diff includes
the entries ahead, so a queue run checks their changes and the interactions between the PRs. A check that cannot
run on the base is an `error`, not a pass.

### The complexity baseline

`.ciwf/complexity-baseline.json`, at `root`, maps `<file>::<function>` to the score it may keep
(`#2` marks a second function of the same name in one file). A `full` run fails on a function over the limit that is missing
from it or above its entry. An entry whose function is gone, or now at or under the limit, is a
"prune" warning. `task hygiene:baseline` writes the file. It only lowers scores and drops entries, unless `--grow
"<reason>"` is passed; the reason is kept in the file's `grown` list. The first baseline takes every
function over the limit. complexipy's own `--snapshot-create` is not used: one format covers every
language.

Findings, legacy (passing) functions, prune entries and functions over 80 lines or 5 parameters
(report-only) are listed in full in the job summary. The first 10 errors and the first 10 warnings are also
annotations: GitHub shows no more per step.

## How each check behaves

- **Which directories.** A check runs once in each project that holds its manifest
  (`Cargo.toml`, `pyproject.toml`, `package.json` or `go.mod`). A nested manifest is its own
  project, except that a workspace root covers the members its `members` or `workspaces` globs list.
  A `*` stays inside one path segment. Cargo members that only a path dependency implies are not seen.
  Without a `pyproject.toml`, the root is the Python project.
  `jscpd` and `complexity` run once over `root`, and need only a source file in any language.
- **`pr` mode.** A check runs when the diff touches its files. `shear` and `deptry` run in each project
  that has a changed file; `vulture` and `knip` read the whole repository. Under `ratchet` each then keeps
  only the findings its base does not have ([Event rules](#event-rules)); under `legacy`, `vulture` and
  `knip` keep the findings in changed files. `jscpd` keeps the clones in files the PR
  changed: a clone counts when either side changed. `complexity` and `lizard` measure only the changed files.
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
- <a id="complexity"></a>**complexity.** One tool per language, never two, at the `lizard-cogc` limit (15).
  The job summary says which tool covered which language:
  - Python: complexipy.
  - TypeScript and JavaScript: Biome's `noExcessiveCognitiveComplexity`, when the repository's
    `biome.json` or `biome.jsonc` sets it to `error` (the [preset](../presets/biome/biome-base.json) does,
    through a local `extends`); otherwise lizard.
  - Go: gocognit, when `.golangci.yml` enables it (the [preset](../presets/golangci/golangci.yml) does);
    otherwise lizard.
  - Rust and every other language lizard reads: `lizard -Ecognitive`.

  Generated code is skipped, with the same patterns as jscpd. Tests are measured too, so exempting one
  needs a baseline entry. Biome reports only functions above its own `maxAllowedComplexity`, so keep
  that equal to the limit. CI runs only the Biome the action downloaded and checked against its sha256,
  never a repository's `node_modules/.bin/biome`; a local task falls back to it.

  lizard reads TypeScript by the `.ts` extension only, so a `.mts` or `.cts` file it measures is copied
  as `<name>.ts` and its functions are reported at the original path.

  A tool that could not analyse a file is the check's `error`, never zero findings: a non-zero exit
  (complexipy on a file it cannot parse, a failed `go run` build of gocognit), output that does not
  parse, or a Biome diagnostic other than the rule's (`parse` and the like). A Biome or golangci-lint
  config that does not parse, or holds a value of the wrong type, is also the check's `error`. The
  configs are read only when `complexity` runs, and only for a language it measures: `checks: vulture`
  never reads them, nor does a Python-only run read `.golangci.*`.
- <a id="lizard"></a>**lizard (legacy).** `lizard -Ecognitive --CogC <lizard-cogc>` over the changed
  source files, or `root` in full mode. Report-only: `enforce` never makes it fail, as in v3.5.
- <a id="excluding-paths"></a>**Excluding paths.** `exclude-paths` (lint.yml: `hygiene-exclude-paths`) holds
  newline-separated globs, repository-relative. The default is empty, so a caller that does not set it sees no
  change. An excluded path never produces a finding, in any mode. The one matcher is `fnmatch` on the
  repository-relative path (`languages.is_excluded`): `*` crosses `/`, `[!a]` and `[^a]` follow Python's
  `fnmatch`, and a glob that names a directory also covers what is under it (`archive/**`). A glob the matcher
  cannot compile is an error at plan time that names it. Every tool that takes an ignore list gets paths that
  matcher selected, never a glob in the tool's own dialect.

  The analyzers split by what an exclusion may hide:
  - **vulture and deptry read references**, so an exclusion does not narrow what they read: a kept function whose
    only caller is in an excluded tree is still used, and a dependency imported only there is still used. They
    run as they did before `exclude-paths` existed, and their findings in excluded files are dropped. A project
    whose manifest is excluded is not launched as its own project, but it is still read when a parent target
    covers it: `vulture-paths: .` recurses into an excluded nested tree (a frozen package with a syntax error
    still stops it), exactly as on v3.6.0. List the live roots in `vulture-paths` (`src`, not `.`) so an excluded
    tree is never a target.
  - **complexity, jscpd and lizard** (legacy) measure files, so the excluded files are left out of what they read.
    jscpd is told each excluded file as a path anchored to the scan root (`./x.py`, so `x.py` does not also leave
    out `sub/x.py`), untracked files that git does not ignore included. A jscpd clone is dropped when either file
    is excluded.
  - **knip, deadcode and cargo-shear** take no path list: they run in the projects the file list leaves, and
    their findings in excluded files are dropped. A diff run's base side lists the same projects as the head.
  - A language forced with `languages` whose every file is excluded has its checks skipped with a notice and the
    reason `<language>: every file is excluded by exclude-paths`. A forced language with no file at all is still
    an error.

  vulture's `--exclude` is passed only for the helper checkout (CI with `root: .`), and it replaces the project's
  `[tool.vulture] exclude` there, as on v3.6.0; a local run, with no helper checkout, passes no `--exclude`, so the
  project's list applies. The two differ, and making them agree is a change for a major version. The whitelist
  and the paths follow every option on the command line.

  `complexity` against the baseline never judges an excluded function, and a baseline entry under an excluded
  path is pruned. In `staged` mode an excluded staged file is not measured.
- **The ci-workflows checkout.** hygiene.yml and lint.yml check ci-workflows out at `.ci-workflows` in
  the workspace: a local `uses: ./.ci-workflows/actions/hygiene` needs a path there, so it cannot move to
  `$RUNNER_TEMP`. It is the helper, not the caller's code, so with `root: .` every analyzer leaves it out:
  lizard `-x`, vulture `--exclude`, deptry `--extend-exclude`, jscpd `--ignore` (added to a `.jscpd.json`'s
  own list), and the file lists that complexity, knip, cargo-shear and deadcode read; a finding under it
  is dropped as well. `self-test-hygiene.yml`'s `hygiene-root` case runs that layout.
- **Install failures.** A tool that does not install fails only its own check, with status `error`.
  A failed `setup-uv` still stops the job, and so does a failed checkout.
- **Failing fast.** A tool that cannot start or exits with an unexpected code ends its check at once
  with status `error`; the other checks still run.

## Where each analyzer belongs

This workflow is the (b) and (c) column. The others are listed so a repository knows what it is not
getting from CI.

| Language | (a) pre-commit | (b) pull request | (c) nightly | (d) skill and agent only |
|---|---|---|---|---|
| Rust | `cargo fmt`, typos; the opt-in [hygiene hooks](presets/hooks.md#hygiene) run cargo-shear on a push | clippy (`lint.yml`), **shear**, **complexity**, cargo-deny (`supply-chain.yml`) | `jscpd`; `cargo-udeps` (nightly toolchain) only to settle a shear dispute | cargo-geiger, cargo-vet, Miri; machete as a local quick pass, never a second gate |
| Python | ruff check and format, typos; complexity of the staged files with the hygiene hooks | ruff with the hygiene rule set, **deptry**, **vulture** at 100, **complexity**, import-linter (`lint.yml` `imports`) | **vulture** at 80 as a lead list, `jscpd` | pylint design codes, radon and xenon (stale), bandit (superseded by ruff `S`) |
| TypeScript | biome-ci, typos | **knip** on trusted PRs, biome cognitive complexity (**complexity**'s diff rule on top), `tsc` (`lint.yml` `typecheck`) | `jscpd`, dependency-cruiser cycles when the repository has a config | ESLint with sonarjs (only for a named gap), madge, ts-prune |
| Go | gofmt, typos | golangci-lint (`lint.yml`), **complexity** (gocognit), govulncheck (`supply-chain.yml`) | **deadcode** `-test` (executables only), `jscpd` | gocyclo, gocognit and staticcheck standalone (redundant inside golangci-lint), gosec |
| All | typos | `jscpd`, report-only; **complexity** | both, whole repository | semgrep or opengrep, CodeQL |

## Pins

The `env` of [`actions/hygiene`](../actions/hygiene/action.yml) pins every tool.
`scripts/ciwf/complexity.py` `PINS` holds the same versions for the local tasks, and
`tests/test_hygiene.py` keeps the two equal.

- cargo-shear and Biome are release binaries. `scripts/fetch-pinned.sh` downloads them, so the pool's
  `CIWF_TOOL_CACHE` applies, and checks them against the sha256 of the release's published digest. Biome
  pairs with `BIOME_VERSION` in lint.yml, which installs it itself.
- vulture, deptry, lizard and complexipy are exact PyPI versions. The job installs them with `uv tool install`, and deptry through `uv run --with`.
- gocognit and deadcode are Go module versions, built with `go run`.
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

## Local

[`taskfiles/hygiene.yml`](../taskfiles/hygiene.yml) runs the same script as CI
(`scripts/ciwf/hygiene.py`) with `policy: ratchet`, so a local run and lint.yml agree. Include it like the other shared Taskfiles
([taskfiles.md](taskfiles.md)):

| Task | Rules |
|---|---|
| `task hygiene` | `full`: every check, every finding, complexity against the baseline |
| `task hygiene:diff` | `pr`, against `origin/<default branch>` (`BASE=<ref>` to change it); untracked files count as changed |
| `task hygiene:staged` | the pre-commit rule: complexity only, on the staged content (the index, not the working tree), new or worse than at `HEAD`. The tool configs (`biome.json(c)` and the files it extends, `.golangci.*`, `package.json`, `pyproject.toml`, `ruff.toml`) come from the index too |
| `task hygiene:baseline` | writes or ratchets `.ciwf/complexity-baseline.json`; `-- --grow "<reason>"` adds entries |

`HYGIENE_CHECKS`, `HYGIENE_ENFORCE` (default `all`: locally every finding fails), `HYGIENE_LIMIT` and
`HYGIENE_EXCLUDE` are task variables. `HYGIENE_ENFORCE: none` (or `--enforce none`) makes a local run warn
only, as an empty `hygiene-enforce` does in CI: findings are reported and the task exits 0. An empty
`HYGIENE_ENFORCE` does not do that, because Task's `default` treats an empty value as unset and gives `all`.
`none` cannot be mixed with check names: `none shear` is an error. In CI, `hygiene-enforce: none` behaves
like an empty value. Like the others, `HYGIENE_EXCLUDE` has no default in the shared file:
set it in the including Taskfile to the same newline-separated globs as lint.yml's `hygiene-exclude-paths`,
and CI and a local run give the same findings. It feeds `--exclude`, which `ciwf-hygiene local` and
`ciwf-hygiene baseline` take: repeat the flag, or give one value of several newline-separated globs. Every
mode honours it (`full`, `diff`, `staged` and `baseline`); `baseline` writes no entry for an excluded file
and drops the entries under an excluded path. The first run installs `ciwf-hygiene` at the Taskfile's release with `uv tool install`,
its dependencies resolved as of CI's `UV_EXCLUDE_NEWER` cutoff.
Later runs start it with no network. The opt-in [prek hooks](presets/hooks.md#hygiene) call
`hygiene:staged` before a commit, and `hygiene:diff` with cargo-shear and vulture before a push.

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
| `policy` | string | `legacy` | legacy (the default): v3.5's checks and rules, so a pin bump changes nothing. lizard is a report-only check; a pull request keeps findings in the files it changed; deadcode runs in full mode only. ratchet: v3.6's rules, lint.yml's `hygiene` input: the complexity check (complexipy, Biome, gocognit or lizard), a pull request and the queue fail only on what their base lacks, every other event judges complexity against .ciwf/complexity-baseline.json (docs/hygiene.md#policies). |
| `mode` | string | `auto` | auto: pr on pull_request and merge_group, else full (ratchet: a release-please PR is full too). pr: a check runs when the diff touches its files. full: every check. |
| `checks` | string | `all` | Space or comma separated checks to run, or `all`: shear, vulture, deptry, knip, deadcode, jscpd, lizard (legacy) or complexity (ratchet, where lizard also names it). |
| `enforce` | string | `""` | Space or comma separated checks whose findings (and tool errors) fail the verdict, or `all`. Empty or `none`: every check only reports. jscpd never fails, nor does lizard under legacy. |
| `dry-run` | boolean | `false` | true computes the verdict but never fails the job (self-test, adoption dry runs). |
| `vulture-paths` | string | `src` | Space separated paths, relative to each pyproject.toml directory, that vulture scans. Missing ones are skipped. |
| `vulture-whitelist` | string | `""` | Optional vulture whitelist file, relative to `root`. A name used there counts as used. |
| `vulture-min-confidence` | number | `100` | Lowest vulture confidence reported. 100 is the gate; use 80 for a lead list. |
| `jscpd-min-tokens` | number | `50` | Smallest duplicated block jscpd reports. A .jscpd.json at `root` replaces this and the generated-code ignores. |
| `lizard-cogc` | number | `15` | Cognitive complexity above which lizard (legacy) or every complexity tool (ratchet) reports a function. Biome reports only above its own maxAllowedComplexity. |
| `go-version` | string | `1.27.5` | Go toolchain for deadcode and gocognit. |
| `node-version` | string | `24` | Node for knip and jscpd. |
| `sarif` | boolean | `false` | Off pull_request, write SARIF per check into an artifact. Upload it with sarif-upload.yml. |
| `sarif-artifact` | string | `sarif-hygiene` | Name of the SARIF artifact. Two calls in one workflow run need two names. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `20` | Job timeout. |
| `cache` | boolean | `true` | Restore the uv cache that holds vulture, lizard, complexipy and deptry. Only trusted runs save it (docs/caching.md). false disables it. |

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
