# mutation.yml

Mutation testing with the project's own tool: cargo-mutants, Stryker (JS and TS) or mutmut
(Python). On a pull request it mutates the change and the code its tests cover. In `release` mode
it mutates the whole project, for the release-candidate gate. It reports a mutation score and lists
the mutants the tests did not kill. It reports only: no job fails because mutants survived, unless
the caller sets `gate`.

```yaml
# .github/workflows/mutation.yml in the caller
on:
  pull_request:
    # Mutation runs the suite once per mutant. Start it only for files it mutates or tests.
    paths:
      - "crates/**/*.rs"
      - "Cargo.lock"
permissions: {}
jobs:
  mutation:
    uses: sjors-agentic/ci-workflows/.github/workflows/mutation.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      tool: cargo-mutants
      setup: '{"tools": "rust@1.100.1", "cargo-tools": "cargo-nextest"}'
```

`mode: auto` (the default) picks `pr` on `pull_request`. On any other event, set `mode`. The
workflow refuses a `merge_group` event in every mode. Do not make the pull request job a
branch-protection check. It is slow, and a report-only job has nothing to enforce.

## Release mode

`mode: release` runs the whole project once, with a 180 minute job timeout. Call it from the
workflow that builds the release candidate, beside the other rc checks, and read its `verdict`:

```yaml
# .github/workflows/rc.yml in the caller (a push of the release branch, or workflow_dispatch)
jobs:
  mutation:
    uses: sjors-agentic/ci-workflows/.github/workflows/mutation.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      tool: mutmut
      mode: release
      setup: '{"tools": "uv@0.13.16"}'
  rc-gate:
    needs: [mutation]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - run: test "$VERDICT" != fail && test "$VERDICT" != error
        env:
          VERDICT: ${{ needs.mutation.outputs.verdict }}
```

Without `gate` the mutation job stays green. The `rc-gate` job above reads the `verdict` output
instead. Set `gate: true` and `min-score` to make the mutation job itself fail. The run keeps no
state between runs and no cache: every release candidate is scored from scratch.

## What each tool runs

| Tool | `pr` | `release` |
|---|---|---|
| cargo-mutants | `cargo-mutants mutants --in-diff <patch>` | the whole workspace |
| Stryker | `stryker run --mutate <files>` | `stryker run` |
| mutmut | `mutmut run <names of the mutants of the files>` | `mutmut run` |

## What a pull request mutates

The pull request's own changes, `base...head`: the changed lines and, for a test the change
touches or deletes, the source it covers.

- **Changed files** come from [actions/changed-files](../actions/changed-files/README.md). The
  diff starts from the base that action picks (`ciwf.changed_base`). That is the pull request's
  base commit, the empty tree for a `push` that creates its branch, or else the parent of `HEAD`
  (the empty tree for a root commit). With a common ancestor it starts from the merge base, which
  makes it the three-dot diff. What the target branch did since is not in it.
- **Tests** the change adds, edits, renames or deletes cover the sources they import. A deleted
  test is read from the base. Only direct imports count.

  | Tool | A test covers |
  |---|---|
  | mutmut | the modules its imports name, absolute (under the project or `src/`) and relative |
  | Stryker | the files its relative imports name, resolved like a bundler (`./x.js` finds `x.ts`) |
  | cargo-mutants | an integration test under `<crate>/tests/`: every file of the crate's `src`. A test module in `src` (`db/tests.rs`, `net_tests.rs`): the module that owns it |

- **How much is mutated.** A changed file is mutated by line with cargo-mutants, which reads the
  patch, and whole with Stryker and mutmut, which select by file. A source covered by a test is
  mutated whole by every tool. The summary lists those files.
- A pull request with no changed source, and none covered by a changed or deleted test, skips the
  toolchain setup and the run. Its verdict is `empty`. Two more cases are `empty`. One is a diff
  that matches no cargo-mutants mutant, such as a comment-only change. The other is a Stryker file
  name the tool cannot select: one with a comma, a backslash or a brace pair. The summary lists the
  files not mutated.
- **Cargo workspaces.** With `root` set to a workspace member, the patch names files relative to
  the workspace root, as cargo-mutants does. The survivors' locations use the same base.
