# Caching

lint, security, supply-chain and docs-publish restore dependency and tool caches. Only trusted
runs save them. codeql applies the same rule to CodeQL's dependency and TRAP caches. Each of these
workflows takes a `cache` input (boolean, default `true`). `cache: false` disables every GitHub cache
for that call.

[actions/setup-ci](../actions/setup-ci/README.md) applies the v2 rule (table T4 of the v2
design) to a caller's own jobs. It agrees with the table below: a merge group saves only on the
self-hosted pool. `cache-save: trusted` saves on the same events as `auto`.

## Changed in v3.11.0

Hosted merge groups save no cache. Before v3.11.0, bench, hygiene and setup-ci with
`cache-save: trusted` saved there.

## Changed in v3.3.0

On hosted runners, `merge_group` jobs in lint, security, supply-chain and docs-publish restore
only, and the `cache` output's `save` field is `false` there. Before v3.3.0 they saved. Pool
runners, bench and hygiene still save in a merge group.

- A caller that needs an earlier job's files in the same queue group should pass them as an
  artifact, not through the cache.
- Callers of lint, security, or supply-chain that check `cache.save` on hosted merge groups must
  now expect `false`.
- A cache miss only costs time. No job fails because a queue run found no cache.

## Who saves

The `Cache plan` step (`scripts/snippets/cache-plan.yml`, copied into each workflow by
`scripts/embed.py`) decides once per job:

| Event | Ref | Restores | Saves |
|---|---|---|---|
| `push`, `schedule` | the default branch | yes | yes |
| `merge_group` on the pool | the queue branch | yes | yes, into the host caches |
| `merge_group` on a hosted runner | the queue branch | yes | no (`save` is `false`) |
| `push` | any other branch | yes | no |
| `pull_request`, `workflow_dispatch` and every other event | any | yes | no |

A fork applies the
same table to its own cache namespace. A push to a fork's default branch saves into the fork's
caches. Neither the upstream repository nor its pull requests read them.

Restoring only on pull requests avoids cache churn and cache poisoning, and it matches the pool's
trusted-write rule. Each cache enforces the decision in its own way:

- `actions/cache/restore` runs first, and `actions/cache/save` runs after the checks only when the
  plan's `save` is `true`. No workflow uses the combined `actions/cache`, which saves on every
  event. `tests/test_cache.py` fails on a save step without the gate.
- setup-uv gets `save-cache: <save>`.
- `Swatinem/rust-cache` gets `save-if: <save>`.
- jdx/mise-action gets `cache_save: <save>`.
- codeql-action gets `dependency-caching: full` on the default branch's schedule, `restore` on a
  dispatch or release and `none` with `cache: false`. Its TRAP cache has no restore-only mode, so
  `trap-caching` is on only for the default branch's schedule.
