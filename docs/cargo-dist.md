# cargo-dist releases

This page sets up a Rust release on cargo-dist's documented flow, with release-please for the
version and the changelog. The repository commits the `release.yml` that dist generates, unedited.
Only dist's config keys and custom-job slots extend it. A merged release PR starts it through
`workflow_dispatch` on a branch made for that one commit. The release runs no tests: an evidence
job proves that CI passed on that exact commit. The GitHub Release, and with it the tag, comes
last. Four reusable workflows carry the parts dist leaves to the repository:

| Workflow | Role | Doc |
|---|---|---|
| `cargo-dist-dispatch.yml` | after a release PR's merge to a stable version, create `release-verify/<tag>` at the merge commit and dispatch `release.yml` on it | [doc](cargo-dist-dispatch.md) |
| `cargo-dist-evidence.yml` | a dist local-artifacts job: pass only when a CI run at the release commit succeeded, and bind a publishing run to its tag | [doc](cargo-dist-evidence.md) |
| `cargo-dist-sign.yml` | a dist publish job: minisign signature for every release asset, uploaded as `artifacts-minisign` | [doc](cargo-dist-sign.md) |
| `cargo-dist-tag.yml` | the last step of the publish job: create the tag at the release commit with the release App | [doc](cargo-dist-tag.md) |

The flow, for version `X.Y.Z`:

1. release-please keeps the release PR. With `skip-github-release: true` its merge creates no tag
   and no release, and the PR keeps the label `autorelease: pending`.
2. On the push of that merge, `cargo-dist-dispatch.yml` runs. One commit of the push must move
   the version to `X.Y.Z`. It need not be the tip. It must be the merge commit of exactly one
   merged release PR. The workflow creates
   `release-verify/vX.Y.Z` at that commit with the release App's token and dispatches
   `release.yml` on it with `tag=vX.Y.Z`.
3. The release runs `plan`, then the builds and the evidence job side by side. The evidence job
   needs a successful CI run of `ci.yml` at that commit. The release run must be on
   `release-verify/vX.Y.Z`, with that tag in the plan. `host` runs only when all of them passed.
4. One publish job runs three steps in order. It signs every asset, then publishes the crate, then
   creates the tag `vX.Y.Z` at the release commit with the release App.
5. dist's `announce` job creates the GitHub Release on that tag, with every artifact and
   signature.
6. Post-announce jobs relabel the release PR `autorelease: tagged`, so release-please opens the
   next one, and delete `release-verify/vX.Y.Z`.

The default branch keeps moving after the merge, and dist releases the head of the branch it is
dispatched on. A dispatch on the default branch could therefore release a later commit, or meet a
plan that refuses the version. The `release-verify` branch holds the release at the merge commit.

## Repository setup, ruleset first

Run these steps before the first release, in this order. In the commands, `OWNER/REPO` names the
repository. `APP_ID` is the release App's numeric id. Steps 2 and 3 are hard stops. Change no environment
until both pass.

1. Create a branch ruleset on `refs/heads/release-verify/v*`. It restricts creation, update and
   deletion, blocks non-fast-forward pushes, and has the release App as its only bypass actor.
   Save this as `ruleset.json` and post it:

   ```json
   {
     "name": "release-verify",
     "target": "branch",
     "enforcement": "active",
     "conditions": {"ref_name": {"include": ["refs/heads/release-verify/v*"], "exclude": []}},
     "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}, {"type": "non_fast_forward"}],
     "bypass_actors": [{"actor_id": APP_ID, "actor_type": "Integration", "bypass_mode": "always"}]
   }
   ```

   ```sh
   gh api -X POST repos/OWNER/REPO/rulesets --input ruleset.json
   ```

2. Check that the ruleset is active on the namespace. This must print
   `["creation","deletion","non_fast_forward","update"]`:

   ```sh
   gh api repos/OWNER/REPO/rules/branches/release-verify/v0.0.0 --jq '[.[].type] | unique'
   ```

3. Check that no branch exists in the namespace. A branch made before the ruleset keeps whatever
   workflows it was pushed with. This must print nothing:

   ```sh
   gh api --paginate repos/OWNER/REPO/git/matching-refs/heads/release-verify/ --jq '.[].ref'
   ```

   Stop if it prints a ref. Only the App may delete one now. To remove the refs, disable the
   ruleset, delete each ref, enable the ruleset, and run steps 2 and 3 again. No environment
   admits the namespace yet, so a branch pushed meanwhile gains nothing, and step 3 finds it.

   ```sh
   gh api repos/OWNER/REPO/rulesets --jq '.[] | select(.name == "release-verify") | .id'
   gh api -X PUT repos/OWNER/REPO/rulesets/RULESET_ID -f enforcement=disabled
   gh api -X DELETE repos/OWNER/REPO/git/refs/heads/release-verify/NAME
   gh api -X PUT repos/OWNER/REPO/rulesets/RULESET_ID -f enforcement=active
   ```