- **mutmut** runs twice. The first run generates the mutants and the test statistics. Then it stops
  with an error on purpose, because its one name matches no mutant. mutmut writes each file's mutant names to
  `<mutants_dir>/<file>.meta`. The second run gets the exact names from the metas of the changed
  and covered files. A package's `__init__.py` therefore never selects its submodules' mutants,
  which a name glob would (`fnmatch`'s `*` spans dots). Many mutants make a long command line.
- **Stryker** patterns write the glob characters of a file name (`* ? [ ] ( ) + @`) as
  one-character classes: `src/[id].ts` is `src/[[]id[]].ts`. Stryker turns every backslash into `/`
  before it matches, so a backslash escape cannot work.

## The tool setup

- **Versions.** cargo-mutants comes through taiki-e/install-action, which checks the release
  checksum. Stryker runs through `npx` at an exact version, with every `@stryker-mutator/*`
  plugin in the project's `package.json` at that version. Stryker loads plugins from the directory
  that holds its core. mutmut runs as `uv run --with mutmut==<version>` inside the project's
  environment. Renovate moves each pin.
- **Project setup.** The project configures its own tool: `stryker.config.json` with a test
  runner, or `[tool.mutmut]` in `pyproject.toml`. `setup` goes to setup-ci. Give it the toolchain
  (Rust, node or uv) and the directories to install.
- **Time box.** `timeout-minutes` sets the job timeout: 15 for `pr`, 180 for `release`. Checkout,
  setup and the first mutmut run count against it. The tool gets what is left of the timeout, less
  5 minutes, then receives SIGINT. The run scores what finished and the summary says so.
  cargo-mutants writes its partial results on SIGINT. With under a minute left, the tool does not
  start and the verdict is `error`. A tool that leaves no result file also gives `error`. Each
  tool has its own per-mutant time limit.
- **Stryker config.** Stryker runs with a generated copy of the project's config. It is the
  `stryker.config.*` file Stryker would find, with two changes. The JSON report goes to a path the
  workflow chooses, so a `jsonReporter.fileName` in the project does not matter. `thresholds.break`
  is unset. Otherwise Stryker exits 1 after writing its report when the score is under it.
  `gate` and `min-score` decide instead.
- **mutmut results.** They are read from `mutants_dir`, `mutants` unless `[tool.mutmut]` in
  `pyproject.toml` (or `[mutmut]` in `setup.cfg`) sets another path, relative to `root`.
- **`command`.** It replaces the tool's command and runs with `bash -c` in `root`. The changed
  files and the sources their tests cover arrive in `$CIWF_MUTATION_FILES` (JSON), the Rust patch in
  `$CIWF_MUTATION_DIFF`, and the cargo-mutants output directory in `$CIWF_MUTATION_OUT`. Leave the
  tool's usual result behind: `mutants.out/outcomes.json` (cargo-mutants),
  `reports/mutation/mutation.json` (Stryker) or `mutants_dir` (mutmut). Read file names from the
  variable and never write them into the command.

## The score

The score is `(killed + timed out) / (killed + timed out + survived)`, in percent, over the
mutants this run tried. In `pr` mode those mutants sit on the change and the code its tests cover. The score leaves out
unviable and uncompilable mutants, and mutants the tool ignored. A mutant that no test reaches
(Stryker `NoCoverage`, mutmut "no tests") counts as survived.

The job summary lists up to 50 survivors as `path:line` and mutation. The first 10 also appear as
warning annotations. For mutmut the mutation is the mutant's name, and the line comes from its
source span. Run `mutmut show <name>` for the diff.

`verdict` is one of:

- `pass`: the run scored, and the gate (if set) accepts the score.
- `fail`: `gate` is true and the score is under `min-score` (default 80).
- `error`: no usable run. The tool exited with an unexpected code, left no result, or left a file
  that is not its report. Examples are a Stryker mutant with a malformed location and a mutmut
  meta without its exit codes. A step before it can also fail (changed-files, setup-ci). That does not
  turn the job red: with `gate` unset the job stays green and the verdict is `error`.
- `empty`: the run had nothing to mutate or score.

Without `gate`, the job stays green on all four.

## Never

- Gate the merge queue, or run on `merge_group`.
- Fail a job for surviving mutants without `gate: true`.
- Write to the repository, post a comment or use a secret. The job holds `contents: read`.
- Put a file name on a shell line. The changed files travel as JSON in the environment.

Routing through `runs-on` is best-effort. A job that needs Docker or secrets stays on a hosted
runner.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `tool` | string | required | cargo-mutants, stryker or mutmut. |
| `mode` | string | `auto` | pr: the pull request's changes and the code its tests cover. release: the whole project. auto: pr on pull_request. Other events need pr or release. merge_group is refused. |
| `command` | string | `""` | Replaces the tool's command, run with bash -c in root. The changed files are in $CIWF_MUTATION_FILES (JSON), the Rust diff in $CIWF_MUTATION_DIFF, and the cargo-mutants output directory in $CIWF_MUTATION_OUT. The command must leave the tool's usual result file (docs/mutation.md). |
| `timeout-minutes` | number | `0` | Job timeout. The tool gets what is left of it at launch, less 5 minutes. 0 means 15 for pr and 180 for release. |
| `gate` | boolean | `false` | true fails the job when the verdict is fail or error. false (the default) only reports. |
| `min-score` | number | `80` | With gate, the lowest accepted mutation score in percent. Ignored without gate. |
| `root` | string | `.` | Project directory, relative to the repository root. The tool runs there. |
| `setup` | string | `{}` | JSON object of actions/setup-ci inputs, for example {"tools": "node@24"}. Provide the toolchain the tool needs: Rust for cargo-mutants, node for stryker, uv for mutmut. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |

#### Outputs

| Output | Description |
|---|---|
| `score` | Mutation score in percent: killed and timed-out mutants over those plus survivors. Empty when nothing has a score. |
| `survived` | Number of surviving mutants. |
| `verdict` | pass, fail (gate set and score under min-score), error (no usable result) or empty (nothing to mutate or score). |
| `results` | JSON: {"tool", "mode", "verdict", "score", "killed", "timeout", "survived", "truncated", "survivors": [{"path", "line", "text"}]}. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
