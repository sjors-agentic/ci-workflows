# actions/setup-ci

One setup step for a CI job. It installs the tools through mise, installs the project from its
lockfiles, and restores the caches. It saves a cache only on a trusted run.

```yaml
steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with: {persist-credentials: false}
  - id: setup
    uses: sjors-agentic/ci-workflows/actions/setup-ci@<40-hex> # vX.Y.Z
    with:
      install-dirs: '[".", "ui"]'
      install-args: --all-packages
  - run: task test
```

The job needs `permissions: contents: read`. The action takes no secrets.

## Steps

1. **Plan.** `pool` is `true` when `runner.environment` is `self-hosted` and `/pool-cache`
   exists. `may-save` follows table T4 of the v2 design (below). The plan also reads the lockfiles
   in each `install-dirs` entry to pick the cache families.
2. **mise.** `jdx/mise-action` v5.6.2 with mise 2026.12.12 installs the repository's `mise.toml`
   (all of it, or the `tools` subset). A repository without a `mise.toml` passes `mise-toml`, or
   `tools` entries with versions (`node@24.24.0 uv@0.13.16`), which become the config. The written
   `mise.toml` goes in `.git/info/exclude`. With a `mise.lock`, the plan exports `MISE_LOCKED=1`.
3. **Cargo target guard.** setup-ci fails when `CARGO_TARGET_DIR` or `CARGO_BUILD_TARGET_DIR`
   points outside `$GITHUB_WORKSPACE`. It then runs `cargo metadata --offline --no-deps` in each
   install-dir with a `Cargo.toml`. It fails when `target_directory`, with its symlinks
   resolved, is outside the workspace. Cargo's answer includes `[build] target-dir` from
   `.cargo/config.toml`. The resolved path exposes a symlinked `target/`. sccache shares
   compiler output, so no job needs a shared target directory.
4. **pnpm.** When a `pnpm-lock.yaml` exists and mise put no `pnpm` on `PATH`,
   `pnpm/action-setup` v6.1.1 installs it with `standalone: true`, at the `packageManager`
   version.
5. **Cargo tools.** `taiki-e/install-action` v2.91.3 installs `cargo-tools`.
6. **Keys and restore.** Each family restores with `actions/cache/restore` v6.1.0, on hosted
   runners only.
7. **rust-cache.** `Swatinem/rust-cache` v2.9.3 runs on hosted Linux, macOS and Windows, with
   `prefix-key: ciwf-v1`, `save-if` from `may-save` and `cache-on-failure: false`. On the pool,
   the image's sccache serves Rust instead.
8. **Install** (`install: auto`), per install-dir: `pnpm install --frozen-lockfile`,
   `bun install --frozen-lockfile`, `npm ci`, `uv sync --locked <install-args>` and
   `go mod download`.
9. **System packages.** On hosted Linux, `sudo apt-get install --no-install-recommends`. On the
   pool, each package must already be in the image, or the step fails with
   `setup-ci needs a hosted runner (...); route this job to ubuntu-latest`.
10. **Playwright.** `playwright install --with-deps <browsers>` on hosted runners, with the
    browser cache keyed on the Playwright version. On the pool it fails with the routing error.
11. **Save.** A separate `actions/cache/save` step per family, gated on
    `may-save == 'true'` and on a missed exact key. `uv cache prune --ci` runs before the uv save.
12. **Report.** A table in the step summary, and the `cache-report` output.

## Who saves (T4)

`may-save` is `true` only for:

- `push` to the default branch;
- `schedule`;
- `merge_group` on the pool. A hosted merge group never saves: GitHub scopes its cache to the
  `gh-readonly-queue/*` branch, so no later run reads it.

Pull requests, tags, `release`, `workflow_dispatch`, other branches, forks, Dependabot and
`pull_request_target` never save. No input turns a save on for them.

- `cache-save: auto` (the default) saves on the events above.
- `cache-save: trusted` is the same as `auto`.
- `cache-save: never` turns every save off.

mise-action gets `cache_save: <may-save>`, and rust-cache gets `save-if: <may-save>`.

## Cache keys

Every key but the Go build cache's is
`ciwf-v1-<family>-<runner.os>-<runner.arch>-<toolchain>-<lockfile hash>[-<cache-key>]`:

| Family | Path | Toolchain hash of | Lockfiles |
|---|---|---|---|
| `uv` | `uv cache dir` | `uv --version`, `python3 -VV` | `uv.lock` |
| `pnpm` | `pnpm store path` | `node --version`, `pnpm --version` | `pnpm-lock.yaml` |
| `npm` | `npm config get cache` | `node --version`, `npm --version` | `package-lock.json` |
| `bun` | `~/.bun/install/cache` | `bun --version` | `bun.lock`, `bun.lockb` |
| `go-mod` | `go env GOMODCACHE` | `go env GOVERSION` | `go.mod`, `go.sum` |
| `go-build` | `go env GOCACHE` | `go env GOVERSION` | `go.mod`, `go.sum` |
| `playwright` | `~/.cache/ms-playwright` | the Playwright version | the browser list |

- The lockfile hash covers that family's lockfiles in every install-dir.
- The download stores (`uv`, `pnpm`, `npm`, `bun`, `go-mod`) restore from the newest entry with
  the `ciwf-v1-<family>-<os>-<arch>-` prefix after a miss. A content-addressed store can start
  from an older lockfile safely.
