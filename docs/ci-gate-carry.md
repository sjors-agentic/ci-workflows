# ci-gate-carry.yml

Reports `ci-gate / verdict` on a metadata-only pull request event, and carries forward the verdict of
the newest real CI run for the same head. It is opt-in and needs no change to `ci-gate.yml`.

A caller in the v3 template triggers on `pull_request` types
`[opened, edited, synchronize, reopened, ready_for_review, labeled]`. On a body edit, or on a label other
than `ci:heavy`, the caller skips `plan`, every lane and `ci-gate`. GitHub reads the newest check suite of a
workflow for a commit. That run has a skipped `ci-gate` and no `ci-gate / verdict`, so the merge queue
refuses the PR with `Required status check "ci-gate / verdict" is expected`. This workflow gives that run
the verdict back.

```yaml
# A P event gets a concurrency group of its own per run; title, base and heavy-label edits get `-meta`.
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}${{ (github.event_name == 'pull_request' && !(startsWith(github.head_ref, 'release-please--') && vars.RELEASE_APP_BOT_LOGIN != '' && github.event.pull_request.user.login == vars.RELEASE_APP_BOT_LOGIN) && ((github.event.action == 'edited' && !github.event.changes.title && !github.event.changes.base) || (github.event.action == 'labeled' && github.event.label.name != 'ci:heavy'))) && format('-carry-{0}', github.run_id) || ((github.event.action == 'edited' || github.event.action == 'labeled') && '-meta' || '') }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' && github.event.action != 'edited' && github.event.action != 'labeled' }}
# P, the metadata-only predicate: a pull_request body edit or a label other than ci:heavy, on a PR that is
# not a release PR. ci-gate takes `always() && !(P)`, ci-gate-carry takes `P`: exact complements.
jobs:
  ci-gate:
    if: ${{ always() && !(github.event_name == 'pull_request' && !(startsWith(github.head_ref, 'release-please--') && vars.RELEASE_APP_BOT_LOGIN != '' && github.event.pull_request.user.login == vars.RELEASE_APP_BOT_LOGIN) && ((github.event.action == 'edited' && !github.event.changes.title && !github.event.changes.base) || (github.event.action == 'labeled' && github.event.label.name != 'ci:heavy'))) }}
    needs: [plan, lint, test]
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate.yml@<40-hex> # vX.Y.Z
    permissions: {}
    with:
      needs: ${{ toJSON(needs) }}
      plan: ${{ needs.plan.outputs.lanes }}
      planner: plan
      pr-title: true
  ci-gate-carry:
    name: ci-gate
    if: ${{ github.event_name == 'pull_request' && !(startsWith(github.head_ref, 'release-please--') && vars.RELEASE_APP_BOT_LOGIN != '' && github.event.pull_request.user.login == vars.RELEASE_APP_BOT_LOGIN) && ((github.event.action == 'edited' && !github.event.changes.title && !github.event.changes.base) || (github.event.action == 'labeled' && github.event.label.name != 'ci:heavy')) }}
    uses: sjors-agentic/ci-workflows/.github/workflows/ci-gate-carry.yml@<40-hex> # vX.Y.Z
    permissions:
      actions: read
      pull-requests: read
    with:
      bot-login: ${{ vars.RELEASE_APP_BOT_LOGIN }}
      pr-title: true
```

## Rules for the caller

- **The two `if`s are exact complements.** One job runs on every event, and the other leaves only a
  skipped check named `ci-gate`. A skipped caller job reports its own name, never `<name> / verdict`.
  The carry also re-derives P from the event payload and fails on any other event. A miswired caller
  then turns red instead of reporting two verdicts.
- **P covers two actions only:** `edited` with no title or base change, and `labeled` with a label other
  than `heavy-label`. The carry fails on any other action, `unlabeled` included. A caller that subscribes
  to `unlabeled` leaves it in the real `ci-gate` branch of the two `if`s, as the snippet above does.
- **Never name a caller job `ci-gate / verdict`.** A skipped job with that name reports a skipped
  `ci-gate / verdict`, and a required check counts a skipped check as passing.
- **Pass the same `pr-title` inputs** to both jobs, and the same `heavy-label`, `bot-login` and
  `release-pr-head-ref` that plan.yml gets.
- **Grant `actions: read` and `pull-requests: read` on `ci-gate-carry` only.** The step lists runs and
  jobs, and re-reads the PR head, which a private repository allows only with `pull-requests: read`.
  ci-gate.yml stays `permissions: {}`. A called job that requests more than its caller grants fails the
  whole run at startup, even when an `if` skips it. So the permissions live in this separate workflow.