4. The environment that holds the signing key (`cargo-dist-sign.yml`'s `environment`; slopvac
   calls it `release`) admits `release-verify/v*` in its deployment branch policy.
5. The `release-app` environment, which holds the release App's `RELEASE_APP_CLIENT_ID`
   variable and `RELEASE_APP_PRIVATE_KEY` secret, admits `release-verify/v*` as well as the
   default branch. The dispatch job runs in it on the default branch. The tag job and the branch
   cleanup run in it on `release-verify/vX.Y.Z`.
6. Two tag rulesets on `refs/tags/v*`. The first restricts creation only, with the release App as
   its only bypass actor. Do not add the GitHub Actions app: then any workflow could create a
   release tag. Save it as `tag-creation.json`:

   ```json
   {
     "name": "release-tag-creation",
     "target": "tag",
     "enforcement": "active",
     "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
     "rules": [{"type": "creation"}],
     "bypass_actors": [{"actor_id": APP_ID, "actor_type": "Integration", "bypass_mode": "always"}]
   }
   ```

   The second makes a created tag immutable. It restricts update and deletion, blocks
   non-fast-forward pushes, and has no bypass actor, not even the App. Save it as
   `tag-immutable.json`:

   ```json
   {
     "name": "release-tag-immutable",
     "target": "tag",
     "enforcement": "active",
     "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
     "rules": [{"type": "update"}, {"type": "deletion"}, {"type": "non_fast_forward"}],
     "bypass_actors": []
   }
   ```

   ```sh
   gh api -X POST repos/OWNER/REPO/rulesets --input tag-creation.json
   gh api -X POST repos/OWNER/REPO/rulesets --input tag-immutable.json
   ```

   The release App needs Contents: write on the repository. Before the tag job creates a tag, it
   reads the rulesets with the same token. It creates no tag unless an active ruleset forbids
   moving and deleting it, and GitHub reports that the App cannot bypass that ruleset.

7. Pin the immutable ruleset. GitHub shows `bypass_actors` only to a caller that can edit the
   ruleset, so the App cannot check them. A repository admin checks them and records the result.
   This command fails unless the ruleset is active with an empty bypass list:

   ```sh
   id=$(gh api repos/OWNER/REPO/rulesets --jq '.[] | select(.name == "release-tag-immutable") | .id')
   gh api "repos/OWNER/REPO/rulesets/$id" --jq '
     if .enforcement == "active" and .bypass_actors == [] then
       {repo: "OWNER/REPO", rulesets: {(.id | tostring): {name, updated_at}}}
     else error("not active, or a bypass actor is listed") end' > .github/release-tag-rulesets.json
   ```

   Commit `.github/release-tag-rulesets.json` through a reviewed pull request, and review a
   change to it like a change to the ruleset. Every edit of the ruleset changes its `updated_at`.
   The next release then stops until an admin pins it again.

   The tag job requires the pins: without `ruleset-pins` it fails before it mints a token. A
   caller may set `allow-unpinned: true` instead. The job then shows only that the release App
   itself cannot move or delete a tag, and raises a `::warning::`.

The environment policies trust `release-verify/v*`, so the ruleset and the empty namespace come
first. Without the ruleset, anyone with write access could push such a branch with edited
workflows. A dispatch of `release.yml` on it would run those workflows with the signing key. Any
other environment a release job uses, such as `crates`, needs the same branch policy, after
step 3.

## dist config

`dist-workspace.toml`, also kept as `fixtures/dist-plan/recipe/dist-workspace.toml`:

```toml
[workspace]
members = ["cargo:."]

[dist]
cargo-dist-version = "0.34.0"
ci = "github"
installers = ["shell", "homebrew"]
targets = ["aarch64-apple-darwin", "x86_64-unknown-linux-gnu"]
# dist defaults to .tar.xz; the binstall metadata in docs/cargo-dist.md names .tar.gz.
unix-archive = ".tar.gz"
# On a pull request, release.yml runs `dist plan` and nothing else.
pr-run-mode = "plan"
dispatch-releases = true
github-release = "announce"
# The release tests nothing: this job proves that CI passed on the exact commit. No plan-jobs: host
# ignores a failed plan job, and it would skip this one.
local-artifacts-jobs = ["./release-evidence"]
# One publish job, in order: sign, publish the crate, create the tag with the release App.
publish-jobs = ["./release-publish"]
# Without this, dist skips publish jobs for a prerelease and announces it unsigned.
publish-prereleases = true
post-announce-jobs = ["./release-after"]

[dist.github-custom-job-permissions]
"release-evidence" = { actions = "read" }
"release-publish" = { contents = "read", id-token = "write" }
"release-after" = { contents = "read", pull-requests = "write" }

# Every action of dist 0.34.0's template, pinned by commit. dist uses a moving tag for any action
# this table leaves out.
[dist.github-action-commits]
"actions/checkout" = "d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0"
"actions/upload-artifact" = "cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2"
"actions/download-artifact" = "9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2"
"actions/attest" = "1e69f48acb82d1966a394da916b4c1698aa569d6 # v4.2.2"
"swatinem/rust-cache" = "d1527c8f67ef9af357290475d4af4b0fab8f12e0 # v2.9.3"
"actions/setup-node" = "249970729cb0ef3589644e2896645e5dc5ba9c38 # v6.5.0"
"azure/login" = "514eba5804f0f7e4d1ff10eb33856fe14bc5f3f2 # v2.3.2"
```

The `github-action-commits` table names every action in dist 0.34.0's
`default_action_versions`, at the release line dist expects. A dist bump can add an action:
check the generated file for an `@v` reference after each bump.

Then run `dist generate` and commit `.github/workflows/release.yml` unedited. Without
`allow-dirty`, `dist plan` and `dist generate --check` fail when the file differs from what dist
generates. ci-workflows keeps this config and its generated `release.yml` as a fixture. Its
self-test runs `dist generate --check` on them. `tests/test_cargo_dist_recipe.py` fails when the
generated file uses an action by tag.

`release-please-config.json`, on the package dist releases:

```json
"skip-github-release": true
```

## dist plan on every pull request