- The Go build cache has its own key,
  `ciwf-v2-go-build-<os>-<arch>-ns<length>-<cache-key>-<toolchain>-<lockfile hash>-<YYYYMMDD>`
  (`ns0--` without a `cache-key`). The namespace comes before the toolchain, so no restore prefix
  reaches another `cache-key`. The key ends in the UTC day, so the first trusted run of a day can
  save a fresh entry. After a miss it restores the latest earlier day of the same lockfiles, else of
  the same Go version ([docs/caching.md](../../docs/caching.md#go)).
- The Playwright browsers have no prefix restore.
- A non-empty `cache-key` turns the prefix restore off, so `cache-key: cold-<run id>` forces
  every family to miss. The Go build cache still restores earlier days of the same `cache-key`.

## Go build cache

A composite action has no post step, so setup-ci cannot save `GOCACHE` after your build. setup-ci
restores it. Save it yourself after the build, on the same gate:

```yaml
  - run: go build ./... && go test ./...
  - if: ${{ steps.setup.outputs.may-save == 'true' && steps.setup.outputs.go-build-key != '' && steps.setup.outputs.go-build-hit != 'true' }}
    uses: actions/cache/save@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
    with:
      path: ${{ steps.setup.outputs.go-build-path }}
      key: ${{ steps.setup.outputs.go-build-key }}
```

The download stores are complete after the install, so setup-ci saves them itself.
rust-cache and mise save through their own steps.

## Python bytecode

`uv-compile-bytecode` (default `false`; `test.yml` sets it to `true`) exports `UV_COMPILE_BYTECODE=1` for the job, so `uv sync` and
a later `uv run` byte-compile what they install and the test run skips compiling each import. A
`UV_COMPILE_BYTECODE` already set on the runner wins.

## Pool runners

On the pool, the image points sccache, uv, pnpm and Go at host caches per org and per class.
There, setup-ci:

- runs no GitHub cache step;
- skips rust-cache;
- exports `UV_LINK_MODE=copy`;
- in a job with a `Cargo.toml` and `rust-cache` other than `none`, exports `RUSTC_WRAPPER=sccache`
  when the image has sccache and `RUSTC_WRAPPER` is unset. It never changes the image's
  `SCCACHE_DIR`. When `may-save` is false it also exports `SCCACHE_LOCAL_RW_MODE=READ_ONLY`.
  The job then reads the host cache and adds nothing to it. actions/test writes `sccache --show-stats`
  to the step summary after the tests.

A Rust caller therefore keeps no cache-plan, rust-cache or sccache steps of its own.

`pool-class` is the image's `CIWF_POOL_CLASS` when set. Otherwise the container's CPU quota
decides: 4 CPUs or more is `heavy`, fewer is `light`. A runner cannot read the labels of its job,
so the quota stands in for `pool-x86-large`. This repository's self-test runs on GitHub-hosted
runners only, so no test covers the pool paths.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the action's inputs and outputs; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `tools` | string | `""` | Empty installs everything in mise.toml. A space list installs that subset. Without a mise.toml, name@version entries become the config. |
| `mise-toml` | string | `""` | Inline mise.toml, for a repository without one. |
| `install` | string | `auto` | auto: pnpm, bun, npm, uv sync or go mod download, from the lockfiles in each install-dir. none: no project install. |
| `install-args` | string | `""` | Extra arguments for `uv sync --locked`, for example --all-packages. |
| `install-dirs` | string | `["."]` | JSON array of directories with lockfiles, relative to the repository root. |
| `uv-compile-bytecode` | string | `false` | true exports UV_COMPILE_BYTECODE=1 for the job, so uv byte-compiles what it installs. The runner's own value wins. test.yml turns it on. |
| `cargo-tools` | string | `""` | taiki-e/install-action tool list for CI-only cargo binaries, for example cargo-nextest,cargo-llvm-cov. |
| `rust-cache` | string | `auto` | auto: Swatinem/rust-cache on hosted runners, the host's sccache on the pool. rust-cache: the same. none: no Rust cache. |
| `cache-key` | string | `""` | Added to every cache key. A non-empty value also turns off the restore prefix, so it starts a separate cache. |
| `cache-save` | string | `auto` | auto, trusted or never. README.md, "Who saves (T4)", lists the events each value saves on. |
| `system-packages` | string | `""` | apt packages, space or comma separated. Installed on hosted Linux; on the pool each must already be in the image. |
| `playwright` | string | `""` | Playwright browsers to install (for example chromium). Hosted runners only. |

#### Outputs

| Output | Description |
|---|---|
| `pool` | true on the self-hosted pool (runner.environment self-hosted and /pool-cache present). |
| `pool-class` | light, heavy or none. |
| `may-save` | true when this job may write caches (T4). Gate any later cache save on it. |
| `cache-hit` | true when every cache that ran hit its exact key. |
| `tools` | JSON object of the mise tool versions. |
| `cache-report` | JSON: {"may_save", "pool", "restore_s", "save_s", "caches": {family: {"key", "hit": hit\|partial\|miss\|off, "saved", "size"}}}. |
| `go-build-key` | The Go build cache key, for the caller's save step after its build. Empty when there is no Go or on the pool. |
| `go-build-path` | The Go build cache directory (GOCACHE). |
| `go-build-hit` | true when the Go build cache restored its exact key. |

<!-- interface:end -->
