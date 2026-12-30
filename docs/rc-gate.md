# rc-gate.yml

Posts the `release/rc-gate` commit status on pull-request and merge-queue heads, and issues
the release-candidate certificates that the status reads. It implements the state machine T8
(design §6.11), with the certification evidence T3 (§6.9) as its guard. Render it in every
repository that releases through a families file. The heavy tier blocks every release
([test-tiers.md](test-tiers.md)), with `require-rc: true` and with `require-rc: false` alike.

```yaml
# Managed CI: do not edit job logic here. Change parameters, or the shared workflows in sjors-agentic/ci-workflows.
name: rc-gate
on:
  pull_request:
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
    uses: sjors-agentic/ci-workflows/.github/workflows/rc-gate.yml@<sha> # vX.Y.Z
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
| `pr` | W1 | `pull_request` for a same-repository PR that is not a release PR | `release/rc-gate` on the PR head: V1, V2 or V3 |
| `reconcile` | W2 | every other event, and `pull_request` for a release PR | certificates, then `release/rc-gate` on every open release-PR head and merge-queue head |

`pull_request_target` routes the same way, and its `pr` job also covers fork PRs. It is
deprecated. Since 2 December 2026, GitHub blocks it in public repositories unless an Actions
event policy allows it, and the run ends in `startup_failure`. Existing callers keep working
where the policy allows it. Support for `pull_request_target` stays for a deprecation period.

To migrate a caller, make one commit with two changes:

1. Bump the `rc-gate.yml` pin to a release that routes `pull_request`.
2. Change the trigger to `pull_request`, as the caller template shows.

Never change the trigger before the pin. An older `rc-gate.yml` sends every `pull_request` event
to `reconcile`. An ordinary PR then gets no `release/rc-gate` status and cannot merge where the
check is required. A fork PR also reaches `reconcile` there, and the job fails without the App key.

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

## Fork PRs

A `pull_request` run from a fork gets no secrets, so neither job can mint the App token. Both
jobs skip, and the run succeeds without a `release/rc-gate` status on the head of the fork PR. A
fork PR is never a release PR, so it needs no certificate. Nothing writes its V2 or V3 verdict.

A ruleset that requires `release/rc-gate` on PR heads therefore blocks every fork PR. Make it a
required check only in a repository that takes no fork PRs. A fork PR can still land from a
branch in the repository that carries its commits.

A Dependabot `pull_request` run gets only Dependabot secrets. Store
`RELEASE_APP_PRIVATE_KEY` as a Dependabot secret too, or the `pr` job fails on its PRs.

## Trust

On `pull_request`, GitHub runs the caller's workflow file from the PR head. The caller pins
`rc-gate.yml` by SHA. A same-repository author can still edit the caller in the PR:

- change that pin or the inputs;
- add a job that reads the App key.

Only an author with write access can push a same-repository branch. Write access already grants
that trust, because such an author can change any workflow on any branch. Fork PRs get no
secrets ([Fork PRs](#fork-prs)).

The shared workflow checks out only ci-workflows at `job.workflow_sha`, never the code of the
PR. It reads the families file and the release-please config at the default branch. Without an
edit to the caller, a PR cannot change the verdict logic or the release-owned fields.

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
  fold-job: "ci-gate / verdict"         # default: the verdict job of ci-gate.yml with heavy-gate true
```

