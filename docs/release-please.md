# release-please.yml

Opens the release PR and creates releases. It runs one job that declares `contents: write` and
`pull-requests: write`, so the caller grants both.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: release
on:
  push:
    branches: [main]
permissions: {}
jobs:
  release:
    uses: sjors-agentic/ci-workflows/.github/workflows/release-please.yml@<sha> # vX.Y.Z
    permissions:
      contents: write
      pull-requests: write
    with:
      app-client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
      bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}
    secrets:
      app-private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

## Token

- **`app-client-id` set:** the job mints a GitHub App installation token with
  `actions/create-github-app-token` and runs release-please with it. A release PR opened by the
  App triggers CI like any other PR. The token is never an output. The secret
  `app-private-key` is required.
- **`app-client-id` empty:** the job uses `GITHUB_TOKEN`. CI on a release PR opened with it
  doesn't start on its own. A maintainer approves the pending runs or starts them by hand.

Because the caller passes the variable, a repository switches to the App by setting
`RELEASE_APP_CLIENT_ID`, `RELEASE_APP_BOT_LOGIN` and the `RELEASE_APP_PRIVATE_KEY` secret. It
needs no workflow change.

## Committer identity

`bot-login` names the App's bot user, for example `my-release-app[bot]`. The job reads its
numeric id from `GET /users/<login>` and sets git `user.name` to the login and `user.email` to
`<id>+<login>@users.noreply.github.com`. It exposes both as the `committer-name` and
`committer-email` outputs, so a later job in the caller (a tag move, a changelog push) commits as
the same bot. Without `bot-login` the outputs are empty.

## Private repositories on GitHub Free

Organization variables and secrets reach private repositories only on paid plans. A private
repository on GitHub Free needs repository-level copies of `RELEASE_APP_CLIENT_ID`,
`RELEASE_APP_BOT_LOGIN` and `RELEASE_APP_PRIVATE_KEY`. Without them `app-client-id` arrives
empty and the job falls back to `GITHUB_TOKEN`.

## Outputs

`outputs-json` holds every release-please output, including per-path keys such as
`packages/server--release_created`. `dry-run: true` validates the inputs, the config and the
manifest, and resolves `bot-login`. It mints no token and runs no release-please.

## Immutable releases

Enable GitHub immutable releases on every repository that publishes releases:
`gh api -X PUT repos/<owner>/<repo>/immutable-releases`. The setting covers only releases
published after you enable it. On a published immutable release, GitHub does this:

- It refuses to add, replace or delete an asset.
- It refuses to move or delete the tag while the release exists.
- It keeps the tag name reserved, even after you delete the release.
- It accepts edits to these fields: title, notes, prerelease flag, latest flag.

Caller rules:

- **A caller that attaches assets:** set `"draft": true` and `"force-tag-creation": true` in
  `release-please-config.json`, at the top level or per package. release-please then creates
  the release unpublished. Upload every asset before publish. Two paths do that.
  - **The shared action:** Run `actions/attest`. Then run `actions/release-publish` in the
    modes `stage`, `verify` and `publish`
    ([actions/release-publish](../actions/release-publish/README.md)). The `stage` mode needs these
    inputs: the release App's release, the SBOMs, the checksums, the attestation record. It
    uploads `release-manifest.json` last.
  - **A manual flow:** upload the assets with `gh release upload <tag> <file>...`, then publish with
    `gh release edit <tag> --draft=false`. To find the unpublished release, list the releases,
    because `GET releases/tags/<tag>` omits it.
- **A caller without assets:** needs neither option. release-please publishes the release.
- **Never `draft` alone:** without `force-tag-creation`, GitHub creates the tag only at publish.
  release-please then can't find the last published release in its following run. The `dry-run`
  config check fails such a config.
- **Attestations:** `actions/attest` writes to the attestations API, not to the release. The
  shared action still runs it before `stage`, which reads its record. In a manual flow a
  standalone attestation can run after publish. Upload a bundle that ships as a release asset
  before publish.
- **Recovery:** fix a failure after publish with a new version. Never delete and re-create the
  release.

The `v<major>` tag that `release.yml` moves has no release, so immutability doesn't lock it.

## Cargo workspaces

One version for the whole workspace (`packages` holds `.` alone): set `"release-type": "rust"`
and no `cargo-workspace` plugin. The rust strategy bumps every workspace member and their
entries in `Cargo.lock`. The plugin replaces that `Cargo.lock` updater with one that knows
only the packages in `packages`, so the other members keep their old version there and
`cargo --locked` fails. The `dry-run` config check fails such a config.

Use `cargo-workspace` only when the crates release separately, and list every crate in
`packages`.

[`lint.yml`](lint.md) checks the result: on a release PR from the same repository (`pull_request`,
not a fork) where it lints Rust, it runs `cargo metadata --locked` in `root` when `root` holds a
`Cargo.lock`, also when a `task` replaces the built-in checks. A stale lock makes the lint verdict
`fail`, which fails the job unless `enforce` is false. It does not check the locks of nested
workspaces.

## Which callers switch

- **Keep local:** platevault (two phases, provenance in `environment: release`) and
  agentic-packages (an App push after the action).
- **Replace the whole job, not single steps:** benchhand-next and slopvac.
- **Simple callers:** call this, then check out `tag_name` in your own publish job and
  environment. Publication never moves into this workflow.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `config-file` | string | `release-please-config.json` | release-please config, relative to the repository root. |
| `manifest-file` | string | `.release-please-manifest.json` | release-please manifest, relative to the repository root. |
| `target-branch` | string | `""` | Branch the release PR targets. Empty means the repository default branch. |
| `app-client-id` | string | `""` | Client ID of the release App. Non-empty mints an App token (pass vars.RELEASE_APP_CLIENT_ID); empty uses GITHUB_TOKEN. |
| `bot-login` | string | `""` | Login of the App's bot user, such as my-release-app[bot]. Sets the git identity. Empty keeps the runner's identity. |
| `skip-github-release` | boolean | `false` | Do not create GitHub releases. |
| `skip-github-pull-request` | boolean | `false` | Do not open or update the release PR. |
| `dry-run` | boolean | `false` | Validate the inputs, the config and the manifest, and resolve bot-login; mint no token and run no action. |
| `timeout-minutes` | number | `10` | Job timeout. |

#### Outputs

| Output | Description |
|---|---|
| `releases_created` | 'true' when any release was created. |
| `release_created` | 'true' when the root component was released. |
| `paths_released` | JSON array of the released paths. |
| `tag_name` | Tag of the root release. |
| `version` | Version of the root release. |
| `body` | Release notes of the root release. |
| `pr` | JSON of the release PR, when one was opened or updated. |
| `outputs-json` | Every release-please output as JSON, including per-path keys such as `packages/server--release_created`. |
| `committer-name` | git user.name from bot-login (the login itself); empty without bot-login. |
| `committer-email` | git user.email from bot-login (<id>+<login>@users.noreply.github.com); empty without bot-login. |

#### Secrets

| Secret | Required | Description |
|---|---|---|
| `app-private-key` | no | Private key of the release App. Required when app-client-id is set. |

<!-- interface:end -->
