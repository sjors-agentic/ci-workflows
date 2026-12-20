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

## Revision 10: staged gates, fast jobs first (2026-12-20)

Owner order of 2026-12-20: fail fast in every repository and in the template, fast tests
first. The normative text is [test-tiers.md](test-tiers.md#stages), [ci-gate.md](ci-gate.md)
and [plan.md](plan.md).

### The problem, measured

In benchhand-next, 20 of the 55 completed `merge_group` runs from 2026-12-19 18:00Z to
2026-12-20 02:32Z failed. In 14 of the 20, a job of a few minutes failed first: `lint` 9 times,
`wheels` 5 times. The required `check` still reported after the slowest test shard, at a median
of 42.1 minutes. Each failure ejects a PR and rebuilds the groups behind it.

The numbers below come from the jobs API (`gh api repos/<repo>/actions/runs/<id>/jobs`). They
come from one replay model. In a staged run, each slow job keeps its real duration. It starts at
the later of two times: its real start, and the end of the fast stage plus 0.3 minutes for the
fast gate.
The model ignores the shorter queue that staging leaves behind. For repositories whose jobs wait
in a queue, the staged times are therefore upper bounds.

| Repository, event, runs | Fast stage | Success: added latency, median (p90) | Fast-stage failures: gate today, staged | Slow runner minutes saved per fast failure, median |
|---|---|---|---|---|
| benchhand-next, `merge_group`, 55 | `lint`, `wheels`, `shards` | 3.5 (8.8) min | 14 of 20 failures: 42.1, 15.1 min | 96 |
| slopvac, `merge_group`, 40 since 2026-12-12 | everything but `Rust`, `Full test suite`, `Golden check` | no green run | 23 of 32 failures: 91.7, at most 61.0 min | 198 |
| platevault, `merge_group`, 11 | `Frontend lint`, typecheck, `Rust guards`, two drift checks, supply chain | 2.2 (2.8) min | 0 of 1 failure | none |
| platevault, the same, with clippy, doctests and unit tests in the fast stage | 10 jobs | 15.5 (20.0) min | | |
| slopvac, `pull_request`, 20 | as above | 4.4 (4.5) min | 2 of 3 failures | 52 |
| frontmatter-spans, `pull_request`, 33 | every job but the OS legs | 1.0 (1.3) min | 2 of 3 failures | 2 |

Further facts from the same runs:

- In benchhand-next, `lint` runs 3.4 minutes but ends 10.8 minutes into the run, at the median of
  its failures. On a hosted runner it starts 11.3 minutes after the run, and on the pool 5.7.
- In slopvac, the first job of a merge group starts 12.4 minutes after the run, and the gate
  reports at 91.7 minutes. Its merge groups wait in the hosted queue.
- 6 benchhand-next groups failed in a test shard. With `strategy.fail-fast: true`, the replay
  moves their gate from 43.0 to 24.9 minutes at the median.

### Options

- **A, staged.** The fast jobs run first. A fast gate judges them. The slow jobs `needs:` the
  fast gate and are skipped when it fails, so `ci-gate` reports when the fast stage ends. Success
  costs the length of the fast stage, about 2 to 4 minutes for a lean fast stage. The slow jobs
  of a failed fast stage never take a runner or a pool slot. No new grant.
- **B, parallel plus cancel on the first failure.** Every job starts at once, and a failing job
  cancels the run through `POST /actions/runs/{id}/cancel`. It needs `actions: write`, which can
  also cancel and re-run other workflows and delete caches and artifacts. Repository code must
  never hold that grant, so a separate watcher job polls the run for its whole length. The watcher
  holds a hosted slot in queues that are already full. A fork PR's token is read-only, so fork
  PRs get no cancel. It conflicts with the rule that a `merge_group` run is never cancelled. In
  the replay, B reports sooner than A: in benchhand-next at 18.6 minutes for all 20 failures,
  and in slopvac at 37.1. It saves slightly fewer runner minutes in benchhand-next (1,325
  against 1,392) and slightly more in slopvac (5,338 against 4,762). A variant that cancels
  only after a failed fast stage saves 1,092 and 1,381.
- **C, hybrid.** Staged on `merge_group` and `push`, parallel on `pull_request`. GitHub
  resolves `needs:` before `if:`, so a job that `needs:` the fast gate waits for it on every
  event. A workflow that stages one event and runs another in parallel therefore needs B's
  cancel grant or a second copy of each slow job. Staging costs a PR 1.0 to 4.4 minutes at
  the median, measured above.

### Decision

**A, on every event of a workflow that opts in.**

- The template and the standard mark integration, sharded, end-to-end and heavy lanes
  `stage: slow`. Lint, format, type-check, build and unit tests stay fast.
- B is not adopted: its grant, its watcher and the queue conflict cost more than its extra
  minutes save. C is not adopted: the PR side would need B's grant.
- A PR still shows each failing fast job as its own check as soon as it ends. Agents watch with
  `gh pr checks --watch --fail-fast`.
- A failing fast stage on a PR hides the slow results until the next push. That is the price of
  staging there.

Rules for the template and the standard:

1. **The fast stage stays short.** Its jobs end within about 5 minutes of the run's start at the
   median. A job that does not fit is slow. In platevault, clippy, doctests and unit tests in
   the fast stage raise the success cost from 2.2 to 15.5 minutes.
2. **Small repositories do not stage.** Stage only under two conditions. The slow stage runs 10
   minutes or more. It also runs at least three times as long as the fast stage. frontmatter-spans uses 5 runner minutes per PR
   run and would save 2.
3. **Shards fail fast in the queue.** test.yml takes `fail-fast-events`. The template passes
   `["merge_group"]`. OS and version matrices keep `fail-fast: false`.
4. **The heavy tier is slow, not a third stage.** A heavy lane (`tier: heavy`) takes
   `stage: slow` and runs beside the other slow jobs. Chaining it after the slow stage would
   add the slow stage's length to every release PR and nightly run. It would save time only
   when a slow job fails on those rare runs.
5. **Pool routing.** plan.yml's selectors run when the plan does, so a slow job uses an idle
   check that is one fast stage old. Routing stays best-effort. A routed job that finds no slot
   waits for one, as before. When a repository calls select-runner.yml once per slow job, that
   selector also `needs:` the fast gate. It then checks the pool when the job is about to start,
   and is skipped when the fast stage fails.

### How plan and ci-gate express the stages

- **Lane file.** A lane takes `stage: fast` (the default) or `stage: slow`. A lane file without
  `stage` keeps today's behavior. plan.yml outputs `stages` (a JSON object, lane to stage) and
  `staged` (`true` when a lane is slow).
- **Fast gate.** A caller job `fast-gate` calls ci-gate.yml with `stage: fast` and
  `stages: ${{ needs.plan.outputs.stages }}`. It `needs:` the planner and the fast jobs. It
  compares the fast plan keys with its gated jobs and ignores slow lanes. It passes a PR that
  is not ready for review when its fast jobs pass, because the required gate fails that PR. It
  passes when the plan selects no fast job.
- **Slow jobs.** A slow job `needs: [plan, fast-gate]` and runs
  `if: ${{ !cancelled() && needs.fast-gate.outputs.verdict == 'pass' && fromJSON(needs.plan.outputs.lanes).<lane> }}`.
  The test reads the verdict output, so it also holds for a gate in `dry-run`.
- **Required gate.** `ci-gate` adds `fast-gate` to its `needs`, and passes
  `stage-gate: fast-gate` and `stages`. That job is no lane. It must succeed. A slow job that the
  plan selected and that was skipped after a failed fast stage is reported as
  `<job>: selected, skipped because the fast stage failed`. The gate still fails, now within
  minutes.
- Callers that change nothing keep today's results: every new input and output is optional, and
  a lane without `stage` is fast. The change is minor ([README.md](README.md)), released as
  v1.6.0.
