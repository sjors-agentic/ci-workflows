# warm-cache.yml

An opt-in guard around a cache warm-up on the default branch ([caching.md](caching.md)).

A pull request restores the caches of the default branch. lint.yml and test.yml save them on a
`push` or `schedule` there. Some repositories have no `push` trigger on `ci.yml`, and a nightly
that calls neither lint.yml nor test.yml. They never save these caches, so every pull request
compiles cold. A caller's warm workflow fixes that. On a push to the default branch, it runs the
legs of `ci.yml` that hold a Rust cache. This block skips them when a run already warmed the same
cache inputs.

Call the block twice: the probe first, then the warm legs, then the mark.

```yaml
# .github/workflows/warm-cache.yml in the caller
name: warm-cache

on:
  push:
    branches: [main]
    # The probe's inputs, in any directory, plus this file and your hash-files. A push that
    # changes nothing here would find the marker anyway, so it starts nothing.
    paths:
      - .github/workflows/warm-cache.yml
      - "**/Cargo.lock"
      - "**/Cargo.toml"
      - "**/rust-toolchain"
      - "**/rust-toolchain.toml"
      - "**/.cargo/config"
      - "**/.cargo/config.toml"
      - "**/mise.toml"
      - "**/.mise.toml"
      - "**/mise/config.toml"
      - "**/.config/mise.toml"
      - "**/.config/mise/config.toml"
      - "**/mise.lock"
      - "**/.tool-versions"
  # Optional. A new ISO week starts a new marker, so a weekly run re-warms a floating `stable`.
  schedule:
    - cron: "17 4 * * 1"

permissions: {}

# A cancelled run saves nothing, so a newer push waits for the running one.
concurrency:
  group: warm-cache
  cancel-in-progress: false

jobs:
  probe:
    uses: sjors-agentic/ci-workflows/.github/workflows/warm-cache.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read

  # A copy of ci.yml's lint job: the same workflow, pin and `with:`.
  lint:
    needs: probe
    if: ${{ needs.probe.outputs.cold == 'true' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/lint.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      languages: '["rust"]'

  # A copy of ci.yml's Rust test job.
  rust:
    needs: probe
    if: ${{ needs.probe.outputs.cold == 'true' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/test.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      runner: nextest

  # Runs only when the probe was cold and every leg passed. A skipped or failed leg skips it, and so
  # does a lint verdict other than pass (with enforce: false the lint job succeeds on a failure) or
  # a failed test leg.
  mark:
    needs: [probe, lint, rust]
    if: ${{ success() && needs.lint.outputs.verdict == 'pass' && needs.rust.outputs.failed == 'false' }}
    uses: sjors-agentic/ci-workflows/.github/workflows/warm-cache.yml@<40-hex> # vX.Y.Z
    permissions:
      contents: read
    with:
      mark: true
      key: ${{ needs.probe.outputs.key }}
```

## The legs must match ci.yml

Swatinem/rust-cache builds each cache key inside the leg, from the workflow's job id, the
toolchain, the Cargo environment and the lockfiles. setup-ci adds its `cache-key`. A warm leg must
call the same workflow as the `ci.yml` job, at the same pin, with the same `with:`. Only then does
it save the key that pull requests restore. A YAML anchor cannot reach from one workflow file
into another, so the warm legs are a copy. Change both files in the same commit.

Drift costs a cache miss, never a failure. The warm leg saves an entry that no pull request asks
for. Pull requests compile cold until the copies match again. On such a pull request, lint.yml's
`cache` output and its job summary show `miss` for `rust`.

## What the probe hashes

The marker key is `ciwf-warm-v1-<os>-<arch>-<ISO year>w<ISO week>-<digest>`. The digest covers:

- the block's own commit (`job.workflow_sha`), because a new ci-workflows release can change
  the legs' cache keys;
- the caller's warm workflow file (`github.workflow_ref`), which holds the legs' `with:`. When
  `github.workflow_ref` does not name it, the probe has no key;