A `heavy.job` of `ci-gate / verdict` leaves the fold job unset, so a families file that predates
`fold-job` parses as before. Setting `fold-job` to `heavy.job` fails.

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

  The run may have no `heavy.job`, or that job ended `skipped` (heavy.yml with `gate: false`). The
  reconcile job then reads the job named `heavy.fold-job`, if that job has a step named `heavy-gate`. ci-gate.yml adds that step with `heavy-gate: true`
  ([ci-gate.md](ci-gate.md#heavy-gate)). Both the job and that step must succeed for V5. A
  skipped step fails with V7: the heavy job did not run. A running verdict job is V6. A run that has
  neither the gate job nor the step fails with V7, as before.

  A same-named job from another workflow, event or commit does not count. An older attempt's
  success does not count while a newer attempt runs.
- **A queue head (V12):** the heavy run of the release PR's head counts only when that head's tree
  equals the queue head's tree. Otherwise the head gets V7: wait for release-please to update the
  release PR, which starts a new heavy run.
- **No `heavy` key:** no heavy tier is required, as before. Declare it in every repository with
  heavy-tier jobs.

## Exact-head checkouts

On `pull_request`, `actions/checkout` checks out the test merge commit. The evidence for a
release PR must name the head commit that rc-gate certifies. Twelve blocks take an `exact-head`
input: `lint.yml`, `security.yml`, `supply-chain.yml`, `test.yml`, `e2e.yml`, `hygiene.yml`,
`affected.yml`, `test-report.yml`, `plan.yml`, `contracts.yml`, `codspeed.yml` and
`homebrew-tap-test.yml`. Its values:

- `auto` (the default) checks out `github.event.pull_request.head.sha` when the head branch starts
  with `release-please--` and lives in this repository. A fork branch with that name, and every
  other PR, keeps the merge commit.
- `true` always checks out the PR head. A repository whose release PRs use another branch name
  tests that name and that the branch is not a fork's:
  `exact-head: ${{ startsWith(github.head_ref, 'release/') && github.event.pull_request.head.repo.full_name == github.repository && 'true' || 'false' }}`.
  Do not pass plan's `release-pr` output: it is true only for a release PR that changed nothing
  but release files.
- `false` keeps the merge commit.
- Any other value fails the job on `pull_request`.

Events other than `pull_request` ignore the input, a bad value included.

On an exact-head checkout, the supply-chain audit covers every file. The head has no merge commit
whose first parent is the base. The changed-only checks in the lint, test, hygiene and affected
blocks still compare against the PR base (`base...HEAD`); hygiene then fetches the full history
instead of two commits.

The other five blocks, on an exact-head checkout:

- `test-report.yml`: diff-cover already diffs `base...HEAD`, so only the checkout changes.
- `plan.yml`: the plan diffs from the merge base of the PR base and the head, which needs the full
  history with its blobs. `base-sha` is that merge base, and `head-sha` the PR head. `actions/plan` has no
  input: it recognizes the checkout by `HEAD` equal to the payload's `pull_request.head.sha`. With no merge
  base (a shallow checkout, or no base commit in the event) plan warns and has no diff, so it selects every
  eligible lane and applies no release-file narrowing.
- `contracts.yml`: a non-empty `head-sha` input wins as the checkout. When the checkout is the PR head,
  whether from exact-head or from a `head-sha` equal to it, a PR that is not a release PR compares with the
  merge base of the PR base and head, read through the compare API.
- `codspeed.yml`: the `paths` filter diffs from the merge base. With no merge base it warns and runs the
  benchmarks unfiltered, never with an empty base. The walltime jobs never run on a pull
  request, so they take no exact-head step.
- `homebrew-tap-test.yml`: the changed-only list is `git diff base...HEAD`.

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

V9 and V10 compare a queue head with its merge base with the default branch, so they cover the
entries ahead of it ([merge_group diff base](plan.md#the-merge_group-diff-base)).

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
| `release-head-prefix` | string | `release-please--` | Head-ref prefix of release PRs, to route their pull_request and pull_request_target events to reconcile. The families file's release-pr.head-ref decides identity. |
| `run-id` | string | `""` | workflow_dispatch: a release run to certify (owner recovery, T8 B6). |
| `config-ref` | string | `""` | Ref for the families file and release-please config. Empty is the default branch; only self-tests set it. |
| `base-branch` | string | `""` | Branch whose release PRs and queue are judged. Empty takes the families file's base-branch. |
| `force-reconcile` | boolean | `false` | Run reconcile on any event, a PR event included. Only self-tests set it. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pr job only: the posted state. |

#### Secrets

| Secret | Required | Description |
|---|---|---|
| `app-private-key` | yes | The release App's private key (secrets.RELEASE_APP_PRIVATE_KEY). |

<!-- interface:end -->
