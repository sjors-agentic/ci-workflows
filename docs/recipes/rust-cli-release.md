# Recipe: release a Rust CLI with dist

This recipe ships a Rust CLI as signed archives on a GitHub release, a Homebrew formula and a
crates.io crate. dist (cargo-dist) is a CLI inside ciwf's own workflows. It plans on the release
PR and builds in the merge queue. The repository commits no dist-generated `release.yml`. The tag
builds nothing and runs no tests: it promotes the artifact that the release PR's merge-queue run
built and checked.

## Who it's for

- **For:** a repository whose product is a Rust CLI binary, shipped through GitHub release
  archives, Homebrew and crates.io.
- **Not for:**
  - a Rust library, which ships to crates.io only: use [`publish-crates`](../publish.md#cratesio);
  - a Tauri app, which builds in its own caller jobs ([build.md](../build.md));
  - Python wheels, which use `build-python` and `publish-pypi`.

The survey behind this recipe (2026-12-31) found one repository that fits, slopvac. No other
Rust CLI in the organizations ships binaries, and no repository gains from dist's generated
workflow.

## The flow

| Step | Where | What runs | macOS |
|---|---|---|---|
| 1 | release-please PR | `actions/dist-plan`, Linux, about a minute | none |
| 2 | the release PR's merge-queue entry | `build.yml` with `build-rust tool: dist`, `publish-crates` dry run, `release-dist` upload | one arm64 leg |
| 2 | any other queue entry | none of the release build | none |
| 3 | merge | release-please tags `vX.Y.Z` on the queued commit, with a draft release | none |
| 4 | the tag | `release-verified-run` → `sign-minisign` → `attest` → `release-publish` → `publish-homebrew` and `publish-crates` | none |

These stay unchanged: release-please, its author guard, the PR-title check and the
package-contents check at `block`.

The free plan runs 20 jobs at a time, 5 of them on macOS. dist can't cross-build Darwin from
Linux, so each release entry costs one `macos-latest` leg, and every other entry costs none.

### 1. The release PR: `dist plan`

release-please opens the PR and bumps `.release-please-manifest.json`, `Cargo.toml`, `Cargo.lock`
and the CHANGELOG. In the workflow that runs on pull requests, add one Linux job.
[`actions/dist-plan`](../../actions/dist-plan/README.md) reads the version from the manifest,
so it plans the tag that the merge will push:

```yaml
on:
  pull_request:
    paths: [dist-workspace.toml, Cargo.toml, Cargo.lock, .release-please-manifest.json]

jobs:
  dist-plan:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - uses: sjors-agentic/ci-workflows/actions/dist-plan@<sha> # vX.Y.Z
        with:
          dist-version: 0.34.0  # equals cargo-dist-version in dist-workspace.toml
          dist-sha256: 7fee44ff3ff71ed0064b32d4ec62fee6b58bd37c5887b12a86aedddc5af0c7b5
```

It catches config errors before the queue spends a macOS leg on them: an unknown target, a
missing `tap`, a binary dist can't find, or a version the tag doesn't match. If the job reports
a required check, give it a `paths`-free trigger and skip inside the job instead, so the check
always reports.

### 2. The merge queue: build once, on release entries only

Only a release entry builds. Find it by comparing the manifest with the one at
`merge_group.base_sha`, the commit the entry sits on
([release-verified-run.md](../release-verified-run.md#build-side-the-merge-group-run)). The
classifier fails, rather than skipping the build, when it can't read the manifest. Put both
jobs in the workflow that reports the queue's required check, and make the gate need them:

```yaml
on:
  merge_group:
    types: [checks_requested]

jobs:
  release-entry:
    if: ${{ github.event_name == 'merge_group' }}
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions:
      contents: read
    outputs:
      release: ${{ steps.classify.outputs.release }}
      version: ${{ steps.classify.outputs.version }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - id: classify
        env:
          BASE: ${{ github.event.merge_group.base_sha }}
        run: |
          set -euo pipefail
          git fetch --no-tags --depth=1 origin "$BASE"
          now=$(jq -er '."."' .release-please-manifest.json)
          was=$(git show "$BASE:.release-please-manifest.json" | jq -er '."."')
          echo "version=$now" >> "$GITHUB_OUTPUT"
          if [ "$now" != "$was" ]; then echo "release=true"; else echo "release=false"; fi >> "$GITHUB_OUTPUT"

  release-build:
    needs: release-entry
    if: ${{ needs.release-entry.outputs.release == 'true' }}
    uses: ./.github/workflows/release-build.yml
    permissions:
      contents: read
    with:
      version: ${{ needs.release-entry.outputs.version }}

  ci-gate:
    needs: [release-entry, release-build]  # with every other gated job
```

`release-build.yml` builds the archives with ciwf `build.yml`, checks that the crates package
and build, and uploads exactly the checked files as `release-dist`:

```yaml
on:
  workflow_call:
    inputs:
      version: {type: string, required: true}

permissions: {}

jobs:
  archives:
    uses: sjors-agentic/ci-workflows/.github/workflows/build.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    with:
      kind: rust
      component: mycli
      targets: rust-5  # 4 triples, one aarch64-apple-darwin leg; or a JSON list of {target, os}
      setup: '{"tools": "rust@1.100.1", "install": "none", "cargo-tools": "cargo-dist@0.34.0,cargo-auditable"}'
      build: '{"tool": "dist"}'

  # Coming with the build-rust hardening PR: one Linux leg running `dist build --artifacts=global`,
  # which writes the Homebrew formula (mycli.rb) and dist's sha256.sum. Until it lands, render the
  # formula from a template at the tag (step 4).

  crates-check:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - uses: dtolnay/rust-toolchain@e3de266d830a87de7ef0d2a8fd0427848d6e58f1 # stable
        with: {toolchain: stable}
      - uses: sjors-agentic/ci-workflows/actions/publish-crates@<sha> # vX.Y.Z
        with:
          tag: v${{ inputs.version }}
          dry-run: "true"  # cargo publish --dry-run: packages and verify-builds each crate
          package-contents: block

  release-dist:
    needs: [archives, crates-check]
    runs-on: ubuntu-latest
    timeout-minutes: 10
    permissions: {}
    outputs:
      artifact-id: ${{ steps.upload.outputs.artifact-id }}
    steps:
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          pattern: build-rust-*
          path: release-dist
          merge-multiple: true
      - run: rm -f release-dist/BUILD-SHA256SUMS  # each leg's own list; attest writes SHA256SUMS at the tag
      - id: upload
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: release-dist
          path: release-dist/
          if-no-files-found: error
          retention-days: 14  # from the queue run to the tag run

  verdict:
    needs: [archives, crates-check, release-dist]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions: {}
    steps:
      - env:
          NEEDS: ${{ toJSON(needs) }}
        run: >-
          jq -e 'all(.[]; .result == "success")
          and (.["release-dist"].outputs["artifact-id"] // "" | test("^[1-9][0-9]*$"))' <<<"$NEEDS"
```

Until the build-rust hardening PR lands, `cargo-tools` installs dist and cargo-auditable through
`taiki-e/install-action`, which checks each download against the digest in its own manifest,
pinned by the setup-ci SHA. That PR moves both onto digest-pinned archive installs, like
`dist-plan`'s, and adds the global leg. `build-rust` runs `dist build` without `--tag`, so dist
releases every package at its `Cargo.toml` version. That is the tag's version in a one-app
repository.

### 3. The tag

The queue merges the release entry's commit, and release-please tags it `vX.Y.Z`. Set `"draft":
true` and `"force-tag-creation": true` in `release-please-config.json`, so the tag exists and the
release stays a draft until step 4 publishes it ([release-please.md](../release-please.md)).

### 4. The tag workflow

The tag workflow builds nothing and runs no tests. Name the file once and keep that name, because
the crates.io trust entry names it ([publish.md](../publish.md#rules-for-a-trusted-publishing-job)).
Here it is `release-tag.yml`:

```yaml
on:
  push:
    tags: ["v[0-9]*"]

permissions: {}

jobs:
  verified:
    uses: sjors-agentic/ci-workflows/.github/workflows/release-verified-run.yml@<sha> # vX.Y.Z
    permissions:
      actions: read
    with:
      workflow: ci.yml  # the workflow whose merge_group run called release-build.yml
      name: release-dist

  sign:
    needs: verified
    runs-on: ubuntu-latest
    timeout-minutes: 10
    environment: signing
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with: {name: verified-run, path: verified}
      - uses: sjors-agentic/ci-workflows/actions/sign-minisign@<sha> # vX.Y.Z
        with:
          dir: verified/release-dist
          upload-artifact: final-mycli
          public-key: keys/release.pub
          secret-key: ${{ secrets.MINISIGN_SECRET_KEY }}
          password: ${{ secrets.MINISIGN_PASSWORD }}

  attest:
    needs: sign
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: read
      id-token: write
      attestations: write
    steps:
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with: {name: final-mycli, path: dist}
      - uses: sjors-agentic/ci-workflows/actions/setup-ci@<sha> # vX.Y.Z
        with: {tools: "aqua:anchore/syft@1.58.0", install: none}
      - uses: sjors-agentic/ci-workflows/actions/attest@<sha> # vX.Y.Z
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with: {name: release-assets, path: dist/, if-no-files-found: error, retention-days: 3}

  release:
    needs: attest
    runs-on: ubuntu-latest
    timeout-minutes: 20
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with: {name: release-assets, path: dist}
      - id: app
        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3.4.0
        with:
          client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
          private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
          permission-contents: write
      - uses: sjors-agentic/ci-workflows/actions/release-publish@<sha> # vX.Y.Z
        with: {mode: stage, token: "${{ steps.app.outputs.token }}", bot-login: "${{ vars.RELEASE_APP_BOT_LOGIN }}", signed: "true"}
      - uses: sjors-agentic/ci-workflows/actions/release-publish@<sha> # vX.Y.Z
        with: {mode: verify, token: "${{ steps.app.outputs.token }}", bot-login: "${{ vars.RELEASE_APP_BOT_LOGIN }}"}
      - uses: sjors-agentic/ci-workflows/actions/release-publish@<sha> # vX.Y.Z
        with: {mode: publish, token: "${{ steps.app.outputs.token }}", bot-login: "${{ vars.RELEASE_APP_BOT_LOGIN }}"}

  homebrew:
    needs: release
    runs-on: ubuntu-latest
    timeout-minutes: 10
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false, sparse-checkout: ".github packaging"}
      - env:
          GH_TOKEN: ${{ github.token }}
          TAG: ${{ github.ref_name }}
        # add -p mycli.rb once the global leg puts dist's formula on the release
        run: gh release download "$TAG" --repo "$GITHUB_REPOSITORY" -p SHA256SUMS -D dist
      - uses: sjors-agentic/ci-workflows/actions/publish-homebrew@<sha> # vX.Y.Z
        with:
          tap: my-org/homebrew-tap
          kind: formula
          name: mycli
          formula-file: dist/mycli.rb  # dist's formula, once the global leg lands; until then template: packaging/mycli.rb.tmpl
          tag: ${{ github.ref_name }}
          app-client-id: ${{ vars.HOMEBREW_APP_CLIENT_ID }}
          app-private-key: ${{ secrets.HOMEBREW_APP_PRIVATE_KEY }}

  crates:
    needs: release  # after the GitHub release, so cargo binstall finds the archives
    runs-on: ubuntu-latest  # fixed: trusted publishing needs a hosted runner
    timeout-minutes: 15
    environment: crates
    permissions:
      contents: read
      id-token: write
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: {persist-credentials: false}
      - uses: dtolnay/rust-toolchain@e3de266d830a87de7ef0d2a8fd0427848d6e58f1 # stable
        with: {toolchain: stable}
      - uses: sjors-agentic/ci-workflows/actions/publish-crates@<sha> # vX.Y.Z
        with:
          tag: ${{ github.ref_name }}
          no-verify: "true"  # the queue's dry run verify-built these crates; the tag rebuilds nothing
          package-contents: block
```

The repository also needs:

- `.github/release-families.yml`, with one component (`mycli`, `signing: required`, one stable
  family). The sign, release and crates actions read it ([rc-gate.md](../rc-gate.md));
- `.github/release-assets/mycli.txt`, listing the archives `stage` expects:
  `mycli-aarch64-apple-darwin.tar.gz`, `mycli-aarch64-unknown-linux-gnu.tar.gz`,
  `mycli-x86_64-unknown-linux-gnu.tar.gz` and `mycli-x86_64-unknown-linux-musl.tar.gz`, each with
  its `.sha256`, and `mycli.rb` and `sha256.sum` once the global leg lands;
- the environments `signing` (the minisign secrets) and `crates` (no secret; its name goes in
  the crates.io trust entry).

#### The crates.io step

- **Order:** after `release` publishes the GitHub release. `cargo binstall` reads
  `[package.metadata.binstall]` from the published crate and downloads the archive from the
  release, so the archives must be public first. `homebrew` and `crates` both need `release`
  only, so neither blocks the other.
- **Verify:** `cargo publish` verify-builds by default: it unpacks the `.crate` it packaged and
  compiles it, so it catches a file that `include` or `exclude` leaves out. That is a build, and
  the tag rebuilds nothing. So the queue runs `publish-crates` with `dry-run: "true"`, which
  packages, runs the package-contents check and verify-builds on the release entry's commit. The
  tag then publishes with `no-verify: "true"`. Both runs package the same commit with
  `--locked`, so the tag uploads what the queue built.
- **Auth:** crates.io trusted publishing. `publish-crates` exchanges the job's OIDC token through
  `rust-lang/crates-io-auth-action` for a short-lived token, so the repository stores no crates.io
  token. Register a trust entry per crate that names the repository, `release-tag.yml` and the
  environment `crates` ([publish.md](../publish.md#cratesio)).
- **Workspaces:** publish the bin crate and the path dependencies it needs, nothing else. Give
  every other member `publish = false`. `packages: auto` then takes the crates at the tag's
  version and orders each after the crates it depends on. When the dependencies keep their own
  versions, name the set in `packages`. Each path dependency needs a `version` beside its `path`.

Add the binstall metadata to the bin crate's `Cargo.toml`. dist names an archive
`<app>-<target>.tar.gz` and puts the binary under `<app>-<target>/`:

```toml
[package.metadata.binstall]
pkg-url = "{ repo }/releases/download/v{ version }/{ name }-{ target }{ archive-suffix }"
bin-dir = "{ name }-{ target }/{ bin }{ binary-ext }"
pkg-fmt = "tgz"
```

## `dist-workspace.toml`

```toml
[workspace]
members = ["cargo:."]

[dist]
# The dist release that dist-plan and the build install. A bump changes it and both dist-plan
# inputs in one commit; dist-plan fails on a mismatch.
cargo-dist-version = "0.34.0"
# dist checks its generated release.yml unless ci is dirty-allowed. The repository commits none.
ci = "github"
allow-dirty = ["ci"]
# Apple arm64 only: no Intel macOS. The same four triples as build.yml's rust-5 preset.
targets = ["aarch64-apple-darwin", "aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu", "x86_64-unknown-linux-musl"]
# Homebrew only. dist renders the formula; ciwf publish-homebrew opens the tap PR. Add "shell"
# only for a CLI that ships an updater, which this recipe leaves out.
installers = ["homebrew"]
tap = "my-org/homebrew-tap"
unix-archive = ".tar.gz"
# release-please creates the draft; ciwf release-publish uploads and publishes it.
create-release = false
# ciwf attest owns attestations, over the promoted bytes.
github-attestations = false
# Embeds the dependency list in the binary, inside dist build.
cargo-auditable = true
# Off: attest writes an SBOM for every asset. dist's .cdx.xml would be a second one.
cargo-cyclonedx = false
# Build only the packages each target releases.
precise-builds = true
```

And in `Cargo.toml`, the profile `dist build` uses. `dist init` writes it, and `dist plan` does
not check it:

```toml
[profile.dist]
inherits = "release"
lto = "thin"
```

## Tag format

The recipe uses release-please's `vX.Y.Z`, or `<component>-vX.Y.Z` with
`include-component-in-tag` in a workspace with more than one released package. dist reads both
as an announcement tag. The tag workflow triggers on `v[0-9]*` only.

The recipe ships no release candidates through dist. dist reads `rc/vX.Y.Z-rc.N` as a
prerelease of `X.Y.Z-rc.N`, and its default tag glob also matches `vX.Y.Z-rc.N`. A repository
that cuts candidates uses [release-candidate.yml](../release-candidate.md). `publish-crates` and
`publish-homebrew` refuse candidate tags.

## HEADGREEN and release evidence

**Rule:** the tag promotes only a successful first-attempt `merge_group` run whose `head_sha` is
the tag's commit. Nothing else counts as release evidence.

- **ALLGREEN** gives every queue entry its own run, so this holds with no extra setup.
- **HEADGREEN** guarantees a run only for the head of a group. Under HEADGREEN the release PR
  must enter the queue alone. Make `release/rc-gate` a required check: its verdict V11 fails a
  group that holds the release PR and any other entry ([rc-gate.md](../rc-gate.md#verdicts)). A
  group of one has the release commit as its head, so it gets its own run.
- **When the tag's run still finds no run**, `release-verified-run` fails closed and the release
  stays a draft. The tag workflow never rebuilds. benchhand's grp-z4o.6 fallback doesn't apply.
  It accepts *test evidence* from a dispatched run, or from a passed candidate with the same tree.
  This recipe ships *bytes*, and only a queue run on that exact commit built them. Recover with a
  new release: delete the draft, then push a `Release-As: X.Y.(Z+1)` commit, so release-please
  opens a new release PR, and queue that PR alone.

## Left out

- **axoupdater and the shell installer:** the updater reinstalls through the shell installer,
  bypassing Homebrew and cargo. Each would add a download-and-pipe script to maintain.
- **dist's generated `release.yml` and `pr-run-mode`:** it builds on the tag and holds a
  `contents: write` root token. Keeping it takes a patcher (1,414 lines in slopvac). `dist-plan`
  and the queue build replace it.
- **dist signing (`macos-sign`, `ssldotcom-windows-sign`):** ciwf `sign-minisign`, `sign-macos`
  and `sign-windows` own signing. dist doesn't notarise.
- **`dist host` and `announce`:** they upload only what dist built in the same run. The tag
  promotes the queue's bytes through `release-publish`.
- **npm installers:** a wrapper package that downloads the binary. Use ciwf `publish-npm` for npm
  packages.

## Renovate

Extend the `cargo-dist` preset (ci-workflows #278), which bumps `cargo-dist-version` in
`dist-workspace.toml`. A bump PR changes `cargo-dist-version`, and the `dist-version` and
`dist-sha256` inputs, in the same commit. Run `dist plan` locally with the new version. There is
no generated workflow to regenerate.

## Migrating from a generated `release.yml`

slopvac followed this path:

1. Move the build into the merge queue: `release-build.yml` runs `dist build --artifacts=local`
   per target on the release entry and uploads `release-dist`. With this recipe, that is
   `build.yml` with `build-rust tool: dist`.
2. Add `allow-dirty = ["ci"]` to `dist-workspace.toml`. Set `create-release = false` and
   `github-attestations = false`.
3. Replace the tag side with step 4: `release-verified-run`, `sign-minisign`, `attest`,
   `release-publish`, `publish-homebrew` and `publish-crates`.
4. Add `dist-plan` to the PR workflow.
5. Delete the generated `release.yml`, and any patcher, pin file or regenerate check that kept
   it current (slopvac: `patch_release_workflow.py`, `release_workflow_pins.json`,
   `dist_generate.sh`, `check_release_workflow.sh`).
6. Drop `shell` from `installers` once no channel needs it, and delete its installer patch.
7. Cut one release through the queue alone, and check that the tag run names the queue run it
   promoted.