- **Concurrency: one group per carry run.** Give each P event the group
  `${{ github.workflow }}-${{ github.event.pull_request.number }}-carry-${{ github.run_id }}`, never
  cancelled. Title, base and heavy-label edits keep the `-meta` group, and pushes the code group.
  - **Why per run:** the default `queue: single` keeps one pending run per group and cancels the older
    one. A run cancelled while pending has no jobs. The next carry cannot tell it from a real run
    cancelled before its gate, so it fails closed. In a shared group, a burst of three labels would turn
    the newest suite red.
  - **The cost:** a burst of N metadata events runs N short carry jobs. Each newer carry waits while an
    older one is still running, then passes over it by its marker step.
  - **What stays fail-closed:** a replaced pending `-meta` or code run at the same head. The fix is to
    re-run the real run and then the carry, or to push.
  - **The repo-template follow-up** (`ci.yml.jinja`) must use the same group.
- **Fork PRs need a real run after a metadata edit.** A fork PR's runs name no PR in the Actions API,
  and neither do the runs of a merged sibling PR on the same branch. The carry fails closed on such a
  run. On a fork PR, push or re-run the real run after a body edit or a label.

## Which events carry

| Event | Path |
|---|---|
| `edited`, body only | carry |
| `labeled`, any label but `heavy-label` | carry |
| `edited` with a title or base change | real run: the old verdict holds the old title's check, and a base change changes the merge tree |
| `labeled` with `heavy-label` | real run: it adds the heavy tier |
| a release PR, any event | real run: rc-gate reads its newest CI run for the heavy gate |
| `opened`, `synchronize`, `reopened`, `ready_for_review` | real run |

## How the step finds the verdict

The step `carry-forward` (`scripts/ciwf/carry_forward.py`) reads this run's `workflow_id` and
`run_number`. It then lists the `pull_request` runs of that workflow for the head SHA and branch of the
PR. It keeps the runs that match all of these, newest first:

- the run comes from the head repository of the PR;
- the run does not name only other PRs;
- the run has a lower `run_number` than this run.

For each run, it reads the jobs of the run's latest attempt only:

- **A run that names no PR:** it fails closed, because the run may be a merged sibling PR's.
- **A run that has not completed:** it waits and polls every 30 s.
- **No job named `gate-job`:** a run in which every job was skipped is a legacy metadata run, so the
  next run. Any other run without the gate fails closed: it was cancelled before its gate, failed at
  startup, or cannot be classified. An older attempt's gate never stands in.
- **A `gate-job` with a step named `carry-forward`:** a carried verdict, so the next run. A carry only
  reads real verdicts, and it waits only for runs older than itself.
- **Otherwise the real run:** its `gate-job` decides. `success` with steps passes. Any other conclusion
  fails, and so does a `success` with no steps. A run with no valid `run_attempt` fails closed.
- **Before a pass, the run again:** the step re-reads the run. When a re-run started since the listing,
  it waits for the new attempt, because an older attempt's green never stands in for it.

Before it passes, the step reads the PR again. When the head moved while the job ran, it fails: the new
head's own run gives the verdict.

With `pr-title: true`, that re-read also checks the live title, with the same `pr-title-*` rules. A title
edit keeps the head, so a carry that waited would otherwise publish a verdict for a title it never checked.

- A live title that fails the check fails the verdict.
- A live title that changed and passes still passes. The step prints a notice that names both titles, so
  the verdict matches the title at publish time.
- A re-read without a title fails closed.

The title check and the publication of the check run are not one atomic step. A title edit in the
seconds between them is not seen. That title edit starts its own real run, which gives the next verdict.

A known limit outside the carry: ci-gate.yml checks the event title too. An older real run that finishes
after the run of a title edit has the same race.

A base branch that advances needs no carry check either. Without the carry, a real verdict also stays on
the head SHA, because GitHub starts no `pull_request` run when the base advances. The merge queue tests the
combined tree, and a retarget (`changes.base`) is not metadata-only.

The gate job's conclusion is the exact context the ruleset requires. It already judges the plan and
folds in the title and the heavy tier. The conclusion of the run also counts advisory jobs, so the step
does not read it.

The verdict passes only when the carried verdict passes and, with `pr-title: true`, the title passes. A
draft PR fails, as in ci-gate.

## Failures and their fixes