- each tracked file named `Cargo.lock`, `Cargo.toml`, `rust-toolchain` or `rust-toolchain.toml`,
  at the root or in any directory;
- each tracked `.cargo/config` or `.cargo/config.toml`, at the root or in any directory;
- each mise config that setup-ci reads (`mise.toml`, `.mise.toml`, `mise/config.toml`,
  `.config/mise.toml`, `.config/mise/config.toml`), `mise.lock` and `.tool-versions`, at the root
  or in any directory;
- every tracked file that a `hash-files` pattern matches. Add the files that change a leg's
  cache key and are not on the list.

A source change keeps the Rust cache keys, so it does not start a warm-up. The caller's `push`
trigger has a `paths` filter with the same files, its own path and each `hash-files` pattern. GitHub
anchors a `paths` pattern at the repository root, so a `hash-files` pattern such as `nextest.toml`,
which also matches `.config/nextest.toml`, needs the trigger entry `"**/nextest.toml"`. A source-only push
starts no run at all. A path missing from the filter only delays the
warm-up until a push or a weekly schedule that the filter admits. The ISO week starts a
new marker each Monday (UTC), because a toolchain such as `stable` moves without a file change.

`cold` is `false` only when `actions/cache/restore` with `lookup-only` succeeds and finds the
exact marker key. The lookup step is the only step that may fail without failing the probe: a
failed lookup is cold, so the legs run. A key that cannot be computed (no git checkout, no block
commit, no workflow path) is empty, with a warning, and is cold. A probe that cannot prove the
caches warm runs the legs.

## When to mark

The mark job needs the probe and every warm leg, and runs only when all of them succeeded. A
successful lint job is not enough: with `enforce: false`, lint.yml succeeds with a `fail` or
`error` verdict. The example therefore also requires `needs.lint.outputs.verdict == 'pass'` and
`needs.rust.outputs.failed == 'false'`. Add the same check for each further leg.

## Who may save

Both calls refuse a fork, and every event but a `push` or `schedule` on the default branch. They
print an `::error::` and exit 1. A pull request, `pull_request_target`, a merge group or a
dispatch fails the probe. The legs and the mark skip with it. lint.yml and test.yml also apply
their own save rule ([caching.md](caching.md#who-saves)). A warm leg therefore saves only on the
same events.

The marker is one small file. The warm legs save the entries that a `push` CI would save: one set
per lockfile state. The warm-up adds nothing else to the 10 GB quota
([caching.md](caching.md#size-and-eviction)).

On the pool (private repositories), the legs fill the host caches. A push to the default branch
is a trusted job there, so its writes are promoted. The marker is a GitHub cache entry, which a
self-hosted runner reads and writes too.

## Self-test

`self-test-cache.yml` runs `warm-probe`, `warm-mark` and `warm-probe-again` on the nightly
schedule of the upstream repository. The second probe must report `cold: false` for the key the
mark call saved. Self-test has no `push` trigger, and the block refuses the other events and
forks. A fork's schedule therefore skips these cases.
`tests/test_warm_cache.py` covers the refusal per event and for a fork, and the key inputs. It
also covers a probe that cannot compute its key, a failed lookup step, and the mark call with
and without a key. It checks this page's example too, both its `paths` and its mark condition.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `mark` | boolean | `false` | false: the probe call, first. true: the mark call, after every warm leg passed (docs/warm-cache.md#when-to-mark); it saves `key`. |
| `key` | string | `""` | The probe's `key` output. Only the mark call reads it. |
| `hash-files` | string | `""` | More fnmatch patterns for files whose change must warm again, one per line. `*` crosses `/`. Each matches at the root and under any directory. Only the probe reads it. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER_SMALL (docs/plan.md#runners). |

#### Outputs

| Output | Description |
|---|---|
| `cold` | From the probe: true when the warm legs must run (no marker for this key, no key, or a failed lookup); false on an exact hit. |
| `key` | From the probe; pass it to the mark call. Empty when no key could be computed. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
