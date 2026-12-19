# Design notes

The v2 design lives in the owner's report repository, at revision 8. This page records the
amendments made in this repository since then. Each entry names the design sections it changes.

## Revision 9: test tiers, and the heavy tier blocks every release (2026-12-19)

Owner decisions of 2026-12-19. The normative text is [test-tiers.md](test-tiers.md),
[plan.md](plan.md) and [rc-gate.md](rc-gate.md).

### Decisions

1. **Three tiers** (amends §2.2 plan.yml and §5).
   - T1 runs on `pull_request`.
   - T2 runs on `merge_group`, with a budget of about 10 minutes per group.
   - T3, the heavy tier, runs on dispatch, the `ci:heavy` label, a nightly schedule with new
     commits, a release-please PR and a release candidate.
   - Lint and format are PR-only. T3 takes no path filters.
2. **The heavy tier blocks every release** (amends §6.9 T3 and §6.11 T8 part C).
   - With `require-rc: true`, the candidate run carries T3, and certification requires its gate.
   - With `require-rc: false`, V5 requires T3 green on the release PR's head.
   - The stable tag runs no second T3. The gate before the merge is the only one.
3. **Main can break between nightlies.** The nightly run names the commit range since the last
   green nightly.

### Design choices

#### Where the jobs live

Each repository writes its T3 jobs once, in its own reusable `heavy.yml`, with a `heavy-gate`
job. The workflows `ci.yml`, `nightly.yml` and `release.yml` call it from a job named `heavy`.
The gate name
`heavy / heavy-gate` therefore holds in all three runs. The families file names it as
`heavy.job`.

#### Tiers in the lane file

The lane key `tier: pr|queue|heavy`, or a list of tiers, extends the existing lane file. The key
A `heavy: true` lane without `tier` keeps its old selection, so its callers see no change; an
unchanged nightly skips it too. The planner adds the `tiers`, `heavy` and `heavy-reason`
outputs. The `force` map overrides paths only, so a forced nightly still skips T3 when nothing
changed.

#### `merge_group` leaves the default `heavy-events`

T2 is the tier of the merge queue. A caller that lists `merge_group` gets the old behavior back.
By the rules in [README.md](README.md), this change is minor: no caller that passed before can
now fail.

#### The skip-if-unchanged check is its own workflow

`nightly-since.yml` needs `actions: read`. That read inside plan.yml would raise the grant of
every plan caller, which [README.md](README.md) counts as breaking. Only scheduled runs count as
the last nightly, because a manual run can skip T3.

#### How rc-gate reads the heavy run of a release PR

The reconcile job lists the `pull_request` runs of `heavy.workflow` on the head SHA. It takes the
newest run, and reads the job named `heavy.job` with the effective-job rule of T3 row 5. The
design rejects a check-run lookup by name alone: any workflow, event or commit could supply a
green check with that name. While a newer attempt runs, the success of an older attempt counts
as pending.

#### Queue heads

A release PR sits in the queue alone (V11). Its queue head uses the heavy run of the PR head only
when the two trees are equal. A certificate follows the same rule. After the base moves, the
queue head gets V7 until release-please updates the PR.

#### Triggers

The caller of rc-gate adds the PR workflow to its `workflow_run` list. The reconcile job skips the
`workflow_run` event of a `pull_request` run, unless the run is on a release-PR branch. Ordinary
PR runs therefore do not fill the `rc-reconcile` queue (L5). Every other `workflow_run` event
starts it as before, so a custom `release-workflow` in the families file keeps working.

#### Which run counts for a release PR

The run must be a `pull_request` run of `heavy.workflow` on the head SHA, from the release PR's
own branch in this repository. Its list of pull requests must hold the release PR. A newer run
that names no PR keeps the verdict pending. Another PR that shares the head SHA therefore cannot
replace its result. A certificate
issued before the families file declared `heavy` no longer counts, because its record names no
heavy gate.

### Checks and open points

- The jobs API names a called workflow's job `<caller job> / <called job>`. The self-test
  fixture calls `self-test-release-heavy.yml` from a job named `heavy`, and its run lists
  `heavy / heavy-gate`. A gate that calls `ci-gate.yml` would add a third level, so the gate is a
  plain job.
- `release-pr-heavy` defaults to true, so a repository whose components all set
  `require-rc: true` runs T3 twice (release PR and candidate) until it sets the input to false.