Run [`actions/dist-plan`](../actions/dist-plan/README.md) in the repository's CI on
`pull_request` and `merge_group`, and make the CI aggregate check require it. It runs
`dist generate --check` and `dist plan` from a digest-pinned dist. `pr-run-mode = "plan"` also
runs the plan in `release.yml` on pull requests, but not in a merge group. Keep the CI job until
[axodotdev/cargo-dist#2631](https://github.com/axodotdev/cargo-dist/pull/2631) ships.

## The custom jobs

dist calls each custom job as a local workflow with `secrets: inherit`, and passes `plan` to
every one but a plan job. The local files below pass only the secrets each job needs.

### Evidence: `.github/workflows/release-evidence.yml`

The release runs no tests. This job proves that CI tested the commit. By default only a
successful first attempt of a `merge_group` run of `ci.yml` at the commit counts. A
rerun could pass a flaky suite, so a successful rerun counts for nothing. The job reads the run
again just before it passes.

The evidence covers the source commit, not the shipped bytes. dist builds the release archives
again, from that commit, in the release run.

Under HEADGREEN, a release-please commit merged inside a batch may have no `merge_group` run of
its own. Such a repository opts in to `workflow_dispatch` runs with
`events: merge_group workflow_dispatch`, as benchhand #1692 does. That evidence is weaker. Anyone
with write access can dispatch `ci.yml`, and dispatch inputs can narrow the suite. Opt in only
when `ci.yml` has no input that skips tests.

The stronger mode ships the bytes CI tested. Set `build-local-artifacts = false`, and hand over
the queue's archives with [`release-verified-run.yml`](release-verified-run.md). That workflow
fetches the one artifact that a first-attempt `merge_group` run built for the commit. slopvac
#1887 is the worked example. It also checks each archive against its `.sha256` file and dist's
manifest. This mode is not the default, because every `merge_group` run then builds the dist
archives too.

```yaml
on:
  workflow_call:
    inputs:
      plan:
        type: string
        required: true
permissions: {}
jobs:
  evidence:
    permissions:
      actions: read
    uses: sjors-agentic/ci-workflows/.github/workflows/cargo-dist-evidence.yml@<40-hex> # vX.Y.Z
    with:
      plan: ${{ inputs.plan }}
      workflow: ci.yml
```

The job runs on every publishing run and on a `dry-run` dispatch. dist skips it on a pull
request. On a dry run it checks the CI run and binds no tag. Add no plan job. A failed plan job
skips this one, and `host` accepts a skipped local-artifacts job.

### Publishing: `.github/workflows/release-publish.yml`

One publish job holds three steps, in order. Nothing reaches crates.io unsigned, and the tag comes
last. Separate `publish-jobs` entries would run side by side and wait for nothing.

1. `sign` runs [`cargo-dist-sign.yml`](cargo-dist-sign.md). It signs every release asset,
   SBOMs, checksums and the aggregate `dist-manifest.json` included, and uploads only the
   signatures it verified. It fails when the repository tracks `artifacts`, the directory
   `announce` fills and attaches. The key comes from the signing environment alone, so the caller
   passes no secret.
2. `crates` publishes the plan's tag with [`publish-crates`](../publish.md#cratesio).
3. `tag` runs [`cargo-dist-tag.yml`](cargo-dist-tag.md). It creates the tag at the release commit
   with the release App. `announce` then attaches the GitHub Release to that tag.

```yaml
on:
  workflow_call:
    inputs:
      plan:
        type: string
        required: true
permissions: {}
jobs:
  sign:
    permissions:
      contents: read
    uses: sjors-agentic/ci-workflows/.github/workflows/cargo-dist-sign.yml@<40-hex> # vX.Y.Z
    with:
      plan: ${{ inputs.plan }}
      public-key: keys/release.pub

  crates:
    needs: sign
    runs-on: ubuntu-latest # trusted publishing needs a hosted runner
    timeout-minutes: 15
    environment: crates
    permissions:
      contents: read
      id-token: write
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: dtolnay/rust-toolchain@e3de266d830a87de7ef0d2a8fd0427848d6e58f1 # stable
        with:
          toolchain: stable
      - id: tag
        env:
          PLAN: ${{ inputs.plan }}
        run: echo "tag=$(jq -er '.announcement_tag' <<<"$PLAN")" >> "$GITHUB_OUTPUT"
      - uses: sjors-agentic/ci-workflows/actions/publish-crates@<40-hex> # vX.Y.Z
        with:
          tag: ${{ steps.tag.outputs.tag }}

  tag:
    needs: [sign, crates]
    permissions: {}
    uses: sjors-agentic/ci-workflows/.github/workflows/cargo-dist-tag.yml@<40-hex> # vX.Y.Z
    with:
      plan: ${{ inputs.plan }}
      ruleset-pins: .github/release-tag-rulesets.json
```

crates.io trusted publishing matches the calling workflow, `release.yml`. So the trust entry
names `release.yml` and the environment `crates`. The `crates` job checks out the release commit,
`github.sha`. `publish-crates` reads the component from `.github/release-families.yml`.

The App's tag starts tag-push workflows at once, before `announce` uploads the assets. Start a
workflow that needs the assets from a post-announce job. Do not also run it on the tag push, or
it runs twice.

For `cargo binstall`, add the archive layout dist uses to the bin crate's `Cargo.toml`:

```toml
[package.metadata.binstall]
pkg-url = "{ repo }/releases/download/v{ version }/{ name }-{ target }{ archive-suffix }"
bin-dir = "{ name }-{ target }/{ bin }{ binary-ext }"
pkg-fmt = "tgz"
```

### After announce: `.github/workflows/release-after.yml`

While a merged release PR is still `autorelease: pending`, release-please opens no new one. The
`tagged` job relabels the PR whose merge commit was released. The `cleanup` job deletes
`release-verify/vX.Y.Z` with the release App, the one bypass actor of the ruleset. The two are
separate jobs, so a failed relabel still deletes the branch.

```yaml
on:
  workflow_call:
    inputs:
      plan:
        type: string
        required: true
permissions: {}
jobs:
  tagged:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions:
      contents: read
      pull-requests: write
    steps:
      - env:
          GH_TOKEN: ${{ github.token }}
          SHA: ${{ github.sha }}
        run: |
          set -euo pipefail
          pr="$(gh api "repos/$GITHUB_REPOSITORY/commits/$SHA/pulls" --jq '[.[]
            | select(.merged_at != null and .merge_commit_sha == env.SHA
              and any(.labels[]; .name == "autorelease: pending")) | .number]
            | if length == 1 then .[0] else error("not one release PR") end')"
          gh pr edit "$pr" --repo "$GITHUB_REPOSITORY" \
            --remove-label 'autorelease: pending' --add-label 'autorelease: tagged'

  cleanup:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    environment: release-app
    permissions: {}
    steps:
      - id: token
        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3.4.0
        with:
          client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
          private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
          repositories: ${{ github.event.repository.name }}
          permission-contents: write
      # Only the branch of the plan's tag, and only while it points at the released commit. A branch
      # already gone counts as deleted, so a rerun after a lost DELETE response passes.
      - env:
          GH_TOKEN: ${{ steps.token.outputs.token }}
          PLAN: ${{ inputs.plan }}
          RELEASE_REF: ${{ github.ref }}
          RELEASE_SHA: ${{ github.sha }}
        run: |
          set -euo pipefail
          fail() { echo "::error::$*"; exit 1; }
          tag=$(jq -er '.announcement_tag | strings' <<<"$PLAN" 2>/dev/null) || fail "dist's plan names no tag"
          branch="release-verify/$tag"
          [ "$RELEASE_REF" = "refs/heads/$branch" ] || fail "this run released $tag from $RELEASE_REF, not from $branch"
          refs=$(gh api "repos/$GITHUB_REPOSITORY/git/matching-refs/heads/$branch") || fail "cannot read $branch"
          at=$(jq -r --arg ref "refs/heads/$branch" '.[] | select(.ref == $ref) | .object.sha' <<<"$refs") ||
            fail "cannot read $branch"
          if [ -z "$at" ]; then
            echo "$branch is already deleted"
            exit 0
          fi
          [ "$at" = "$RELEASE_SHA" ] || fail "$branch points at $at, not at the released commit $RELEASE_SHA"
          if ! out=$(gh api -X DELETE "repos/$GITHUB_REPOSITORY/git/refs/heads/$branch" 2>&1); then
            grep -qE 'HTTP (404|422)' <<<"$out" || fail "cannot delete $branch: $out"
            echo "$branch is already deleted"
          fi
```

Post-announce jobs run only after `announce` succeeded. A release that fails earlier leaves the
branch at its commit. A rerun of that run reuses it, and so does a new dispatch of the same
commit. To release another commit as that version, delete the branch with the App first.

### Dispatch: `.github/workflows/release-dispatch.yml`

The dispatch job goes in a workflow of its own, on push to the default branch, with no
concurrency group. The workflow that runs release-please usually sets a group. In that group, a later
push replaces the merge commit's pending run, even with `cancel-in-progress: false`. The later
run then finds no version change, and nothing is released. slopvac's `release-stable.yml` (lines
5-9) gives the same reason. Runs of two pushes do not race: only the run of the push that carries
the merge commit creates the branch.

