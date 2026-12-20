# release-candidate.yml

Tags the head of the open release PR as the component's next release candidate,
`<prefix>vX.Y.Z-rc.N` (design §6.1, §6.3, §6.8). The release App pushes the tag, so the
caller's `release.yml` starts on it. It creates no release; `release.yml` does.

Call it from the `cut` job of the repository's `release-please.yml`. A `label` job can add
the `release:rc` label path (§6.1).

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
jobs:
  cut:
    if: ${{ github.event_name == 'workflow_dispatch' && inputs.rc }}
    uses: sjors-agentic/ci-workflows/.github/workflows/release-candidate.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
      pull-requests: read
    with:
      app-client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
      bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}
      component: benchhand
    secrets:
      app-private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

## Jobs

1. `resolve` reads the release PR with `GITHUB_TOKEN`. It refuses these PRs:
   - a PR that the release App did not author;
   - a PR whose head is in a fork;
   - a PR whose head ref does not match `release-pr.head-ref`;
   - a PR that changes no release-owned field of the component.
2. `cut` runs in the group `rc-cut-<component>-<version>`, and GitHub never cancels it.
   - It mints the App token and checks that the PR head is still the one `resolve` saw.
   - It sets N to one more than the highest RC of the version in every RC family of the
     component.
   - It creates an annotated tag through the API. When the ref already exists (HTTP 422), it
     tries N+1, up to three times.

The tag message is a JSON record. Its fields are `component`, `version`, `release_pr`,
`head_sha` and `base_sha`.

`release-provenance` reads the record to check where the RC tag came from (§6.8, history
check 2). The record must name the tagged commit as the release-PR head. An RC tag that a
person created has no record, so `release-provenance` refuses it.

## The heavy tier in the candidate run

The heavy tier blocks every release ([test-tiers.md](test-tiers.md)). With `require-rc: true`,
the candidate's `release.yml` run carries it.

- Name the heavy gate in the families file with `heavy: {job, workflow}`
  ([rc-gate.md](rc-gate.md#the-heavy-tier)). Certification then requires `heavy.job` on every
  candidate, and the release manifest lists it in `required_gates`.
- Call the repository's `heavy.yml` from a job with the id `heavy`, on candidate tags only. Its
  gate job is then named `heavy / heavy-gate`, the default `heavy.job`.
- Give the publish job `needs: heavy`, so a failed heavy job publishes nothing.

```yaml
jobs:
  plan:
    uses: sjors-agentic/ci-workflows/.github/workflows/plan.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
    secrets:
      RUNNER_SELECT_APP_KEY: ${{ secrets.RUNNER_SELECT_APP_KEY }}
  heavy:
    needs: [provenance, plan]
    if: ${{ needs.provenance.outputs.prerelease == 'true' }}
    uses: ./.github/workflows/heavy.yml
    permissions:
      contents: read
    with:
      runs-on: ${{ needs.plan.outputs.runs-on-heavy }}
  publish:
    needs: [provenance, gate, heavy]
    if: ${{ needs.provenance.outputs.prerelease == 'true' }}
```

plan.yml turns the heavy tier on for a tag that matches `heavy-tags` (`**-rc.*`), so its heavy
selector counts the heavy lanes. The stable tag runs no heavy tier: the certified candidate
already passed it. The self-test fixture (`self-test-release-fixture.yml`) has a `heavy` job with
this name, and its families file declares `heavy`, so every self-test candidate needs it.

## Immutable releases

The families file key `immutable-releases` defaults to `true`. With it, certify refuses a
candidate release that GitHub reports as mutable (T3 row 3). The `publish` mode of
`release-publish` fails on such a release too. Its `stage` mode creates the candidate
unpublished and uploads every asset before `publish`. So the flow works with the setting.

Enable the
setting with `gh api -X PUT repos/<owner>/<repo>/immutable-releases`. Until then, set
`immutable-releases: false` ([release-please.md](release-please.md#immutable-releases)).

## Channels in the families file

A component names where its candidates publish with `channels` (design §8.5):

```yaml
components:
  - name: benchhand
    channels: {pypi: pypi-rc, npm: next}
```

- `pypi` is `pypi-rc` or `none`. `pypi-rc` is a separate environment, so a candidate never runs in
  `pypi`.
- `npm` is `next` or `none`.
- `crates` is `none`, and is the only value, because a published candidate stays in the index.
- Every registry defaults to `none`, so a candidate publishes nowhere until the owner sets a channel.
  Any other value fails the families file check and names the allowed ones.

The `classify` command of `ciwf.families` and `ciwf.provenance` turns the channels into outputs.

| Output | Stable tag | Candidate tag |
|---|---|---|
| `pypi-environment` | `pypi` | the `pypi` channel, or `none` |
| `npm-dist-tag` | `latest` | the `npm` channel, or `none` |
| `crates` | `publish` | `none` |

The `publish-*` actions fail on a candidate whose channel is `none`. A caller skips the job when
the matching output is `none`.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `app-client-id` | string | required | The release App's client ID (vars.RELEASE_APP_CLIENT_ID). |
| `bot-login` | string | required | The release App's bot login (vars.RELEASE_APP_BOT_LOGIN); release PRs are authored by it. |
| `pr` | string | `""` | Release PR number. Empty takes the one open release PR. |
| `component` | string | `""` | Component to cut. Empty works when the families file lists one component. |
| `families-file` | string | `.github/release-families.yml` | The tag-family table, read at the default branch. |
| `config-ref` | string | `""` | Ref for the families file and release-please config. Empty is the default branch; only self-tests set it. |

#### Outputs

| Output | Description |
|---|---|
| `tag` | The RC tag created. |
| `sha` | The tagged commit (the release PR head). |
| `version` | X.Y.Z. |
| `tree` | The tagged commit's tree. |

#### Secrets

| Secret | Required | Description |
|---|---|---|
| `app-private-key` | yes | The release App's private key (secrets.RELEASE_APP_PRIVATE_KEY). |

<!-- interface:end -->
