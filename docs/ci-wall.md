# CI wall time

`scripts/ciwf/ci_wall.py` reads the wall time of CI runs from the GitHub REST API. It only reads.
It is a script for people, not a workflow: run it from a checkout, with an authenticated `gh`.

## What it measures

The timing unit is one **workflow run attempt**. Its wall time runs from the earliest job creation to
the latest job completion, over the jobs that were not skipped. That includes time spent waiting for a
runner and advisory jobs that do not gate the change. The clock does not start at the first job that
runs, because a long queue is part of what a developer waits for.

A pull request update or merge-group request often starts more than one workflow. `updates.csv`
also gives the wall **across the sibling workflows**. It runs from the earliest creation to the
latest completion, and is not the sum of their walls. A late benchmark result counts. Hours between a push and a
later retitle do not.

A span from the first to the last verdict of one head SHA mixes repeated executions, later events
and retries. Per-attempt rows show where the time went.

## The grouping heuristic

Neither a head SHA nor a time window proves that two runs belong to the same update. The collector
groups first attempts with the same event and head SHA. A run joins a group when it starts within 120 s
of the group's earliest run. The collector reads that start from the `created_at` of the run listing,
kept in the `run_created` column of `attempts.csv`. It does not use job times for placement, so one
failed read of jobs does not merge a push with a retitle hours later. Job times still drive the wall.
The `grouping` column of `updates.csv` says `head_sha+120s` so readers know.

A group's wall is `unknown` when a member is incomplete, has missing timestamps or failed to load.
A sibling with no jobs yet, because it waits in the queue, stays in the group. So does a sibling that
fails to start. Either one makes the wall `unknown`, so a finished 60 s sibling never stands in for the
update wall. A group is also `unknown` when a member has no run creation time to place it.

### Boundary groups

`--limit` and the 1,000-run API cap cut the run listing at its oldest run. A sibling of a group near
that cut may sit just outside the listing. The collector marks every group whose earliest run starts
within 120 s of the oldest listed run as a **boundary group**. It sets `boundary` to `true` in
`updates.csv`, gives an `unknown` wall, and leaves the group out of the budget counts. The summary
counts these groups. Their outcome is partial, because an unseen sibling may fail. Attempt
figures still respect the limit, and they do not depend on grouping.

## Usage

Pull requests of one month, newest 200 runs:

```sh
cd scripts
python -m ciwf.ci_wall --repo nightwatch-astro/skymath --event pull_request \
  --since 2025-06-01 --until 2025-06-30 --limit 200 --out /tmp/skymath-pr
```

Pull requests and merge queue together:

```sh
cd scripts
python -m ciwf.ci_wall --repo sjors-agentic/ci-workflows \
  --event pull_request --event merge_group --out /tmp/ci-workflows-wall
```

`--since` and `--until` are `YYYY-MM-DD` and apply to the run creation date. `--limit` caps the runs
read per event. Python standard library only; every read goes through `gh api`.

## Outputs

| File | Content |
|---|---|
| `jobs.jsonl` | one row per job: repo, run, attempt, workflow, event, head SHA, job id, name, labels, runner, conclusion, `created_at`, `started_at`, `completed_at` |
| `attempts.csv` | one row per (repo, run, attempt): conclusion, `wall_s`, the last job with its link, its `queue_s` (created to started) and `exec_s` (started to completed), `run_created` (attempt 1 only), `retry` and `flags` |
| `updates.csv` | one row per group of sibling workflows: `wall_s` or `unknown`, the `grouping` heuristic, `boundary`, outcome, run ids and workflow names |
| `summary.md` | per requested repository and event: counts, median, p95 and max of attempt and update wall, budget count, and links to the five slowest attempts |

`flags` in `attempts.csv` holds zero or more of:

- `incomplete`: the attempt or a non-skipped job has not completed, or has no `completed_at`.
- `missing-timestamps`: a job has no `created_at` or `started_at`, or its times are out of order.
- `api-error`: a read failed, so the row records missing data and not an empty result.
- `no-jobs`: the attempt has no non-skipped job, so it has no clock.

A flagged attempt has an empty `wall_s`. A job canceled while queued may have no `started_at`. The script does not flag that.

Budgets are 300 s for `pull_request` and 600 s for `merge_group`. Other events have no budget. The
summary judges successful attempts only. The summary counts failed, canceled and never-started attempts
next to them, and they never count as passing.

The summary lists retries (attempt above 1) apart and leaves them out of the wall figures. A retry may
rerun all jobs or only the failed ones, and the API does not say which. The summary does not call
a retry partial. The median keeps a half second, so walls of 300 s and 301 s give 300.5.

The summary has a section for every requested event. An event with no runs in the window shows
`Unverified: 0 runs observed`. That line marks missing data and no passing result. An event the
reader did not request has no section.

## Limits

- The runs API returns at most 1,000 runs for one query. The script warns when it hits that limit. Use a
  narrower `--since` and `--until`.
- A failed listing of runs stops the script. A failed read of one attempt becomes `api-error` and
  the script goes on. There are no retries.
- Updates use first attempts. A later retry does not extend the update wall. The script does not
  collect event actions, pull request identity or time to a final green result.
- Updates leave out attempts that finished with no non-skipped job and did not fail or get cancelled.
- Only the REST API is used, never GraphQL.
