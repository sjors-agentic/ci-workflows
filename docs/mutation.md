# mutation.yml

Mutation testing with the project's own tool: cargo-mutants (Rust) or mutmut (Python). On a
pull request it mutates the change and the code its tests cover. In `release` mode it mutates the
whole project, for the release-candidate gate. It reports a mutation score and lists the mutants
the tests did not kill. It reports only: no job fails because mutants survived, unless the caller
sets `gate`.

Later: Stryker (JS and TS), in its own change.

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
workflow that builds the release candidate, beside the other rc checks. A release gate sets
`gate: true` and `min-score`, and the gate job allows only the verdicts it accepts:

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
      gate: true
      min-score: 80
      setup: '{"tools": "uv@0.13.16"}'
  rc-gate:
    needs: [mutation]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      # A skipped or failed mutation job leaves VERDICT empty, so the allowlist rejects it.
      - run: test "$RESULT" = success && test "$VERDICT" = pass
        env:
          RESULT: ${{ needs.mutation.result }}
          VERDICT: ${{ needs.mutation.outputs.verdict }}
```

Without `gate`, a `pass` verdict means only that the run scored. Then 100 survivors and no kills
still give `pass`, because no gate applied. A report-only `pass` is not a release gate.

A check such as `test "$VERDICT" != fail` also passes when the job did not run, because the
verdict is then empty. Allow `empty` only if a project with nothing to mutate may release.

The run keeps no state and no cache. Every release candidate gets a fresh score.

## What each tool runs

| Tool | `pr` | `release` |
|---|---|---|
| cargo-mutants | `cargo-mutants mutants --in-diff <patch>` (plus `--workspace` at a workspace root) | the whole workspace |
| mutmut | `mutmut run <names of the mutants of the files>` | `mutmut run` |

## What a pull request mutates

The pull request's own changes, `base...head`: the changed lines and, for a test the change
touches or deletes, the source it covers.

- **Checkout.** A pull request is checked out at `pull_request.head.sha`, not at GitHub's merge
  with the target. That merge has the target's tip as its merge base with the target. An edit that both
  branches made after the fork would vanish from the diff.
- **One base.** A step resolves the base once: the event's base commit
  (`ciwf.changed_base`: the pull request's base commit, the empty tree for a `push` that creates
  its branch, or else the parent of `HEAD`), reduced to its merge base with `HEAD`. That base goes
  to [actions/changed-files](../actions/changed-files/README.md) as `base-sha` and to every `git
  diff` of the run. The file list and the patch therefore describe the same three-dot change,
  also after a force push. What the target branch did since the fork is not in it. A force push of
  unrelated history leaves no merge base, and the run stops with an `error` verdict.
- **Tests** the change adds, edits, renames or deletes cover the sources they import. An edited
  test covers what its base and its head import, so dropping a test and its import keeps the module
  under mutation. A deleted test is read from the base. Only direct imports count.

  | Tool | A test covers |
  |---|---|
  | mutmut | the modules its imports name, absolute (under the project or `src/`) and relative |
  | cargo-mutants | an integration test under `<crate>/tests/`: every file of the crate's `src`. A test module in `src` (`db/tests.rs`): its owner. An edit inside a `#[cfg(test)] mod`: its source |

- **How much is mutated.** cargo-mutants reads the patch and mutates the changed lines. mutmut
  runs the mutants of each function that overlaps a changed line. Decorators count. Mutant
  names map to functions, and the source's syntax tree gives the line spans. An edit outside any
  function selects no mutant. Both tools mutate a source that a test covers whole. The summary
  lists those files.
- A pull request with no changed source, and none covered by a changed or deleted test, skips the
  toolchain setup and the run. Its verdict is `empty`. One more case is `empty`: cargo-mutants
  finds no mutant to run, such as a comment-only diff or, in `release`, a project without one.
  A custom `command` must leave a report instead.
- **Cargo workspaces.** With `root` set to a workspace member, the patch names files relative to
  the workspace root, as cargo-mutants does. The survivors' locations use the same base. When
  `root` holds the workspace's `Cargo.toml` (a `[workspace]` table), cargo-mutants gets
  `--workspace`. Without it, cargo-mutants mutates only the `default-members` of a virtual
  workspace, or only the root package. A change in another member would then be `empty`, and
  `release` would leave that member out.