- sccache gets `SCCACHE_GHA_RW_MODE=READ_ONLY` (GitHub backend) or `SCCACHE_LOCAL_RW_MODE=READ_ONLY`
  (the pool's host directory) unless the run saves.

GitHub scopes a cache to the ref that saved it. A pull request reads its own ref's caches and the
default branch's caches. It cannot read caches saved on `gh-readonly-queue/*`, so a hosted merge
group restores only. Its saves helped only later jobs and reruns of that group. In a Rust
repository they took about 160 to 270 MB of the quota per queue run. The pool's host caches have
no ref scope, so a merge group on the pool still saves there, as setup-ci does. The default
branch's caches come from a run on `push` or `schedule` there. A repository with a merge queue and
no `push` CI has two options. The nightly workflow on the default branch can save the caches that
pull requests restore. Or a [warm-cache.yml](warm-cache.md) workflow saves them on each push that
changes the cache inputs. In the nightly workflow, call each caching workflow once. The
`nightly.yml` example in the README calls lint, supply-chain and security.

The nightly workflow also runs the heavy tier ([test-tiers.md](test-tiers.md)).
[nightly-since.yml](nightly-since.md) turns the heavy tier off on a schedule with no new commit.
Keep the caching calls free of `needs: since`, so they save every night. A cache that no run reads
for 7 days is evicted (below), and a quiet week would otherwise lose it.

## What is cached

Keys hold the OS, the arch, the tool version and the lockfile hash under `root`. Each
`restore-keys` falls back to the newest entry with the same prefix. The save step reuses the key
computed at restore time, so files written during the job (`node_modules/**/package-lock.json`)
do not change it.

| Workflow | Cache | Path | Key |
|---|---|---|---|
| lint | uv (ruff, pyright, `uv sync --frozen`) | setup-uv's cache | setup-uv's key, `uv.lock`, uv, ruff and pyright versions |
| lint | prek hook environments | `~/.cache/prek` | prek version, `.pre-commit-config.yaml` |
| lint | JS package store | `~/.npm`, `~/.cache/yarn`, `~/.local/share/pnpm/store`, `~/.bun/install/cache` | node version, the package manager and its version in each lockfile's directory, `package.json`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lock` |
| lint | Go modules, build cache, golangci-lint cache | `~/go/pkg/mod`, `~/.cache/go-build`, `~/.cache/golangci-lint` | Go and golangci-lint versions, `go.mod`, `go.sum` |
| lint (`links` part) | lychee request cache | `<root>/.lycheecache`, `schedule` and `workflow_dispatch` runs without `links.online: never` | lychee version and the UTC day; an earlier day is the fallback |
| lint | Rust `target/` and registry | `Swatinem/rust-cache` for every Cargo workspace under `root` | rust-cache's key (rustc, each `Cargo.lock`, Cargo env) |
| lint | Rust compiler outputs | sccache, GitHub cache backend | sccache's content hashes |
| lint, docs-publish | mise tools | jdx/mise-action's cache | mise-action's key over its config and lock files |
| security | uv (checkov) | setup-uv's cache | uv and checkov versions |
| supply-chain | uv (pip-audit, `uv export`) | setup-uv's cache | uv and pip-audit versions, `uv.lock` |
| supply-chain | Go modules and build cache (govulncheck) | `~/go/pkg/mod`, `~/.cache/go-build` | Go and govulncheck versions, `go.mod`, `go.sum` |
| supply-chain | cargo registry (`cargo metadata`) | `~/.cargo/registry/{index,cache}`, `~/.cargo/git/db` | `Cargo.lock`, `Cargo.toml` |
| supply-chain | cargo-deny advisory database | `~/.cargo/advisory-dbs` | cargo-deny version, UTC day |
| supply-chain | ruby-advisory-db | `~/.local/share/ruby-advisory-db` | UTC day |
| codeql | build dependencies of the languages codeql-action supports | codeql-action's `dependency-caching` | codeql-action's key |

A tool version in the key means a toolchain bump starts a new entry, even with an unchanged
lockfile.

The advisory databases use a daily key. The first trusted run of a UTC day saves a new entry.
Each run fetches the day's changes on top of the restored copy. The osv-scanner, pip-audit
and govulncheck tools query their services online. `trivy config` runs with its embedded checks
(`--skip-check-update`). Neither has a local database to cache.

### Rust

- On hosted runners, `mozilla-actions/sccache-action` installs the sccache release that
  `SCCACHE_VERSION` pins, and the job sets
  `RUSTC_WRAPPER=sccache` and `SCCACHE_GHA_ENABLED=true`. rust-cache holds the registry. It also
  holds the `target/` of each workspace under `root` that `cargo metadata` finds. clippy builds
  the same workspaces.
- On the pool, the image sets `SCCACHE_DIR` to a per-org, per-class host cache. The job sets
  `RUSTC_WRAPPER=sccache` and never changes `SCCACHE_DIR`. A run that does not save sets
  `SCCACHE_LOCAL_RW_MODE=READ_ONLY`, so it reads the host cache and adds nothing to it. The job
  skips rust-cache, because the host cache holds the registry.
- Every job sets `CARGO_INCREMENTAL=0` (sccache cannot cache incremental builds),
  `CARGO_TERM_COLOR=always` and `CARGO_NET_RETRY=10`.
- `CARGO_TARGET_DIR` and `build.target-dir` are never set. `target/` stays inside the repository.
- lint runs Biome with git's ignore files (`--vcs-use-ignore-file=true`), so a restored or built
  `target/` under `root` is not linted.

### JS and TS

The package install runs offline-first: `npm ci --prefer-offline`, `pnpm install --frozen-lockfile
--prefer-offline`, `yarn install --frozen-lockfile --prefer-offline` and
`bun install --frozen-lockfile`. The JS store is cached; `node_modules` is not. Biome keeps no
cache, and `tsc --noEmit` writes no build info unless the repository's `tsconfig.json` turns on
`incremental`, so neither is cached.

### Go

The Go cache uses `actions/cache/restore` and `actions/cache/save`, not setup-go's `cache: true`.
The setup-go action saves its cache in its post step on every event, and no input stops that. Its own
cache would therefore save on pull requests.

[actions/setup-ci](../actions/setup-ci/README.md) keys its Go build cache on the Go version, the
lockfile hash and the UTC day, so each day saves a fresh entry instead of freezing the first one.
It restores, in order, the latest earlier day of the same lockfiles and then of the same Go version.
It never restores across Go versions, nor across `cache-key` values: a length-prefixed
namespace token (`ns<length>-<cache-key>`, `ns0--` by default) precedes the Go version in the key
and in both restore prefixes. This is the one deliberate exception to the rule that a build
cache restores only its exact key, for two reasons:

- GOCACHE is content-addressed, and its action IDs include the toolchain and the inputs. A stale
  entry can only miss; it cannot produce a wrong build.
- Go trims entries unused for 5 days (at most once a day), so a restored cache does not grow without
  bound.

## Tool downloads

Every pinned tool download that runs where this repository's scripts are checked out goes through
`scripts/fetch-pinned.sh <url> <sha256> <dest>`. It downloads with `--proto '=https' --tlsv1.2 --retry 4
--retry-all-errors --retry-delay 3 --connect-timeout 20 --max-time 120 -f`, so a 5xx or a dropped connection from
the release host is retried, and it checks the pinned digest before the file is used. A download that fails the
check exits 1 and leaves no `<dest>`. The helper refuses a digest that is not 64 lowercase hex digits, because the
digest becomes a path.

Hosted runners do not cache tools: those downloads take under a second, and the retries cover a flaky release
host. The only cache is one the runner's environment provides. The gh-runner-pool image sets `CIWF_TOOL_CACHE`
(`/pool-cache/ciwf-tools`); the helper uses it only when it is set, and never sets it itself:

1. `$CIWF_TOOL_CACHE/sha256/<sha256>` exists: it is copied to `<dest>` and verified on every hit. A cached file
   that fails the check is never used: it is deleted (a `::warning::` when it cannot be) and the file is
   downloaded and verified instead.
2. A verified download is stored at `$CIWF_TOOL_CACHE/sha256/<sha256>` under a temp name in that directory, then
   moved into place. A directory that cannot be written (read-only, full) costs a `::warning::`, not the step.
   A missing directory is created.

The key is the digest, so a version bump is a new entry and a poisoned entry cannot pass the check. On the pool the
overlay is writable per job, and writes are promoted only after a trusted job (gh-runner-pool).

Not routed through the helper: the downloads in lint.yml's golangci-lint and rustup steps and in hygiene.yml, which
run where no ci-workflows checkout exists. They keep the same curl flags and digest check inline.

## Pool runners

The `Cache plan` step treats a runner as a pool runner when `runner.environment` is
`self-hosted` and `/pool-cache` exists. Another self-hosted runner uses the GitHub caches, even
with `SCCACHE_DIR` set. The pool image points sccache, uv,
pnpm and Go at persistent per-org, per-class host caches. On the pool:

- the uv, JS, Go, cargo and Rust GitHub caches are skipped (`hosted` is `false`);
- `UV_LINK_MODE=copy` is exported, because the host cache sits on another filesystem;
- `CIWF_TOOL_CACHE` (`/pool-cache/ciwf-tools`) holds the pinned tool downloads (see Tool downloads);
- prek, mise and ruby-advisory-db still use GitHub caches, because the image does not cover them.

`cache: false` disables the GitHub caches. It cannot disable the image's host caches.

The restore-only rule reaches the host caches only through sccache's read-only mode. The uv,
pnpm and Go caches have no read-only mode, so a pull request job on the pool writes to them. Public
repositories run on hosted runners. In a private repository with pool runners, a fork pull request
can reach the pool, and its caches, unless the repository keeps fork workflows off and its runner
group admits only the intended repositories; a check in the caller workflow cannot stop it, because
the pull request can edit that workflow ([plan.md](plan.md#runners)).

## The `cache` output

lint, security and supply-chain have a `cache` output:

```json
{"enabled": true, "save": false, "pool": false, "caches": {"uv": "miss", "rust": "hit"}}
```

Each cache is `hit` (the exact key), `partial` (a `restore-keys` match), `miss` (nothing
restored) or `off` (skipped: cache off, the language absent, or the pool). The same table is in
the job summary. rust-cache and setup-uv report no partial match, so they show `hit` or `miss`.

## Size and eviction

GitHub keeps 10 GB of caches per repository. Above that, it evicts the least recently used
entries. It also deletes entries that no run read for 7 days. Only trusted runs save, so the
default branch holds one set of entries per lockfile state. The keys hold no
commit SHA or timestamp, so an unchanged lockfile saves nothing new. The exceptions are daily: the
advisory databases add one small entry per day, and setup-ci's Go build cache one larger entry per
day with a trusted run, which eviction removes. sccache's GitHub backend stores one entry per compiled
crate. A large Rust workspace therefore fills the quota fastest.

To see and delete caches:

```sh
gh cache list -R <owner>/<repo> --sort size_in_bytes --limit 50
gh cache delete -R <owner>/<repo> <key-or-id>
```

Delete stale merge-queue entries first (`gh cache list --ref refs/heads/gh-readonly-queue/main/...`):
nothing outside their group reads them. Hosted merge groups save none. On the pool, a merge group
still writes the GitHub caches the image does not cover: prek, mise, ruby-advisory-db and the bench
baseline. A caller's own steps can write entries as well.

## Self-test

`tests/test_cache.py` runs the `Cache plan` script for each event, ref and runner type (a merge
group saves on the pool and not on a hosted runner), and
checks that every save in every workflow is gated on `save`. In `self-test-cache.yml`:

- `cache-off` calls lint on `fixtures/cache` with `cache: false`, and every cache must be `off`;
- `cache-lint-cold`, then `cache-lint-warm`, call lint on `fixtures/cache`. It holds a
  nested Rust workspace with serde, TypeScript, Go, and Python with pyright.
- `cache-supply-cold`, then `cache-supply-warm`, call supply-chain on the same fixture;
- the gate job `self-test-cache` checks each `cache` output in its `Assert cache` step. On
  `schedule`, the warm call must hit every cache (a daily database may be `partial`). On
  `pull_request` and `merge_group`, no call may save. The gate lists the caches on
  `refs/pull/<n>/merge`, or on the merge group's `gh-readonly-queue/*` ref, and fails on any
  created during the run. Every self-test shard's gate runs the pull request audit
  (`scripts/selftest_pr_caches.sh`) after all its jobs, so a cache written by any shard fails that
  shard;
- `warm-probe`, `warm-mark` and `warm-probe-again` call [warm-cache.yml](warm-cache.md#self-test)
  on the schedule.

The cache cases run in a pull request or a merge group only when their lane's files change
([README.md](README.md#self-test-selection)); the nightly run always has them.
