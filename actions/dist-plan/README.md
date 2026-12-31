# actions/dist-plan

Runs `dist generate --check` and `dist plan`, and uploads the plan as JSON. It builds nothing and
needs no secret. It catches these dist errors before the merge:

- an unknown target
- a missing or ambiguous binary
- a generated `release.yml` that is stale for the pinned dist version

## When to use it

It is for a Rust CLI that dist's generated `release.yml` releases, in a repository with a merge
queue. That workflow runs `plan` on `pull_request` only, so a merge group gets no plan. Use this
stopgap until dist has a merge-queue trigger
([axodotdev/cargo-dist#1069](https://github.com/axodotdev/cargo-dist/issues/1069)):

1. Add a `dist-plan` job to your own CI workflow, on `pull_request` and `merge_group`.
2. Add it to your required aggregate job, and keep that job's verdict on your other jobs.
3. Leave the generated `release.yml` as dist wrote it. Keep `pr-run-mode = "plan"` in
   `dist-workspace.toml`.

```yaml
on:
  pull_request:
  merge_group:

jobs:
  dist-plan:
    runs-on: ubuntu-latest  # Linux x64: the dist archive that dist-sha256 pins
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

  required:  # your aggregate, the check the branch rules require
    needs: [dist-plan]  # add every other job it requires
    if: ${{ always() }}
    runs-on: ubuntu-latest
    permissions: {}
    steps:
      - name: Every job succeeded
        env:
          NEEDS: ${{ toJSON(needs) }}
        run: echo "$NEEDS" | jq -e 'all(.[]; .result == "success")'
```

This `required` job fails unless every job in `needs` succeeded. If your aggregate accepts some
results, such as a skipped job, keep its own check and add `dist-plan` to it.

`dist-sha256` is the sha256 of `cargo-dist-x86_64-unknown-linux-gnu.tar.xz` in the dist release.
Read it from the release's asset list, never from a file fetched next to the archive:

```sh
gh api repos/axodotdev/cargo-dist/releases/tags/v0.34.0 \
  --jq '.assets[] | select(.name == "cargo-dist-x86_64-unknown-linux-gnu.tar.xz") | .digest'
```

A `cargo-dist-version` bump changes these in one commit: `dist-version` and `dist-sha256` here, and
the files that `dist generate` writes with the new version.

## Steps

1. `check` fails unless the runner is Linux x64, `dist-version` is `X.Y.Z`, `dist-sha256` is 64
   lowercase hex digits, and `dist-version` equals `cargo-dist-version` in `dist-workspace.toml` in
   `working-directory`. A mismatch names both versions. It runs before the download.
2. `install` downloads `cargo-dist-x86_64-unknown-linux-gnu.tar.xz` from the
   `axodotdev/cargo-dist` release with `scripts/fetch-pinned.sh`, which checks it against
   `dist-sha256` and uses the pool's tool cache. It extracts the `dist` binary only. Nothing is
   piped into a shell.
3. `generate check` runs `dist generate --check` in `working-directory`. It fails when a generated
   file is absent or differs from the output of the pinned dist. `check-generated: "false"` skips
   the step.
4. `plan` runs `dist plan --output-format=json` in `working-directory`. It fails when dist exits
   non-zero or prints no JSON object. The step summary lists the planned artifacts. dist reads the
   cargo workspace, so cargo must be on PATH; `ubuntu-latest` has it.
5. `upload` uploads `dist-plan.json` as the artifact `artifact`, kept 3 days.

## The tag

A merge group has no release tag. By default, `plan` runs with no `--tag` and covers the whole
workspace. To plan one tag, set `tag`. As an alternative, set `path` to a key of
`.release-please-manifest.json` at the repository root. The tag is then `v` and that entry, which is
the version a release PR tags. With a tag, `plan` also fails when dist announces another tag.
`check` fails on a manifest entry that is not a version, and on a `tag` with a line break.

## Generated files

- `dist plan` makes the same check as `dist generate --check`, so a stale `release.yml` also fails
  `plan` when `check-generated` is `"false"`.
- `allow-dirty = ["ci"]` in `dist-workspace.toml` makes both skip `release.yml`. Remove it to have
  a stale workflow fail.
- dist reads `release.yml` from `.github/workflows/` at the git top level, even when
  `working-directory` is a subdirectory.

## Not exercised

`self-test-build.yml` plans `fixtures/dist-plan/app` with a tag and without one, and checks that an
unknown target, a `dist-version` mismatch, an unplanned tag and a stale `release.yml` fail. It does
not exercise these:

- a `merge_group` event: the no-tag case runs on the self-test's own events
- a workspace with more than one package, and a `pkg-vX.Y.Z` tag
- the `path` input on a runner (`tests/test_dist_plan.py` covers it)
- `check-generated: "false"`

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the action's inputs and outputs; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `dist-version` | string | required | The dist release to install, X.Y.Z. It must equal cargo-dist-version in dist-workspace.toml. |
| `dist-sha256` | string | required | sha256 of cargo-dist-x86_64-unknown-linux-gnu.tar.xz in that release, 64 lowercase hex digits. |
| `tag` | string | `""` | The tag to plan. Empty, with path empty too: plan the whole workspace with no --tag. |
| `path` | string | `""` | A .release-please-manifest.json key. Set, with tag empty: plan v + that entry. |
| `check-generated` | string | `true` | Run dist generate --check. Only false skips the step; dist plan makes the same check itself. |
| `working-directory` | string | `.` | Directory of dist-workspace.toml and the cargo workspace, relative to the repository root. |
| `artifact` | string | `dist-plan` | Name of the uploaded artifact that holds dist-plan.json. |

#### Outputs

| Output | Description |
|---|---|
| `tag` | The tag that was asked for. Empty when the whole workspace was planned. |
| `artifacts` | JSON list of the artifact names dist plans. |
| `artifact-id` | The id of the uploaded plan artifact. |

<!-- interface:end -->
