# cargo-dist releases

This page sets up a Rust release on cargo-dist's documented flow, with release-please for the
version and the changelog. A merged release PR starts dist's release workflow through
`workflow_dispatch`. The tests run beside the builds, as a dist local-artifacts job. The GitHub
Release, and with it the tag, comes last. Two reusable workflows carry the parts dist leaves to the repository:

| Workflow | Role | Doc |
|---|---|---|
| `cargo-dist-dispatch.yml` | after a merge that moves the version to a stable one, dispatch dist's `release.yml` with the tag | [doc](cargo-dist-dispatch.md) |
| `cargo-dist-sign.yml` | a dist publish job: minisign signature for every release asset, uploaded as `artifacts-minisign` | [doc](cargo-dist-sign.md) |

The flow, for version `X.Y.Z`:

1. release-please keeps the release PR. With `skip-github-release: true` its merge creates no tag
   and no release, and the PR keeps the label `autorelease: pending`.
2. On the push of that merge, `cargo-dist-dispatch.yml` dispatches `release.yml` with
   `tag=vX.Y.Z` on the default branch.
3. dist runs `plan`, then the builds and the test suite side by side. `host` runs only when all
   of them passed.
4. `cargo-dist-sign.yml` runs as a publish job. It fails when the run lacks an artifact that the
   plan lists.
5. dist's `announce` job creates the tag and the GitHub Release with every artifact and
   signature.
6. A post-announce job relabels the release PR `autorelease: tagged`. release-please opens a new
   release PR only after that.

## dist config

`dist-workspace.toml`:

```toml
[dist]
cargo-dist-version = "0.34.0"
ci = "github"
installers = ["shell", "homebrew"]
targets = ["aarch64-apple-darwin", "x86_64-unknown-linux-gnu"]
# release.yml runs only from a dispatch, so a pull request runs no release.
pr-run-mode = "skip"
dispatch-releases = true
github-release = "announce"
# Not plan-jobs: dist's host and announce jobs ignore a plan job's result.
local-artifacts-jobs = ["./release-tests"]
publish-jobs = ["./release-sign"]
# Without this, dist skips publish jobs for a prerelease and announces it unsigned.
publish-prereleases = true
post-announce-jobs = ["./release-tagged"]

[dist.github-custom-job-permissions]
"release-tests" = { contents = "read" }
"release-sign" = { contents = "read" }
"release-tagged" = { contents = "read", pull-requests = "write" }
```

Then run `dist generate` and commit `.github/workflows/release.yml` unedited. Without
`allow-dirty`, `dist plan` and `dist generate --check` fail when the file differs from what dist
generates. Run `dist generate --check` in CI.

dist calls each custom job as `$/.github/workflows/<name>.yml` with `secrets: inherit`, and passes
`plan` to every one but a plan job. The three local files below pass only the secrets each job
needs.

`release-please-config.json`, on the package dist releases:

```json
"skip-github-release": true
```

## The custom jobs

`.github/workflows/release-tests.yml` calls the repository's own test workflow, which needs an
`on.workflow_call` trigger:

```yaml
on:
  workflow_call:
    inputs:
      plan:
        type: string
        required: true
permissions: {}
jobs:
  tests:
    permissions:
      contents: read
    uses: ./.github/workflows/test.yml
```

`.github/workflows/release-sign.yml`:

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
    secrets:
      minisign-secret-key: ${{ secrets.MINISIGN_SECRET_KEY }}
```

release-please refuses to open a new release PR while a merged one is still
`autorelease: pending`. `.github/workflows/release-tagged.yml` relabels it:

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
    permissions:
      pull-requests: write
    steps:
      - env:
          GH_TOKEN: ${{ github.token }}
          BRANCH: release-please--branches--main
        run: |
          set -euo pipefail
          prs="$(gh pr list --repo "$GITHUB_REPOSITORY" --state merged --head "$BRANCH" \
            --label 'autorelease: pending' --json number --jq '.[].number')"
          test "$(printf '%s\n' "$prs" | grep -c .)" -eq 1
          gh pr edit "$prs" --repo "$GITHUB_REPOSITORY" \
            --remove-label 'autorelease: pending' --add-label 'autorelease: tagged'
```

The dispatch job goes in the workflow that runs release-please, which already runs on push to the
default branch:

```yaml
  dispatch:
    permissions:
      contents: read
      actions: write
    uses: sjors-agentic/ci-workflows/.github/workflows/cargo-dist-dispatch.yml@<40-hex> # vX.Y.Z
```

## Limits

- dist's generated `host` job checks the result of the build jobs and the local and global
  artifacts jobs, but not of the plan jobs. When a plan job fails, dist skips the builds and still
  runs `host`, skips the publish jobs, and runs `announce`. Run the tests as a
  local-artifacts job.
- dist skips a publish job whose plan is a prerelease unless `publish-prereleases = true`, and
  `announce` accepts the skip. `cargo-dist-sign.yml` refuses a prerelease unless
  `allow-prerelease` is true.
- `announce` creates the tag with `GITHUB_TOKEN`. A tag ruleset that restricts who creates `v*`
  tags needs the GitHub Actions app as a bypass actor, or the release fails at `announce`.
- `workflow_dispatch` takes a branch, not a commit. dist releases the head of the default branch
  when the dispatched run starts. Merge nothing else between the release PR and that start.
- With `github-release = "announce"`, dist's own Homebrew publish job pushes the formula before
  the release exists (dist's config reference describes the window). A formula that reaches users
  through a pull request on the tap, merged after the release, has no such window.
- PyPI does not accept a trusted publisher in a reusable workflow ([publish.md](publish.md)), so a
  PyPI upload stays in its own workflow. A post-announce job can dispatch it with the tag.
