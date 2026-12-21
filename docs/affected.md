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
      languages: '["rust", {"language": "python", "collect": true}]'
      setup: '{"install": "auto"}' # only for collect: pytest needs the project installed
```

## Modes

| Mode | Event | Selects |
|---|---|---|
| `pr` | `pull_request` | the modified packages only |
| `merge_group` | `merge_group` | the modified packages and every transitive dependent |
| `full` | `schedule`, `push`, `workflow_dispatch`, anything else | everything |

`mode: auto` (the default) maps the event. Set `mode` to force one.

The diff is `git diff --no-renames --name-only -z BASE...HEAD`. `--no-renames` turns a rename into
a delete plus an add, so the old path counts. `HEAD` is the checked-out commit.

`BASE` is the pull request's base commit (`github.event.pull_request.base.sha`) or the merge group's
`base_sha`. It is never `HEAD^1`, because the checkout need not be the merge commit. `base-ref`
overrides it. A stale pull request base only widens the selection. A missing base commit is an error,
so the selection falls back to everything (see "Fail closed").

## What a changed path does

Each path goes through these rules in order:

1. **`ignore`** drops it. Default: `docs/**`, `**/*.md`, `.github/ISSUE_TEMPLATE/**`, `LICENSE*`.
2. **`shared-inputs`** select everything when the mode is in `shared-inputs-on` (default
   `["merge_group"]`). Shared inputs are global: a `Cargo.lock` change selects every language. Other
   modes treat a shared path like any other path.
3. **Mapping** gives the path to the package whose directory is the longest prefix of it (Go: the
   package in its own directory). A deleted path maps like a live one while its directory exists.
4. **`unmapped`** handles a path that no language entry owns. The default, `auto`, ignores it on a
   pull request. In the merge queue it selects everything. `ignore` and `all` apply to both.

Default `shared-inputs`, anchored at the repository root. Setting `shared-inputs` replaces the list.

- Rust: `Cargo.lock`, `Cargo.toml`, `rust-toolchain.toml`, `.cargo/**`.
- Python: `uv.lock`, `pyproject.toml`, `conftest.py`, `tests/conftest.py`.
- TypeScript: `package.json`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `bun.lock`, `bun.lockb`,
  `package-lock.json`, `yarn.lock`, `turbo.json`.
- Go: `go.mod`, `go.sum`, `go.work`, `go.work.sum`.
- Tools: `mise.toml`, `mise.lock`, `.tool-versions`, `Taskfile.yml`, `Taskfile.yaml`, `taskfiles/**`.
- Contracts: `contracts/**`, `schemas/**`, `**/*.schema.json`, `**/*.proto`, `**/*.tsp`.
- CI: `.github/**`.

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
| `owns` | Globs for paths under `dir` that belong to this language but to no package. Python default: `tests/**`, `tools/**`. Elsewhere none. |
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

An `owns` path in Rust, TypeScript or Go selects everything for that language: nothing narrows it.
In Python, a root-owned path adds the root tests.

**Python workspace root.** Tests under the root, outside every member, are a dependent of every
member in the queue, so they run whenever any member is selected. On a pull request they run only
when a root-owned path changed. A root project that is itself a member (it has a `[project]` table)
selects its `root-tests`. A repository with a single package has nothing to narrow: any change selects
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

## Fail closed

A tool can exit non-zero, print something the code does not understand, or not exist. Each makes
that language `all`, with the error as `reason` and an error annotation on the run. The other
languages keep their selection.

A missing base commit or a failed diff makes every language `all`. `uv tree` prints a preview
schema. The code checks `schema.version`, `inverted` and the fields it reads before it trusts them.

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
<selection>`. Exit 0 gives `true`, exit 5 gives `false`, any other exit gives `true` with no
annotation, because the real run reports that error. Exit 5 from the real run is a failure only when
`tests-expected` is `true`. A selection of members that have no tests (a package with no `tests`
directory) then passes. `collect` needs the project installed (`setup: {"install": "auto"}`).

## Tools

- **Rust: `cargo metadata --no-deps`, with the reverse walk done here.** Files map to a crate by
  manifest directory. The edges are the path dependencies the output lists. It needs no registry
  access and no extra binary.
  - cargo-delta would add a binary with one maintainer. It also follows files that `include_str!`
    pulls in. Here every file inside a crate directory maps to that crate. A file outside every crate
    is unmapped, so nothing is lost.
  - nextest's `rdeps()` could do the walk, but it is a runner filter and hides the package list. `-p`
    works with nextest and `cargo test`.
- **Python: `uv tree --invert --format json`, pinned.** uv knows the lock graph, including dev groups and
  extras between members. The schema is a preview, so the code validates what it reads. grimp (import
  graph for single-package repositories) is not in v1: a single package selects everything.
- **TypeScript: `pnpm` and `turbo`, with directory selectors.** The action maps files to packages
  itself. It asks the tool for the dependents of those directories (`...{packages/core}`). The tools'
  own `[BASE...HEAD]` filters would run a second diff. That diff:
  - skips our ignore, shared and unmapped rules;
  - returns the workspace root for any root file;
  - cannot report a file that no package owns.

  Bun workspaces use turbo, which needs a `turbo.json`.
- **Go: gta 0.3.0.** It publishes no release assets, so the workflow builds it with `go install`. It
  first checks the module's hash against a pinned value. gta reads absolute paths, one per line. Only
  paths inside a package directory are passed.

The workflow pins uv, pnpm, turbo and gta by exact version, with Renovate comments.

## Not covered

- A package that the change removes: its own files map nowhere and count as unmapped (see `unmapped`).
  Its dependents must change too, or their build fails.
- Test-only Go packages with no non-test file may be missed as dependents (a gta limit).
- Narrowing the plan's `lanes` by the selection is not part of this workflow.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `languages` | string | required | JSON array of language entries: "rust", "python", "typescript", "go", or objects {"id", "language", "dir", "owns", "root-tests", "collect", "collect-args", "manager"} (actions/affected). |
| `mode` | string | `auto` | auto, pr, merge_group or full. auto maps the event. Each mode selects different packages (docs/affected.md). |
| `base-ref` | string | `""` | Commit to compare against. Empty uses the pull request's base commit, or the merge group's base_sha. |
| `shared-inputs` | string | `""` | Newline globs, anchored at the repository root. A match selects everything in the modes of shared-inputs-on. Empty uses the built-in list (docs/affected.md). |
| `shared-inputs-on` | string | `["merge_group"]` | JSON array of the modes where a shared-inputs match selects everything. |
| `ignore` | string | `""` | Newline globs. A match drops the path before any other rule. Empty uses docs/**, **/*.md, .github/ISSUE_TEMPLATE/** and LICENSE*. |
| `unmapped` | string | `auto` | auto, ignore or all: what a changed path that no package owns does (docs/affected.md). |
| `setup` | string | `{"install": "none"}` | JSON object of actions/setup-ci inputs (tools, mise-toml, install, install-args, install-dirs). The default installs no project dependencies; a python entry with collect needs {"install": "auto"}. |
| `timeout-minutes` | number | `10` | Job timeout. |

#### Outputs

| Output | Description |
|---|---|
| `all` | 'true' when everything is selected: a full run, a shared input or unmapped path in the queue, or an error. |
| `mode` | The resolved mode, pr, merge_group or full. |
| `base` | The commit the diff started from. Empty in a full run. |
| `head` | The checked-out commit the diff ended at. Empty in a full run. |
| `changed-count` | Number of paths in the diff, before ignore rules. |
| `selection` | JSON object keyed by entry id: all, empty, changed, packages, args, reason. Empty when the job failed: treat as all. |
| `rust` | The selection of the entry with id rust, as in selection. Empty when there is none. |
| `python` | The selection of the entry with id python, as in selection. Empty when there is none. |
| `typescript` | The selection of the entry with id typescript, as in selection. Empty when there is none. |
| `go` | The selection of the entry with id go, as in selection. Empty when there is none. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
