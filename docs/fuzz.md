# fuzz.yml

Time-boxed fuzzing with a standard engine per language. One job per target. It is for the
heavy tier or the nightly workflow ([test-tiers.md](test-tiers.md)), never a pull request check.
It refuses `pull_request`, `pull_request_target` and `merge_group`: the verdict is `error` and no
target runs. It needs `contents: read` and no secrets.

| Engine | Tool | Language | Targets |
|---|---|---|---|
| `rust` | `rust-harness: bolero` (default): cargo-bolero 0.13.5 on libFuzzer, nightly Rust | Rust | each `#[test] fn` that calls `bolero::check!` |
| `rust` | `rust-harness: cargo-fuzz`: cargo-fuzz 0.13.2 (libFuzzer), nightly Rust, `arbitrary` in your harness | Rust | each `[[bin]]` of a `fuzz/Cargo.toml` |
| `atheris` | atheris 3.1.0 (libFuzzer) | Python | each file that calls `atheris.Setup` |
| `go` | `go test -fuzz` | Go | each `func FuzzX(f *testing.F)` in a `_test.go` file |
| `jazzer` | jazzer.js 4.0.0 (libFuzzer) | JavaScript | each `*.fuzz.js`, `*.fuzz.cjs` or `*.fuzz.mjs` file that exports `fuzz` |
| `schemathesis` | schemathesis 4.36.4, through `uvx` | any service with an OpenAPI or GraphQL schema | the one service you start |

## Call it

```yaml
# .github/workflows/nightly.yml (the schedule and dispatch job)
  fuzz:
    if: ${{ github.event_name == 'schedule' || github.event_name == 'workflow_dispatch' }}
    permissions:
      contents: read
    uses: sjors-agentic/ci-workflows/.github/workflows/fuzz.yml@<40-hex> # vX.Y.Z
    with:
      engine: rust
      seconds-per-target: 600
      runs-on: ${{ vars.CI_RUNNER || 'ubuntu-latest' }}
```

A target list instead of discovery, a second engine and a service:

```yaml
    with:
      engine: go
      targets: '["pkg/parse:FuzzParse", "FuzzDecode"]'
```

```yaml
    with:
      engine: schemathesis
      command: ./bin/server --port 8000
      schema: http://127.0.0.1:8000/openapi.json
      seconds-per-target: 300
```

`targets` takes an id or a unique name. The id is `<dir>:<name>` for rust and go (`<name>`
alone at the root; a bolero `<dir>` is the Cargo package), and a path under `root` for atheris and jazzer. A target that matches
nothing is an `error`, not a skip. `auto` finds every target the table lists.

## Rust with bolero