The job reads the App from its `release-app` environment, so it takes no secrets:

```yaml
name: Release dispatch
on:
  push:
    branches: [main]
permissions: {}
jobs:
  dispatch:
    permissions:
      contents: read
      pull-requests: read
      actions: write
    uses: sjors-agentic/ci-workflows/.github/workflows/cargo-dist-dispatch.yml@<40-hex> # vX.Y.Z
```

The App's push of `release-verify/vX.Y.Z` starts any workflow that runs on push to every branch.

## Permissions

The reusable workflows ask for narrow job tokens:

- dispatch: `contents: read`, `pull-requests: read` and `actions: write`;
- evidence: `actions: read`;
- signer: `contents: read`;
- tag: none; one release App token with Contents: write reads the rulesets and creates the tag.

The generated `release.yml` sets `contents: write` at its root. `github-custom-job-permissions`
sets the custom jobs' tokens only. The plan, build, host and announce jobs keep dist's defaults.
The plan job writes the dispatch's `tag` input into a `run:` line before any custom job runs.

## Limits

- The generated plan and build jobs install dist by piping dist's installer script to a shell.
  They check no digest, and they run before the evidence job. The installer URL names the dist
  version. dist 0.34.0 has no setting for a digest-verified install, and the generated file
  stays unedited. This is an upstream follow-up for dist. `actions/dist-plan` installs a
  digest-pinned dist in CI, but the release workflow does not use it.
- `publish-prereleases = true` lets every publish job act on a prerelease, and dist skips a
  publish job for a prerelease without it. So the evidence job refuses a prerelease plan before
  `host` and every publisher. The signer and the tag job refuse one too. The evidence job also
  refuses a tag that differs from its `release-verify` branch.
- `announce` creates the tag with `GITHUB_TOKEN` only when the tag does not exist yet. With the
  tag job, the tag exists, and the `v*` tag ruleset needs no bypass for GitHub Actions.
- With `github-release = "announce"`, dist's own Homebrew publish job pushes the formula before
  the release exists (dist's config reference describes the window). A formula that reaches users
  through a pull request on the tap, merged after the release, has no such window.
- PyPI does not accept a trusted publisher in a reusable workflow ([publish.md](publish.md)), so a
  PyPI upload stays in its own workflow. A post-announce job can dispatch it with the tag.