- **mutmut** runs twice. The first run generates the mutants and the test statistics. Then it stops
  with an error on purpose, because its one name matches no mutant. Only that exit, with mutmut's
  "nothing matches" message, counts as generation done. Any other exit of the first run is an
  `error` verdict, and so is a time box that ends the first run or leaves under a minute for the
  second: no mutant ran. mutmut writes each file's mutant names to `<mutants_dir>/<file>.meta`. The
  second run gets the exact names from the metas of the changed and covered files. A package's `__init__.py` therefore never selects its submodules' mutants,
  which a name glob would (`fnmatch`'s `*` spans dots). Many mutants make a long command line.

## The tool setup

- **Versions.** cargo-mutants comes through taiki-e/install-action, which checks the release
  checksum. mutmut runs as `uv run --with mutmut==<version>` inside the project's
  environment. Renovate moves each pin.
- **Project setup.** The project configures its own tool: `[tool.mutmut]` in
  `pyproject.toml`. `setup` goes to setup-ci. Give it the toolchain (Rust or uv) and the directories to install.
- **Time box.** `timeout-minutes` sets the job timeout: 15 for `pr`, 180 for `release`. Checkout,
  setup and the first mutmut run count against it. The tool gets what is left of the timeout, less
  5 minutes, then receives SIGINT. The run scores what finished and the summary says so.
  cargo-mutants writes its partial results on SIGINT. With under a minute left, the tool does not
  start and the verdict is `error`. A tool that leaves no result file also gives `error`. Each
  tool has its own per-mutant time limit.
- **mutmut results.** They are read from `mutants_dir`, `mutants` unless `[tool.mutmut]` in
  `pyproject.toml` (or `[mutmut]` in `setup.cfg`) sets another path, relative to `root`. A release
  reads the `<file>.py.meta` of each Python file that exists under `source_paths`. Other files
  that mutmut copies, and the metas of sources that left the configuration, are ignored.
  mutmut skips a mutant that a meta already scored, so the run deletes `mutants_dir` first. A
  `mutants_dir` outside the project, the project itself, one that holds tracked files, or one
  whose tracked files git cannot list is an `error` and is never deleted.
- **`command`.** It replaces the tool's command and runs with `bash -c` in `root`. The changed
  files and the sources their tests cover arrive in `$CIWF_MUTATION_FILES` (JSON), the Rust patch in
  `$CIWF_MUTATION_DIFF`, and the cargo-mutants output directory in `$CIWF_MUTATION_OUT`. Leave the
  tool's usual result behind: `mutants.out/outcomes.json` (cargo-mutants)
  or `mutants_dir` (mutmut). Read file names from the
  variable and never write them into the command.

## The score

The score is `(killed + timed out) / (killed + timed out + survived)`, in percent, over the
mutants this run tried. In `pr` mode those mutants sit on the change and the code its tests cover. The score leaves out
unviable and uncompilable mutants, and mutants the tool ignored. A mutant that no test reaches
(mutmut "no tests") counts as survived.

The job summary lists up to 50 survivors as `path:line` and mutation. The first 10 also appear as
warning annotations. For mutmut the mutation is the mutant's name, and the line comes from its
source span. Run `mutmut show <name>` for the diff.

`verdict` is one of:

- `pass`: the run scored, and the gate (if set) accepts the score.
- `fail`: `gate` is true and the score is under `min-score` (default 80).
- `error`: no usable run. The tool exited with an unexpected code, left no result, or left a file
  that is not its report. An example is a mutmut meta without its
  exit codes. A step before it can also fail (changed-files, setup-ci). That does not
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
| `tool` | string | required | cargo-mutants or mutmut. |
| `mode` | string | `auto` | pr: the pull request's changes and the code its tests cover. release: the whole project. auto: pr on pull_request. Other events need pr or release. merge_group is refused. |
| `command` | string | `""` | Replaces the tool's command, run with bash -c in root. The changed files are in $CIWF_MUTATION_FILES (JSON), the Rust diff in $CIWF_MUTATION_DIFF, and the cargo-mutants output directory in $CIWF_MUTATION_OUT. The command must leave the tool's usual result file (docs/mutation.md). |
| `timeout-minutes` | number | `0` | Job timeout. The tool gets what is left of it at launch, less 5 minutes. 0 means 15 for pr and 180 for release. |
| `gate` | boolean | `false` | true fails the job when the verdict is fail or error. false (the default) only reports. |
| `min-score` | number | `80` | With gate, the lowest accepted mutation score in percent. Ignored without gate. |
| `root` | string | `.` | Project directory, relative to the repository root. The tool runs there. |
| `setup` | string | `{}` | JSON object of actions/setup-ci inputs, for example {"tools": "node@24"}. Provide the toolchain the tool needs: Rust for cargo-mutants, uv for mutmut. |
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
