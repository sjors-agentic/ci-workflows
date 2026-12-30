# affected.yml

Selects the packages a pull request or merge group touches, per language. It only selects. The
caller's test jobs read its outputs and decide what to run. It wraps
[actions/affected](../actions/affected/README.md) in one job on a hosted `ubuntu-latest` runner, so a
broken pool cannot block the selection. The job:

1. checks out the caller with `fetch-depth: 0`;
2. checks out this repository at `job.workflow_sha` into `.ci-workflows/`;
3. runs setup-ci without a project install;
4. installs the pinned tools the listed languages need;
5. runs the action.

```yaml
jobs:
  affected:
    uses: sjors-agentic/ci-workflows/.github/workflows/affected.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      languages: '["rust", {"language": "python", "collect": true}]' # default: all four languages
      setup: '{"install": "auto"}' # only for collect: pytest needs the project installed
```

## Modes

| Mode | Event | Selects |
|---|---|---|
| `pr` | `pull_request` | the modified packages only |
| `full` | `merge_group`, `schedule`, `push`, `workflow_dispatch`, `pull_request_target`, anything else | everything |
| `merge_group` | none: set `mode: merge_group` | the modified packages and every transitive dependent |

`mode: auto` (the default) maps the event. The merge queue, the nightly run and a release candidate
run the full suite, so the test command they run is unfiltered. Set `mode` to force one. `pull_request_target` stays in
`full`. Its default checkout is the base branch, so the diff to `HEAD` would be empty.

The diff is `git diff --no-renames --name-status -z BASE...HEAD`. `--no-renames` turns a rename into
a delete plus an add, so the old path counts. `HEAD` is the checked-out commit. Names are read as
bytes. A name that is not UTF-8 cannot be matched to a package, so the selection falls back to
everything.

