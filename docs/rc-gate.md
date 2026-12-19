# rc-gate.yml

Posts the `release/rc-gate` commit status on pull-request and merge-queue heads, and issues
the release-candidate certificates that the status reads. It implements the state machine T8
(design §6.11), with the certification evidence T3 (§6.9) as its guard. Render it in every
repository that releases through a families file. The heavy tier blocks every release
([test-tiers.md](test-tiers.md)), with `require-rc: true` and with `require-rc: false` alike.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in srobroek/ci-workflows.
name: rc-gate
on:
  pull_request_target:
    types: [opened, synchronize, reopened, ready_for_review]
  merge_group:
    types: [checks_requested]
  workflow_run:
    # release: the candidate runs. ci: the PR workflow that runs the heavy tier on a release PR.
    workflows: [release, ci]
    types: [in_progress, completed]
  workflow_dispatch:
    inputs:
      run-id: {description: "release run to certify", required: false}
permissions: {}
jobs:
  rc-gate:
    uses: srobroek/ci-workflows/.github/workflows/rc-gate.yml@<sha> # vX.Y.Z
    permissions:
      contents: read
      pull-requests: read
      actions: read
      checks: read
      statuses: read
    with:
      app-client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
      bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}
      run-id: ${{ inputs.run-id || '' }}
    secrets:
      app-private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

## Jobs

| Job | Writer | Runs on | Writes |
|---|---|---|---|
| `pr` | W1 | `pull_request_target` for a PR that is not a release PR | `release/rc-gate` on the PR head: V1, V2 or V3 |
| `reconcile` | W2 | every other event, and `pull_request_target` for a release PR | certificates, then `release/rc-gate` on every open release-PR head and merge-queue head |

A `workflow_run` event of a `pull_request` run starts `reconcile` only on a branch that starts with
`release-head-prefix`. The `pull_request` runs of `ci` on other branches skip the job. Every other
`workflow_run` event starts it, as before.

A release PR has three properties:

- its head is in the same repository;
- its head ref matches `release-please--*`;
- `bot-login` authored it.

`reconcile` runs in the concurrency group `rc-reconcile` with `cancel-in-progress: false` and
`queue: max` (design §20.7, T5). Neither job checks out the caller's code. Both read the
families file and the release-please config through the API at the default branch.

## The certificate

A certificate is a check run named `ciwf/candidate: <component>` on the RC tag's commit. Its
`external_id` is `<run id>/<run attempt>`. Only check runs from the release App count. The job
compares the check run's `app.slug` with `bot-login` minus `[bot]`. `reconcile` reads the latest
attempt of the RC's `release.yml` run. When T3 rows 1-8 hold, it writes `success` and records
row 9 in `output.text`. Otherwise it writes `failure` with the failing row. A later
failed attempt gets a `failure` revocation record.

A certificate counts only for the latest attempt, and `reconcile` re-reads the tag and the
asset digests every time it uses one.

## The heavy tier

The families file names the heavy tier's gate job:

```yaml
heavy:
  job: "heavy / heavy-gate"            # default
  workflow: .github/workflows/ci.yml    # default
```

- **`require-rc: true`:** `heavy.job` joins the required gates of each candidate. A candidate
  gets a refused certificate when its heavy gate failed or ended `skipped` (T3 row 5), and when
  the run has no such job (T3 row 6). The release manifest of a candidate lists the gate in
  `required_gates`. The manifest of a stable tag does not, because the stable run has no heavy
  tier.
- **`require-rc: false`:** V5 also needs the heavy tier green on the head of the release PR.
  The `reconcile` job reads the newest `pull_request` run of `heavy.workflow` on that head through the
  Actions API. It then reads the job named `heavy.job` in the latest attempt of that run:
  - no run yet, or the run's latest attempt still working on the job: V6, `pending`;
  - the job's newest attempt did not succeed, or the completed run has no such job: V7, `failure`;
  - the job succeeded: V5, with `heavy passed in run <id>`.

  A same-named job from another workflow, event or commit does not count. An older attempt's
  success does not count while a newer attempt runs.
- **A queue head (V12):** the heavy run of the release PR's head counts only when that head's tree
  equals the queue head's tree. Otherwise the head gets V7: wait for release-please to update the
  release PR, which starts a new heavy run.
- **No `heavy` key:** no heavy tier is required, as before. Declare it in every repository with
  heavy-tier jobs.

## Verdicts

| Row | Target | State | Description |
|---|---|---|---|
| V1 | any | `failure` | `unresolved: <read that failed>` |
| V2 | ordinary PR | `success` | `not a release PR` |
| V3 | ordinary PR | `failure` | a release-owned field changes outside the release PR |
| V4 | release PR | `failure` | `release PR changes no release-owned field` |
| V5 | release PR | `success` | `certified <rc tag>`, or `require-rc false: <components>`, with `heavy passed in run <id>` when the families file declares `heavy` |
| V6 | release PR | `pending` | `candidate <rc tag> running`, `awaiting certification`, `heavy: no <workflow> run on <sha> yet` or `heavy <job> running in run <id>` |
| V7 | release PR | `failure` | `cut a candidate for <components>`, `heavy <job> <conclusion> in run <id>`, `heavy <job> did not run in run <id>`, or `heavy ran on <sha>, another tree` |
| V8 | queue head | `failure` | `unresolved queue membership` |
| V9 | queue head | `success` | `ordinary group` |
| V10 | queue head | `failure` | a release-owned field changed outside a release PR |
| V11 | queue head | `failure` | `queue the release PR alone` |
| V12 | queue head | V5-V7 | the release PR's verdict, for a group holding only it |

The release-owned fields (T2) come from the release-please config: the manifest entry, the
release type's version file and every `extra-files` entry of the component. A component adds
more with `release-owned` in the families file.

## Permissions

The caller grants `contents: read`, `pull-requests: read`, `actions: read`, `checks: read`
and `statuses: read`. Both jobs read a head's current `release/rc-gate` status before they
post, and post only a change.
The release App token writes check runs and statuses, so the App needs `checks: write` and
`statuses: write` (design §17). Without `checks: write`, `reconcile` fails with an error that
names the grant.

Make `release/rc-gate` a required check after its first passing verdict on a release PR (T8 part
G):

- with a `require-rc: true` component, after the first v2 certificate exists;
- when every component has `require-rc: false`, after the first release PR gets V5. With `heavy`
  in the families file, that V5 must name `heavy passed`.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `app-client-id` | string | required | The release App's client ID (vars.RELEASE_APP_CLIENT_ID). |
| `bot-login` | string | required | The release App's bot login (vars.RELEASE_APP_BOT_LOGIN). |
| `families-file` | string | `.github/release-families.yml` | The tag-family table, read at the default branch. |
| `release-head-prefix` | string | `release-please--` | Head-ref prefix of release PRs, to route their pull_request_target events to reconcile. The families file's release-pr.head-ref decides identity. |
| `run-id` | string | `""` | workflow_dispatch: a release run to certify (owner recovery, T8 B6). |
| `config-ref` | string | `""` | Ref for the families file and release-please config. Empty is the default branch; only self-tests set it. |
| `base-branch` | string | `""` | Branch whose release PRs and queue are judged. Empty takes the families file's base-branch. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pr job only: the posted state. |

#### Secrets

| Secret | Required | Description |
|---|---|---|
| `app-private-key` | yes | The release App's private key (secrets.RELEASE_APP_PRIVATE_KEY). |

<!-- interface:end -->