[bolero](https://camshaft.github.io/bolero/) is one harness for property tests on a pull request and
fuzzing at night. Add it and a `fuzz` profile, which `cargo bolero` builds with:

```toml
# Cargo.toml
[dev-dependencies]
bolero = "0.13"

[profile.fuzz]
inherits = "dev"
opt-level = 3
incremental = false
codegen-units = 1
```

```rust
#[test]
fn fuzz_parse() {
    bolero::check!().with_type().for_each(|input: &Vec<u8>| {
        let _ = my_crate::parse(input);
    });
}
```

- **Pull request.** The caller's `cargo test` (or [test.yml](test.md)) runs the harness on stable Rust.
  bolero's default engine replays the committed `__fuzz__/<test>/corpus` and `crashes`. Then it
  generates random inputs for one second. Set the budget in the `[env]` table of
  `.cargo/config.toml` with `BOLERO_RANDOM_TEST_TIME_MS = "5000"` or `BOLERO_RANDOM_ITERATIONS`.
  fuzz.yml does not run on a pull request.
- **Nightly.** fuzz.yml finds each test that calls `check!`. It runs
  `cargo bolero test --engine libfuzzer --sanitizer <sanitizer> -T <seconds>s` on the pinned nightly,
  with the corpus in `actions/cache` ([Corpus](#corpus)).
- **Names.** `cargo bolero test` needs the full test path, and fuzz.yml reads `cargo bolero list` for it.
  Two tests of one package with the same fn name are an `error`: rename one.
  fuzz.yml finds tests in the source text: a `#[test]` fn whose braces hold a `check!` call, in a file or
  a package manifest that names bolero. Comments and strings do not count. A `harness = false` target
  is not found.
- **Install.** cargo-bolero has no release asset to checksum. The workflow runs
  `cargo install --locked --version 0.13.5` on the pinned nightly. Cargo checks each crate against the
  sha256 in the registry index.
- **Crash to regression test.** The artifact holds `crash-<sha1>` files. Copy each one into
  `<source dir>/__fuzz__/<name>/crashes/`. `<source dir>` holds the file with the `check!` call.
  bolero builds `<name>` from the test path. It drops a leading `test_` or `fuzz_` and a trailing
  `_test` or `_fuzz` from the fn name, and joins the module path with `__`. A `fuzz_parse` at the top
  of `src/lib.rs` gives `src/__fuzz__/parse/crashes/`. The same fn in `mod tests` gives
  `src/__fuzz__/tests__parse/crashes/`. `check!(name = "parse")` sets `<name>` yourself.
  The `files found in .../crashes` line of the job log names a temporary directory, not this one.
  `cargo test` replays the directory on every run. Put a corpus input worth keeping in
  `__fuzz__/<name>/corpus/`.
- **Kani.** Not run. bolero can drive `cargo kani` on a harness marked `#[kani::proof]`. That needs
  Kani's own installer and toolchain bundle, so it is a follow-up ([Later](#later)).

## Corpus

You commit the seed corpus. The evolving corpus lives in `actions/cache`:

- The key is `fuzz-<engine>-<target>-<hash>-<ref hash>-<run_id>`. The restore key stops before the run id.
- `<target>` and the hash come from the engine and the repository-relative target. A target keeps
  its corpus whatever else the call selects, and two roots never share one.
- New inputs go to the cache directory. The seed directory stays read-only.
  bolero has no seed directory: `cargo test` replays its committed `__fuzz__` corpus, and the nightly corpus
  starts from the cache. cargo-fuzz reads `<dir>/fuzz/corpus/<name>`, atheris and jazzer read `<root>/fuzz/corpus/<file stem>`,
  and `seed-dir` moves them. Go reads `testdata/fuzz/<Func>`.
- Every libFuzzer run restores the corpus from a cache path that carries the engine and target,
  so a different selection leaves it in place. Only a `schedule` run on the default branch saves it.
  That rule is stricter than [caching.md](caching.md#who-saves): a `push` on the default branch does
  not save. A `workflow_dispatch` run restores and never saves.
- The ref hash keeps one ref from restoring another ref's corpus, which Actions would otherwise allow
  as a fallback to the default branch's cache. A dispatch from a topic branch starts from an empty
  corpus, because only the default branch's schedule saves.
- A saving run merges the corpus first, with libFuzzer `-merge=1` through the engine's own runner
  (`cargo fuzz run`, `cargo bolero test`, atheris, jazzer.js). A failed merge leaves the corpus unsaved.
- Go has no corpus minimizer, so a Go run never saves a corpus. Go fuzzes from `testdata/fuzz`
  and its own cache for the run. Commit an input worth keeping under `testdata/fuzz/<Func>`.
- `corpus: none` or `cache: false` fuzzes from the seeds alone. Schemathesis has no corpus.

GitHub evicts a cache after 7 days without a read, and above 10 GB per repository. A nightly
schedule keeps the corpus warm. Each save adds one entry per target.

## Crashes

A crash is one of these:

- a libFuzzer `crash-`, `oom-`, `timeout-` or `leak-` file
- a new file in Go's `testdata/fuzz/<Func>`
- a committed Go seed that fails the warm-up (an `f.Add` seed has no file, so the artifact holds
  Go's output)
- a schemathesis failure (exit code 1), with its reports in the artifact. A passing run keeps none.

Each target uploads its crashes as the `fuzz-crashes-<invocation>-<target>` artifact for 30 days.
The invocation is a random id per call, so two calls in one run keep apart. The
`crashes` output lists them. With `enforce`, the call fails on a crash, and on a fuzzer that
fails without one.

Turn each crash into a regression test. Commit the input under the seed directory. For Go, commit it
under `testdata/fuzz/<Func>`, which `go test` replays on every run. For schemathesis, add the
reproduction `test_schemathesis_*.py` from the artifact. The fix and the test land together.

## Outputs

`verdict` is one of:

- `pass`
- `fail`, a crash
- `error`, a failed tool, a bad input or a refused event
- `empty`, no target found

`crashes` is a JSON array of `{target, engine, artifact, files}`. `targets-run` lists the targets
that ran to their budget or to a crash. The job summary lists each target.

The report expects a result for every target the plan lists. A target without one (a failed setup step, a
canceled job) makes the verdict `error`.

## Limits

- With `enforce: false`, a failed setup step, a bad `root` and an unsupported runner give
  `verdict: error`, and the call still passes.
- **Routing is best-effort.** cargo-bolero builds from source and runs on x86_64 and arm64. cargo-fuzz publishes a Linux binary for x86_64 only. atheris
  publishes x86_64 wheels for CPython 3.12 to 3.14. Those two fail on an arm64 runner. The
  jazzer.js addon needs glibc 2.38 and later (Ubuntu 24.04). A runner without one of these gives an
  `error`, not a skip.
- `sanitizer` applies to the Rust harnesses. atheris and jazzer.js run without a native sanitizer, and Go
  does not need one.
- The time budget excludes the build. Set `timeout-minutes` above both.
- atheris runs `uv run --with atheris==<version>` in the project's environment, with `--frozen`
  when `uv.lock` exists.
- jazzer.js runs the project's frozen install first. It then uses the `node_modules/.bin/jazzer`
  that install gives the target's package or workspace. Without one it uses the pinned
  `@jazzer.js/core`.
- A Go package under `root` may sit in a module whose `go.mod` is above `root`. The nearest
  tracked `go.mod` up to the repository root sets the Go version.
- A report job that fails before it reports returns `verdict: error` and empty lists, even with
  `enforce: false`.
- Go targets are checked with `go test -list` in the target's package. A function that the build
  excludes (a `_windows_test.go` file on Linux, a build tag) is an `error`, not a pass.
- atheris targets are files that call `atheris.Setup`, found from the Python syntax tree.
- TypeScript does not run directly. Fuzz compiled JavaScript. A repository that cannot use
  jazzer.js keeps its fast-check property tests as the fallback. jazzer.js has a Jest runner
  (`@jazzer.js/jest-runner`) and no Vitest integration.
- No input builds or generates code. A harness needs committed generated code, or a lockfile
  install that is enough.
- Each tool is pinned. cargo-fuzz and rustup-init are checked against a sha256 in the workflow.
  atheris, schemathesis, jazzer.js and cargo-bolero use exact versions (Renovate bumps them). The Rust
  nightly is a dated toolchain. Bump the checksums and `FUZZ_NIGHTLY` by hand.
- ClusterFuzzLite and OSS-Fuzz are not used. ClusterFuzzLite needs Docker and a PAT for stored
  corpora. OSS-Fuzz needs an accepted project.

## Later

- An optional `kani` input that runs `cargo kani` on bolero harnesses marked `#[kani::proof]`.
- An optional ClusterFuzzLite mode for public Rust, Go and Python parsers.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `engine` | string | required | rust, atheris, go, jazzer or schemathesis. rust runs the harness that rust-harness names. |
| `rust-harness` | string | `bolero` | engine rust only. bolero runs #[test] fns that call bolero::check!. cargo-fuzz runs the [[bin]] targets of a fuzz/Cargo.toml. |
| `targets` | string | `auto` | auto, or a JSON array of target ids or names. rust and go: "<dir>:<name>" or a unique name (a bolero dir is its Cargo package). atheris and jazzer: a file path. schemathesis has one target. |
| `seconds-per-target` | number | `300` | Time budget of each target, passed as -max_total_time, -fuzztime or --max-time. The build is not counted. |
| `sanitizer` | string | `address` | Rust sanitizer (address, leak, memory, thread or none). The other engines ignore it. |
| `seed-dir` | string | `fuzz/corpus` | Committed seed corpus, one directory per target. cargo-fuzz reads it under the project directory, atheris and jazzer under root. Go reads testdata/fuzz. bolero reads none (cargo test replays its committed __fuzz__ corpus). |
| `corpus` | string | `cache` | cache restores and saves the evolving corpus (only trusted runs save). none fuzzes from the seed corpus alone. |
| `command` | string | `""` | schemathesis only. A shell command that starts the service under test. It runs in root and is stopped after the run. Empty when the service is already up. |
| `schema` | string | `""` | schemathesis only. The OpenAPI or GraphQL schema, as a URL or a path under root. |
| `base-url` | string | `""` | schemathesis only. API base URL, required when schema is a file. |
| `root` | string | `.` | Directory to search for targets, relative to the repository root. |
| `enforce` | boolean | `true` | false reports the verdict but never fails the job. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). Routing is best-effort. A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `30` | Timeout of each target's job. It must cover the build and seconds-per-target. |
| `cache` | boolean | `true` | Restore the evolving corpus of this ref. Only a default-branch schedule run saves it (docs/caching.md). false turns it off. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass, fail (a crash or a failed check), error (a tool, an input or a refused event) or empty (no target found). |
| `crashes` | JSON array of {"target", "engine", "artifact", "files"}, one entry per target that crashed. |
| `targets-run` | JSON array of the ids of the targets that ran to the end or to a crash. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