`BASE` follows the event, not the mode: the pull request's base commit
(`github.event.pull_request.base.sha`) or the [merge_group diff base](plan.md#the-merge_group-diff-base). A pull request forced to
`merge_group` still compares with its own base. It is never `HEAD^1`, because the checkout need not
be the merge commit. `base-ref` overrides it. A stale pull request base only widens the selection. A
missing base commit is an error, so the selection falls back to everything (see "Fail closed").

## What a changed path does

Each path goes through these rules in order:

1. **`shared-inputs`** select everything when the mode is in `shared-inputs-on` (default
   `["pr", "merge_group"]`). Shared inputs are global: a `Cargo.lock` change selects every
   language. A mode outside `shared-inputs-on` treats a shared path like any other path. The shared
   inputs come first, so an `ignore` glob never hides one.
2. **Mapping** gives the path to the package whose directory is the longest prefix of it (Go: the
   package in its own directory). A package at the repository root owns every path no other
   package owns, so `ignore` drops none of them. A deleted path
   maps like a live one while its directory exists.
   When the change deletes a path, the action checks the comparison base out into a temporary
   worktree, and the tool lists its packages there. A package that exists in the base but not at
   head makes the language select everything (`package removed: <name>`). The head layout cannot say
   who owned its files, and the dependents of a removed package are unknown. That language then owns
   the path. Without a deleted path, the base is never checked out.
3. **A non-source file** that a package owns selects its language in full: a fixture, a README or a
   data file. Another package can embed it (`include_str!("../../x")`) or open it in a test, and the
   package graph does not name those readers. Source is `*.rs` and `Cargo.toml` for Rust, `*.py`,
   `*.pyi` and `pyproject.toml` for Python, and the script files and `package.json` for TypeScript.
   Go is exempt: gta reports the packages that embed a file or read it as testdata.
4. **`ignore`** drops a path that no package owns. Default: `LICENSE*`, `CODEOWNERS`,
   `.gitignore`, `.editorconfig`, `.copier-answers.yml`. Docs and Markdown are not on the list, because a test can embed them. A
   repository whose docs feed no test adds `docs/**` and `**/*.md`. Setting `ignore` replaces the
   list.
5. **`unmapped`** handles a path that no package owns and no `ignore` glob matches. The action
   cannot tell what such a path feeds. The default, `auto`, therefore selects everything in every
   mode, as `all` does. `ignore` drops it. To keep a pull request narrow, list the paths that feed
   no test in `ignore`. Or give them to a package with `owns`.

Default `shared-inputs`, anchored at the repository root. Setting `shared-inputs` replaces the list.

- Rust: `Cargo.lock`, `Cargo.toml`, `rust-toolchain.toml`, `rust-toolchain`, `.cargo/**`.
- Python: `uv.lock`, `pyproject.toml`, `conftest.py`, `tests/conftest.py`.
- TypeScript: `package.json`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `bun.lock`, `bun.lockb`,
  `package-lock.json`, `yarn.lock`, `turbo.json`.
- Go: `go.mod`, `go.sum`, `go.work`, `go.work.sum`.
- Tools: `mise.toml`, `mise.lock`, `.tool-versions`, `Taskfile.yml`, `Taskfile.yaml`, `taskfiles/**`.
- Contracts: `contracts/**`, `schemas/**`, `**/*.schema.json`, `**/*.proto`, `**/*.tsp`.
- Repository: `.github/**` (a test can read an issue form, and a workflow can change any run) and
  `.gitattributes` (line endings change the bytes a test reads).

Globs use `*` and `?` within one directory and `**/` for any number of directories.

Cross-language edges, such as a contract that Rust and TypeScript share, are invisible to the
per-language graphs. List them in `shared-inputs`.

## Language entries

`languages` is a JSON array. A string is shorthand for `{"language": "<name>"}`. Several entries
serve a polyglot repository, for example `{"id": "ui", "language": "typescript", "dir": "ui"}`.

| Key | Meaning |
|---|---|
| `language` | `rust`, `python`, `typescript` or `go`. |
| `id` | The key in `selection`. Defaults to the language. Unique. |
| `dir` | The workspace root, relative to the repository. Default `.`. TypeScript: the directory with `pnpm-workspace.yaml` or `turbo.json`. |
| `owns` | Globs, relative to `dir`, for paths that belong to this language but to no package. Python default: `tests/**`, `tools/**`. Elsewhere none. |
| `root-tests` | Python. Test directories of the workspace root. Default `["tests"]`. |
| `collect` | Python. Run `pytest --collect-only` on the selection (below). Default false. |
| `collect-args` | Python. Arguments the collect run needs, such as `-m 'not slow'`. |
| `manager` | TypeScript. `auto` (default), `pnpm` or `turbo`. `auto` takes pnpm when `pnpm-workspace.yaml` exists, else turbo. |

| Language | Packages come from | Dependents come from | `args` holds |
|---|---|---|---|
| Rust | `cargo metadata --no-deps` | the path dependencies in that output (normal, dev and build) | `-p a -p b` |
| Python | `uv tree --invert --format json` | the same command with `--package` | test paths: `packages/a packages/b tests` |
| TypeScript | `pnpm list -r --json` or `turbo ls --output json` | `--filter "...{dir}"` | package directories: `packages/a/ packages/b/` |
| Go | `go list ./...` | gta | nothing: `packages` holds the import paths |

`args` paths are relative to `dir`, which is the `working-directory` of the test job.

An `owns` path that lies outside every package selects everything for that language in Rust,
TypeScript and Go, in every mode: nothing narrows it. The rule runs before `unmapped`. In Python, a
root-owned path adds the root tests.

**Python workspace root.** Tests under the root, outside every member, are a dependent of every
member in the queue, so they run whenever any member is selected, whether or not the root is itself
a member and whatever edges it declares. On a pull request they run only when a root-owned path
changed. A root project that is itself a member (it has a `[project]` table) selects its
`root-tests` when it changes. A repository with a single package has nothing to narrow: any change selects
everything. A selected root with no test directory also selects everything.

## Outputs

`selection` is a JSON object keyed by entry id. The outputs `rust`, `python`, `typescript` and `go`
hold the entry with that id. They are empty when there is none. Each entry:

```json
{"all": false, "empty": false, "changed": ["core"], "packages": ["app", "core", "mid"],
 "args": "-p app -p core -p mid", "reason": "affected"}
```

- `all`: everything. Run the whole suite and ignore `args` and `packages`.
- `empty`: nothing to run.
- `changed`: the modified packages. `packages`: the selected ones, with their dependents in the queue.
- `reason`: `modified`, `affected`, `no package changed`, or why `all` is set.

The top-level `all` output is `true` when anything is selected in full. Empty outputs mean the
affected job itself failed: treat that as `all`.

**`lanes`.** Pass the plan's `lanes` output as the `lanes` input. The block returns `lanes` with
a lane switched off when it names an entry id (`rust`, `python`, ...) and that entry's selection is
empty. Other lanes are unchanged. Feed the result to `ci-gate.yml`, so the gate does not expect a
job that the empty selection skips. Without `lanes`, the output is empty. `empty: true` still works
without it, as below.

## Fail closed

A tool can exit non-zero, print something the code does not understand, or not exist. Each makes
that language `all`, with the error as `reason` and an error annotation on the run.

A failed selector makes every language `all`, whatever `unmapped` says. Its change can feed
another language (a generated client, a shared fixture), and only the failed tool could say so.
The failed language keeps its own reason and annotation.

A missing base commit or a failed diff makes every language `all`.

`uv tree --locked` fails when `uv.lock` does not match the manifests. A stale lock selects all
Python. `uv tree` prints a preview schema. The code checks `schema.version`, `inverted` and the
fields it reads in both answers, the workspace and the closure. The closure may name only members
of the workspace. The pnpm and turbo closures may name only packages of the workspace listing.

gta's `changes` and `all_changes` must be lists of strings. The second must hold the first. A
changed path with a line break cannot go to gta, which reads one path per line: Go selects
everything.

`affected.yml` does not fail when a tool does not install or verify. It passes the language to the
action as unavailable. That language selects everything when a path changed under it, and its tool
does not run. The other languages keep their selection.

The log shows fixed text only. File names and tool output go to the step summary, encoded as data,
and to the error annotations, which escape line breaks.

## Using the selection

Until `test.yml` takes a `selection` and `packages` input (the next change), pass `args` yourself.
That works for Rust, Python and TypeScript. Go has no package list in `args`, so a Go caller waits
for the `packages` input. Never run `args` with an empty selection: a runner with no filter runs
everything.

```yaml
  rust-tests:
    needs: affected
    if: ${{ !cancelled() && !fromJSON(needs.affected.outputs.rust || '{"empty": false}').empty }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      runner: nextest
      args: ${{ fromJSON(needs.affected.outputs.rust || '{"args": ""}').args }}
  rust: # the job that ci-gate and branch protection see
    needs: rust-tests
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - env:
          RESULT: ${{ needs.rust-tests.result }}
        run: test "$RESULT" = success -o "$RESULT" = skipped
```

When `all` is `true`, `args` is empty, so the runner runs everything. The same happens when the
affected job failed: its outputs are empty, the fallbacks apply, and `!cancelled()` keeps the test
job running.

ci-gate fails a selected job that was skipped. An empty selection must therefore end in a job that
succeeds, as `rust` does above.

**Pytest exit 5.** Pytest exits 5 when it collects no tests. With `collect`, the python entry also
carries `tests-expected`: the action ran `uv run pytest --collect-only -q <collect-args>
<selection>`. Exit 0 gives `true`, exit 5 gives `false`. Any other exit (a collection or
import error) is a tool error: the python entry selects everything, with an error annotation. Exit 5 from the real run is a failure only when
`tests-expected` is `true`. A selection of members that have no tests (a package with no `tests`
directory) then passes. `collect` needs the project installed (`setup: {"install": "auto"}`).

## Tools

- **Rust: `cargo metadata --no-deps`, with the reverse walk done here.** Files map to a crate by
  manifest directory. The edges are the path dependencies the output lists. It needs no registry
  access and no extra binary.
  - cargo-delta would add a binary with one maintainer. It also follows files that `include_str!`
    pulls in. Here every file inside a crate directory maps to that crate. A file outside every crate
    is unmapped, so nothing is lost.
  - `--no-deps` shows declarations, not resolved packages. `[patch]` and `[replace]` can resolve a
    registry crate to a member. A dependency that shares a member's name therefore counts as an
    edge. This only widens the selection.
  - nextest's `rdeps()` could do the walk, but it is a runner filter and hides the package list. `-p`
    works with nextest and `cargo test`.
- **Python: `uv tree --invert --format json`, pinned and checksummed.** The pinned setup-uv has no bundled
  checksum for this uv version. The workflow gives it the sha256 of the archive and requires it. uv knows the lock graph, including dev groups and
  extras between members. The schema is a preview, so the code validates what it reads. grimp (import
  graph for single-package repositories) is not in v1: a single package selects everything.
- **TypeScript: `pnpm` and `turbo`, with directory selectors.** The action maps files to packages
  itself. It asks the tool for the dependents of those directories (`...{packages/core}`). The tools'
  own `[BASE...HEAD]` filters would run a second diff. That diff:
  - skips our ignore, shared and unmapped rules;
  - returns the workspace root for any root file;
  - cannot report a file that no package owns.

  Bun workspaces use turbo, which needs a `turbo.json`. pnpm and turbo install with
  `npm ci` from `actions/affected/npm/package-lock.json`, platform packages included. Each tarball
  is checked against a committed integrity hash.
- **Go: gta 0.3.0.** It publishes no release assets, so the workflow builds it with `go install`. It
  first checks the module's hash against a pinned value. gta reads absolute paths, one per line.
  Only paths that belong to a package are passed. These are a path in a package directory, a
  `testdata` path, and a file the package embeds (`go list` `EmbedFiles`, `TestEmbedFiles`,
  `XTestEmbedFiles`).
  A deleted asset is looked up in the base layout. gta must report every package that owns a
  changed path, or Go selects everything. In the merge queue the action adds the importers of the
  changed packages (`go list` `Imports`). gta leaves them out when only a `_test.go` file changed. gta does not see a package that has only `_test.go` files. The action adds each such
  package whose test imports (`TestImports` and `XTestImports`) include a package of the closure.
  A package with a `go list` error, or a dependency with one, makes Go select everything.

The workflow pins uv (with its sha256), pnpm and turbo (in the lockfile) and gta by exact version,
with Renovate comments.

## Not covered

- The dependents of a removed package. Its language selects everything instead (see "What a changed
  path does").
- Narrowing by import: Python and TypeScript select whole packages, Go whole import paths.
- A single-package Python repository: it selects everything.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `languages` | string | `["rust","python","typescript","go"]` | JSON array of language entries: "rust", "python", "typescript", "go", or objects {"id", "language", "dir", "owns", "root-tests", "collect", "collect-args", "manager"} (actions/affected). The default lists the four languages; list only yours to install fewer tools. |
| `mode` | string | `auto` | auto, pr, merge_group or full. auto maps the event. Each mode selects different packages (docs/affected.md). |
| `base-ref` | string | `""` | Commit to compare against. Empty uses the pull request's base commit, or the merge group's merge base with its base branch. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `shared-inputs` | string | `""` | Newline globs, anchored at the repository root. A match selects everything in the modes of shared-inputs-on. Empty uses the built-in list (docs/affected.md). |
| `shared-inputs-on` | string | `["pr","merge_group"]` | JSON array of the modes where a shared-inputs match selects everything. |
| `ignore` | string | `""` | Newline globs. A match drops a changed path that no package owns. Empty uses the built-in list (docs/affected.md). |
| `unmapped` | string | `auto` | auto, ignore or all: what a changed path that no package owns does (docs/affected.md). |
| `lanes` | string | `""` | The plan's lanes output (JSON, one boolean per lane). When set, the lanes output switches off each lane that names an entry id and has an empty selection. |
| `setup` | string | `{"install": "none"}` | JSON object of actions/setup-ci inputs (tools, mise-toml, install, install-args, install-dirs). The default installs no project dependencies; a python entry with collect needs {"install": "auto"}. |
| `timeout-minutes` | number | `10` | Job timeout. |

#### Outputs

| Output | Description |
|---|---|
| `all` | 'true' when everything is selected: a full run, a shared input, an unmapped path, or an error. |
| `mode` | The resolved mode, pr, merge_group or full. |
| `base` | The commit the diff started from. Empty in a full run. |
| `head` | The checked-out commit the diff ended at. Empty in a full run. |
| `changed-count` | Number of paths in the diff, before ignore rules. |
| `selection` | JSON object keyed by entry id: all, empty, changed, packages, args, reason. Empty when the job failed: treat as all. |
| `lanes` | The lanes input with each empty lane switched off. Empty when lanes was not given. |
| `rust` | The selection of the entry with id rust, as in selection. Empty when there is none. |
| `python` | The selection of the entry with id python, as in selection. Empty when there is none. |
| `typescript` | The selection of the entry with id typescript, as in selection. Empty when there is none. |
| `go` | The selection of the entry with id go, as in selection. Empty when there is none. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