| Cause | Message ends with |
|---|---|
| no real run for the head | push a commit, or close and reopen the PR |
| run N names no PR (a fork PR or a merged sibling) | push, or re-run the real run |
| run N has no gate job in its latest attempt, and not every job was skipped | push a commit, or re-run run N and then re-run this job |
| the gate of run N reports success with no steps | re-run run N and then re-run this job, or push a commit |
| run N reports no valid `run_attempt` | re-run run N and then re-run this job, or push a commit |
| the PR head moved while the job ran | none: that commit's own run gives the verdict |
| the live PR title fails the check | fix the title: the edit starts a real run |
| the PR re-read has no title | re-run this job |
| the real run's gate did not succeed | fix it and push, or re-run run N and then re-run this job |
| the API lookup failed | re-run this job |
| run N still running 2 minutes before the job timeout | re-run this job when run N ends |
| the event is not metadata-only | make the caller's `if` the exact complement of ci-gate's |

A carry that timed out leaves the newest suite red until someone re-runs it, even after the real run
turns green. The default timeout of 60 minutes is above the longest PR runs of the pool repositories. A
caller with short runs can lower `timeout-minutes`, to 3 at least. The job holds a runner while it waits.

rc-gate reads a carried verdict as a failed heavy tier, because the carry job has no `heavy-gate` step,
and a release PR never carries.

## Self-test

`self-test-carry.yml` is an ordinary-PR fixture: it follows the caller template for a PR that is not a
release PR, and reads its own runs. It does not exercise the release-PR exclusion, which the unit tests
cover. It is not a required check.

- On a real event, `ci-gate` calls ci-gate.yml over a passing `probe` job.
- On a body edit, `ci-gate-carry`, also named `ci-gate`, carries that verdict.
- Two dry-run controls run next to it, and both must report `fail`:
  - `carry-none` looks for a gate job that the newest real run lacks, so it fails closed.
  - `carry-failed` reads `skipped-gate`, a job that every pull request run skips.

To prove it on a PR, wait for the real run to pass, then edit the PR body. The unit tests in
`tests/test_carry_forward.py` run the lookup against a fake API. They also cover the event self-check and
the gate job of the self-test.

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the workflow's on.workflow_call; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `gate-job` | string | `ci-gate / verdict` | The check name of the required gate in a real run. The step carries the conclusion of this job. |
| `heavy-label` | string | `ci:heavy` | plan.yml's heavy-label. A PR labeled with it runs CI for real, so a carry on that event fails. |
| `bot-login` | string | `""` | plan.yml's bot-login. A release PR runs CI for real, so a carry on it fails. Callers pass vars.RELEASE_APP_BOT_LOGIN. |
| `release-pr-head-ref` | string | `release-please--*` | plan.yml's release-pr-head-ref, the glob of a release PR's head branch. |
| `pr-title` | boolean | `false` | Check the PR title with the rules of ci-gate.yml. A bad title fails the verdict. Pass the same pr-title inputs as the ci-gate job. |
| `pr-title-types` | string | `feat fix perf refactor docs chore test ci build style revert` | With pr-title, ci-gate.yml's pr-title-types. |
| `pr-title-scope-pattern` | string | `[a-z0-9._/-]+` | With pr-title, ci-gate.yml's pr-title-scope-pattern. |
| `pr-title-require-scope` | boolean | `false` | With pr-title, ci-gate.yml's pr-title-require-scope. |
| `pr-title-allow-breaking` | boolean | `true` | With pr-title, ci-gate.yml's pr-title-allow-breaking. |
| `pr-title-max-length` | number | `0` | With pr-title, ci-gate.yml's pr-title-max-length. |
| `dry-run` | boolean | `false` | Self-test only. Report the verdict in the `verdict` output and always exit 0. |
| `runs-on` | string | `ubuntu-latest` | A runner label, or JSON (a value that starts with [, { or " is decoded). A private repository passes vars.CI_RUNNER (docs/plan.md#runners). |
| `timeout-minutes` | number | `60` | Job timeout, at least 3. The job waits for a running real run until 2 minutes before the timeout. A timed-out carry stays red until someone re-runs it. |

#### Outputs

| Output | Description |
|---|---|
| `verdict` | pass or fail. |
| `carried-run` | The id of the real run that gave the verdict. Empty when no real run gave one. |
| `reason` | Why the verdict passed or failed. |

#### Secrets

None. Never pass `secrets: inherit`.

<!-- interface:end -->
