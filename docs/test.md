# test.yml

Runs one test runner over an `os` by shard matrix. Each leg checks out the caller, and this
repository at `job.workflow_sha` into `.ci-workflows/` (listed in `.git/info/exclude`). It then
runs [actions/setup-ci](../actions/setup-ci/README.md) with the `setup` JSON, and
[actions/test](../actions/test/README.md) on its shard.

```yaml
jobs:
  rust:
    needs: plan
    if: ${{ !cancelled() && needs.plan.result == 'success' && fromJSON(needs.plan.outputs.lanes).rust }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      runner: nextest
      shards: 3
      features: all-features
      doctests: true
      setup: '{"tools": "rust@1.100.1"}'
```

- **Shards.** `shards` (1 to 16) gives each OS the legs `1/n` to `n/n`. Set it from a
  measurement of the suite, not by default (design §5.1).
- **Fail fast.** `fail-fast-events` lists the events on which the first failed leg cancels the
  other legs. The default `["merge_group"]` does so in the merge queue, where one failed shard
  already ejects the group ([test-tiers.md](test-tiers.md#stages)). Pass `'[]'` to run every leg to
  the end on every event, which an OS or version matrix may need.
- **Runners.** `runs-on` (a label or JSON, default `ubuntu-latest`; a private repository passes
  `vars.CI_RUNNER`) runs the `ubuntu-latest` legs. Other `os` entries run on that hosted image. A leg on a pool runner gets
  `pool-timeout-minutes` (45), which includes the wait for a slot; a hosted leg gets
  `timeout-minutes` (30).
- **Caches.** setup-ci owns them, under table T4 of the design. It runs rust-cache on hosted
  runners and the host's sccache on the pool, and it saves only on trusted events. For runner `go`, the leg saves
  the Go build cache after the tests on the same gate.
- **Tools.** For runner `nextest` the leg adds `cargo-nextest` to setup-ci's `cargo-tools`, and
  `cargo-llvm-cov` with coverage.
- **Build once, run many.** `artifact` downloads a build artifact to `$RUNNER_TEMP/ciwf-artifact`
  first. With runner `nextest`, the leg runs the `archive` file in it
  (`nextest-archive.tar.zst`) instead of compiling. Use it when compiling the tests takes longer
  than running them.
- **Codecov.** A reusable workflow whose job asks for `id-token: write` fails to start in a caller
  that does not grant it, so test.yml never asks. With `coverage` set, each leg uploads
  `coverage-<id>`; a [codecov.yml](codecov.md) job sends them.
- **Result.** The `failed` output is `true` unless every leg succeeded. The caller's `ci-gate`
  sees the call's result. One failed or cancelled leg makes it `failure` or `cancelled`. A skipped
  call that the plan selected fails the gate with `selected, result skipped`.

`dry-run` is for the self-test. A failing test step then leaves the leg green, and `failed`
still reports it. It needs one leg: `shards: 1` and one `os`.

## Inputs by example

```yaml
    with:
      runner: pytest
      shards: 3
      durations: 20                 # slowest tests in the summary; JUnit baseline on the default branch
      xdist: auto                   # pytest -n auto --dist load, inside each shard
      xdist-dist: loadgroup
      flaky: report                 # retries on merge_group only
      quarantine: exclude           # skip tests marked quarantine
      affected: auto                # vitest and playwright: pull requests run what changed
      heavy-tier: ${{ needs.plan.outputs.heavy == 'true' }}
```

- **Durations.** Every runner already writes JUnit with a `time` per test. The summary lists the
  `durations` slowest. A trusted default-branch run (a push to it, or a schedule) also uploads
  `junit-<id>` while the tests pass, so a later report has a baseline. `durations: 0` turns both
  off. See [actions/test](../actions/test/README.md#timings-retries-quarantine-changed-only-runs)
  for the other runners' flags.
- **Xdist.** Sharding picks the files of each job first. Then xdist spreads that subset over the
  CPUs of the runner. `loadgroup` keeps the tests of one `xdist_group` on one worker. Use it for
  tests that share a resource. Coverage keeps working with pytest-cov. The repository needs `pytest-xdist`.
- **uv bytecode.** test.yml passes `uv-compile-bytecode` to setup-ci and the test step, and both
  set `UV_COMPILE_BYTECODE=1` unless the runner sets it, so `uv sync` byte-compiles. Pass
  `uv-compile-bytecode: false` to turn it off. setup-ci on its own leaves uv's default.

### Flaky tests

`flaky` is a stopgap, not a way to live with a flaky test:

- It retries on `merge_group` only. On a pull request it is forced off with a notice, so the author
  sees the flake. The runner also gets a zero-retry flag (`--retries 0`, `--reruns 0`,
  `--retry 0`, `--retries=0`), so a retry count in the repository's own config cannot apply.
  pytest gets `--force-reruns 0`, which also beats a `@pytest.mark.flaky(reruns=N)` marker.
  A per-test setting in vitest (`{ retry: 2 }`) or Playwright (`test.describe.configure`) still beats
  the flag. So the run is watched, and any retried test fails the step. Otherwise the author
  would never see the flake.
- The step summary lists every retried test, with a note that each needs a bead, however many
  there are and whatever `junit` says. The `flaky` output of actions/test holds the same list.
- `fail` fails the step when any test was retried, for a nightly flake hunt. For vitest and
  Playwright it also fails when their retry report is absent, unreadable or the wrong shape.
  Examples are a vitest report without its closing line and a Playwright document without `suites`.
  A retried pass would otherwise go unseen. The same rule applies when `flaky` was forced off.
- nextest, pytest, gotestsum, vitest and Playwright retry per test. bun and `custom` do not.
- Runner `go` rejects `coverage` together with `flaky`, on every event. Each gotestsum rerun
  writes the cover profile again. The profile then holds only the last run.

### Quarantine

- Mark a test: a nextest filterset in a file (`quarantine-file`), a `quarantine` pytest marker, or
  an `@quarantine` tag in the title for vitest and Playwright. Give each a bead in the reason.
- `exclude` in the gate run, `only` in a nightly run, `include` to run everything.
- The summary lists the quarantined tests in every mode, `include` too, so tagged tests that still
  run stay visible. It prints no section when nothing is tagged. Each run pays one listing command
  (`pytest --collect-only`, `vitest list`, `playwright test --list`, `cargo nextest list`). The
  listing reads the same config as the run: `-c`/`--config` in `args` is passed on (pytest also
  `--config-file` and `--rootdir`).
- The listing needs the default command. With `command` set, no runner lists quarantined tests, so a
  wrapper script is never run a second time. The quarantine filter of `exclude` and `only` still applies.
- With `quarantine: only`, nextest skips `doctests` and prints a notice: `cargo test --doc` has no
  filterset, so an unrelated doctest would fail a quarantine run.
- Without a configured quarantine the input does nothing.

### Changed-only runs

`affected: auto` applies to pull requests only, for vitest (`--changed`), Bun (`--changed`, Bun
1.3.13 or later) and Playwright (`--only-changed`). The merge queue, pushes, schedules and the heavy
tier run everything. pytest, nextest and go have no native mode. They run everything and print a
notice. For pytest and nextest, pass the package arguments of [actions/affected](affected.md) in
`args`. Go returns import paths in `packages` and leaves `args` empty, so the Go run still covers `./...`.

With `affected: auto`, neither `args` nor `command` may hold `--changed` (vitest, Bun) or
`--only-changed` (Playwright): the run fails. The action adds the flag itself and withholds it on a full run, and a
second flag would still narrow that run. Set `affected: off` to choose the selection yourself.

vitest and Bun follow the module graph: they select the tests whose imports reach a changed file.
A test that opens a fixture, reads a JSON file with `fs` or compares a snapshot does not import it.
So when the pull request's diff (`base...HEAD`) holds a file that is not a script, the run selects
every test and prints a notice. Scripts are `.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs` and
`.cjs`. A test can also spawn a script (`bun scripts/lint.ts`) without importing it.
So a changed entry-point script selects every test too. An entry point sits under `bin/` or
`scripts/`, has the executable bit, or starts with a shebang line. Otherwise changed-only follows
imports alone. A test that spawns another script without importing it runs only in the full
suites: the merge queue, the nightly and the RC. To opt such a script in, move it under `bin/` or
`scripts/`, or give it a shebang line. The diff covers the whole repository, not only `working-directory`. The run also selects
every test, with a notice, in these cases:

- `git diff` fails, or the checkout lacks the base commit.
- Bun is older than 1.3.13.
- The Bun run has a shard.
- `command` starts with anything but `bun` (`npx`, `bunx`). The action cannot read the Bun version
  through another launcher.

Playwright checks the base commit only. Its `--only-changed` selects changed test files, not changed
application code, so it narrows little. When `affected` is `auto`, test.yml fetches full history.
The base commit must be present.

## Routing

`runs-on` is a best-effort choice of runner. The pool image has `uv`, `node` and `pnpm`,
`rustup`, `go`, `just`, `sccache` and `gh`. Nothing in these inputs assumes root or a writable
`/usr/local`.

A job that needs steps of its own (a selection script, an xvfb group, a ratchet) calls setup-ci
and actions/test from its own steps instead, because a reusable workflow cannot take steps.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `runner` | string | required | nextest, pytest, vitest, bun, go, playwright or custom. |
| `command` | string | `""` | Replaces the runner's default command (custom - the whole command, with {k} and {n}). |
| `args` | string | `""` | Extra arguments for the runner. |
| `os` | string | `["ubuntu-latest"]` | JSON list of runner images. ubuntu-latest legs use runs-on instead. |
| `shards` | number | `1` | Number of shards, 1 to 16. Set it from a measurement (design §5.1). |
| `fail-fast-events` | string | `["merge_group"]` | JSON list of events, for example ["merge_group"]. On them, one failed leg cancels the other legs. [] runs every leg. |
| `shard-strategy` | string | `native` | native or hash (actions/test). |
| `setup` | string | `{}` | JSON object of actions/setup-ci inputs, for example {"install-dirs": [".", "ui"], "tools": "rust"}. cargo-nextest (and cargo-llvm-cov with coverage) are added for runner nextest. |
| `junit` | string | `summary` | summary, artifact or off. |
| `coverage` | string | `off` | off, lcov or cobertura. |
| `coverage-upload` | string | `artifact` | artifact: each leg uploads coverage-<id>. codecov: the same artifacts, for a codecov.yml job (it needs id-token: write, which this workflow never requests). |
| `doctests` | boolean | `false` | nextest only - also run cargo test --doc on shard 1. |
| `features` | string | `""` | nextest only - all-features, or a comma list of Cargo features. |
| `artifact` | string | `""` | Name of a build artifact to download before testing, for example a nextest archive. |
| `archive` | string | `nextest-archive.tar.zst` | nextest with artifact - the archive's file name inside the artifact. |
| `working-directory` | string | `.` | Directory to test in, relative to the repository root. |
| `durations` | number | `20` | List the N slowest tests in the step summary. On trusted default-branch runs, a positive N also uploads JUnit for test-report. 0 turns both off. |
| `flaky` | string | `off` | off, report or fail. Per-test retries, on merge_group only. The summary lists every retried test. A retry is a stopgap; each test needs a bead. |
| `retries` | number | `2` | Retries per failing test when flaky is not off, 1 to 10. |
| `quarantine` | string | `include` | include (run everything), exclude or only. nextest needs quarantine-file; pytest, vitest and playwright use the quarantine marker or the @quarantine tag. |
| `quarantine-file` | string | `""` | nextest only - a file holding the filterset of the quarantined tests, relative to working-directory. |
| `affected` | string | `off` | off, or auto. On a pull request, vitest, bun and playwright run only what changed since the base sha; vitest and bun run everything when a changed file is not a script (.ts, .js and the like), playwright has no such check. merge_group, push, schedule and the heavy tier run everything. |
| `exact-head` | string | `auto` | auto, true or false. true checks out the PR head commit, not the merge commit, so a release PR's evidence names the exact head rc-gate certifies. auto does that for a release-please PR from this repository (head branch release-please--*, not a fork). Events other than pull_request ignore it. |
| `heavy-tier` | boolean | `false` | Pass needs.plan.outputs.heavy on a heavy-tier lane; affected is then off. |
| `xdist` | string | `off` | pytest only - off, or auto for pytest -n auto --dist <xdist-dist> (needs pytest-xdist). |
| `xdist-dist` | string | `load` | pytest only - load, loadgroup, loadscope or worksteal. |
| `uv-compile-bytecode` | boolean | `true` | true exports UV_COMPILE_BYTECODE=1 in setup-ci and the test step, unless the runner already sets it. |
| `name` | string | `""` | Artifact name prefix (actions/test name). Set it when a caller calls test.yml twice with one runner. |
| `runs-on` | string | `"ubuntu-latest"` | JSON runs-on, a JSON string or label list. A private repository passes vars.CI_RUNNER (docs/plan.md#runners). Used for the Linux legs. |
| `timeout-minutes` | number | `30` | Job timeout on hosted runners. |
| `dry-run` | boolean | `false` | Self-test only. A failing test step does not fail the leg; the failed output still reports it. |
| `pool-timeout-minutes` | number | `45` | Job timeout when runs-on is a pool runner; it includes the wait for a slot (design §20.7). |

#### Outputs

| Output | Description |
|---|---|
| `failed` | true unless every leg succeeded (with dry-run, when a test step failed). |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
