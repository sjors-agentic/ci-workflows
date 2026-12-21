# mutation.yml

Mutation testing with the project's own tool: cargo-mutants, Stryker (JS and TS) or mutmut
(Python). On a pull request it mutates only the diff. On a schedule it mutates the whole project
with a longer time box. It reports a mutation score and lists the mutants the tests did not kill.
It reports only: no job fails because mutants survived, unless the caller sets `gate`.

```yaml
# .github/workflows/mutation.yml in the caller
on:
  pull_request:
    # Mutation runs the suite once per mutant. Start it only for files it mutates.
    paths:
      - "crates/**/*.rs"
      - "Cargo.lock"
  schedule:
    - cron: "17 2 * * *"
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

`mode: auto` (the default) picks `pr` on `pull_request` and `nightly` on `schedule`. On any other
event, such as `workflow_dispatch`, set `mode`. The workflow refuses a `merge_group` event in every
mode. Do not make the job a branch-protection check: it is slow, and a report-only job has nothing to
enforce.

## What each tool runs

| Tool | `pr` | `nightly` |
|---|---|---|
| cargo-mutants | `cargo-mutants mutants --in-diff <git diff of the changed .rs files>` | the whole workspace |
| Stryker | `stryker run --mutate <changed files>` | `stryker run --incremental`, with the state cached |
| mutmut | `mutmut run <name globs of the changed modules>` | `mutmut run`, with `mutants/` cached |

The changed files come from [actions/changed-files](../actions/changed-files/README.md). A pull
request with no changed source for the tool skips the toolchain setup and the run. Its verdict is
`empty`. Two more cases give `empty`:

- The diff matches no cargo-mutants mutant, such as a comment-only change.
- The tool cannot name any changed file: a Stryker file name with a comma, or a mutmut module
  name with `*`, `?` or `[`. The summary lists those files.

- **Cargo workspaces.** With `root` set to a workspace member, the diff names files relative to the
  workspace root, as cargo-mutants does. The survivors' locations use the same base.
- **mutmut.** A changed `pkg/__init__.py` selects the package's own mutants, not those of its
  submodules.

- **Versions.** cargo-mutants comes through taiki-e/install-action, which checks the release
  checksum. Stryker runs through `npx` at an exact version, with every `@stryker-mutator/*`
  plugin in the project's `package.json` at that version. Stryker loads plugins from the directory
  that holds its core. mutmut runs as
  `uv run --with mutmut==<version>` inside the project's environment. Renovate moves each pin.
- **Project setup.** The project configures its own tool: `stryker.config.json` with a test
  runner, or `[tool.mutmut]` in `pyproject.toml`. `setup` goes to setup-ci. Give it the toolchain
  (Rust, node or uv) and the directories to install.
- **Time box.** `timeout-minutes` sets the job timeout: 15 for `pr`, 180 for `nightly`. Checkout,
  setup and cache restore run first. The tool gets what is left of the timeout, less 5 minutes,
  then receives SIGINT. The run scores what finished and the summary says so. cargo-mutants writes
  its partial results on SIGINT. With under a minute left, the tool does not start and the verdict
  is `error`. A tool that leaves no result file also gives `error`. Each tool has its own
  per-mutant time limit.
- **Stryker config.** Stryker runs with a generated copy of the project's config. It is the
  `stryker.config.*` file Stryker would find, with two changes. The JSON report goes to a path the
  workflow chooses, so a `jsonReporter.fileName` in the project does not matter. `thresholds.break`
  is unset. Otherwise Stryker exits 1 after writing its report when the score is under it.
  `gate` and `min-score` decide instead.
- **Nightly state.** Stryker's incremental file and mutmut's `mutants/` directory restore from the
  newest cache. The cache key holds the project `root` and the tool version. Two roots, or two
  versions, never share state. Only a trusted run saves it: `schedule`, or `push` to the default
  branch. cargo-mutants keeps no state. `cache: false` turns the state cache off. It also stops
  setup-ci saving. mutmut scores only modules that exist in the checkout. A deleted module's
  restored results do not count.
- **`command`.** It replaces the tool's command and runs with `bash -c` in `root`. The changed
  files arrive in `$CIWF_MUTATION_FILES` (JSON), the Rust diff in `$CIWF_MUTATION_DIFF`, and
  the cargo-mutants output directory in `$CIWF_MUTATION_OUT`. Leave the tool's usual result behind:
  `mutants.out/outcomes.json` (cargo-mutants), `reports/mutation/mutation.json` (Stryker) or
  `mutants/` (mutmut). The Stryker report is read from `reports/mutation/mutation.json`. Read file
  names from the variable and never write them into the command.

## The score

The score is `(killed + timed out) / (killed + timed out + survived)`, in percent, over the
mutants this run tried. In `pr` mode those mutants sit on the changed code. The score leaves out
unviable and uncompilable mutants, and mutants the tool ignored. A mutant that no test reaches
(Stryker `NoCoverage`, mutmut "no tests") counts as survived.

The job summary lists up to 50 survivors as `path:line` and mutation. The first 10 also appear as
warning annotations. For mutmut the mutation is the mutant's name, and the line comes from its
source span. Run `mutmut show <name>` for the diff.

`verdict` is one of:

- `pass`: the run scored, and the gate (if set) accepts the score.
- `fail`: `gate` is true and the score is under `min-score` (default 80).
- `error`: no usable run. The tool exited with an unexpected code, left no result, or left a file
  that is not its report. A step before it can also fail (changed-files, setup-ci). That does not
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
| `mode` | string | `auto` | pr: the diff. nightly: the whole project. auto: pr on pull_request and nightly on schedule. Other events need pr or nightly. merge_group is not allowed. |
| `command` | string | `""` | Replaces the tool's command, run with bash -c in root. The changed files are in $CIWF_MUTATION_FILES (JSON), the Rust diff in $CIWF_MUTATION_DIFF, and the cargo-mutants output directory in $CIWF_MUTATION_OUT. The command must leave the tool's usual result file (docs/mutation.md). |
| `timeout-minutes` | number | `0` | Job timeout. The tool gets what is left of it at launch, less 5 minutes. 0 means 15 for pr and 180 for nightly. |
| `gate` | boolean | `false` | true fails the job when the verdict is fail or error. false (the default) only reports. |
| `min-score` | number | `80` | With gate, the lowest accepted mutation score in percent. Ignored without gate. |
| `root` | string | `.` | Project directory, relative to the repository root. The tool runs there. |
| `cache` | boolean | `true` | Cache the incremental state of Stryker and mutmut. Only trusted nightly runs save it. false also stops setup-ci saving. |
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
