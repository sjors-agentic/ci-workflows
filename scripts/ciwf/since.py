"""nightly-since.yml: has the default branch moved since the last successful nightly? (docs/test-tiers.md)

`python -m ciwf.since` reads the last successful **scheduled** run of the caller's workflow on the
default branch and compares its head commit with the run's head commit. It writes:

- `changed`: `false` only when that run's head equals this run's head, so the heavy tier would
  test the same commit again, and the last run that tested that head started less than `max-age-hours`
  before this run started; `true` otherwise. A successful skip counts as a success, so the check replays the rule over
  the successful runs at that head to find the last run that tested it.
  So with the default of 168 a daily nightly runs the heavy tier on an unchanged branch about once a week,
  while the jobs that do not need this check (the audits) run every night. Every read failure is `true`
  (fail closed to run);
- `since-sha`: the head of the last successful scheduled run, or empty when there is none;
- `head-sha`: this run's head;
- `range`: `<since>..<head>`, or empty;
- `reason`: one line on why.

Only scheduled runs count: a manual run may skip the heavy tier, so it never stands in for a
nightly. The step summary names the commit range and lists its commits (up to 50), so a failure
between two nightlies can be traced to a commit.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from itertools import takewhile
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

MAX_LISTED = 50
DEFAULT_MAX_AGE_HOURS = 168
# Successful scheduled runs per page, and the pages read per check. More successes at one head run the suite.
RUN_PAGE = 100
MAX_PAGES = 10


@dataclass
class Since:
    changed: bool
    since_sha: str
    head_sha: str
    reason: str
    commits: list[dict[str, Any]]
    total: int = 0

    @property
    def range(self) -> str:
        return f"{self.since_sha}..{self.head_sha}" if self.since_sha else ""


def workflow_file(workflow_ref: str, override: str) -> str:
    """The caller's workflow file name, from GITHUB_WORKFLOW_REF (owner/repo/.github/workflows/x.yml@ref)."""
    if override:
        return override.rsplit("/", 1)[-1]
    path = workflow_ref.split("@", 1)[0]
    name = path.rsplit("/", 1)[-1]
    if not name.endswith((".yml", ".yaml")):
        raise CiwfError(f"cannot read the workflow file from GITHUB_WORKFLOW_REF '{workflow_ref}'; pass the workflow input")
    return name


def scheduled_successes(api: Api, workflow: str, branch: str) -> tuple[list[dict[str, Any]], bool]:
    """The newest successful scheduled runs, newest first, and whether they reach past the newest run's head.

    Pages until a run has another head than the newest one, or the runs end. False when MAX_PAGES pages all hold
    the newest head: the first run at that head, the one that tested it, is out of reach."""
    runs: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        batch = list(
            api.get(
                f"/repos/{{repo}}/actions/workflows/{workflow}/runs",
                {"branch": branch, "event": "schedule", "status": "success", "per_page": RUN_PAGE, "page": page},
            )["workflow_runs"]
        )
        runs += batch
        if len(batch) < RUN_PAGE or any(r.get("head_sha") != runs[0].get("head_sha") for r in batch):
            return runs, True
    return runs, False


def started_at(run: Any) -> datetime | None:
    """When the run started, or None when the answer is no run object or carries no readable, zoned start time."""
    if not isinstance(run, dict):
        return None
    stamp = str(run.get("run_started_at") or run.get("created_at") or "")
    try:
        started = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return started if started.tzinfo else None


def last_full_run(streak: list[dict[str, Any]], max_age_hours: float) -> tuple[dict[str, Any], datetime] | None:
    """The newest run of `streak` (successful runs at one head, oldest first) that ran the heavy tier.

    A successful skip is a success too, so the list alone does not say which runs tested the head. The first run
    at a head ran it: its head differed from the run before. Each later run ran it when it started max_age_hours
    or more after the previous run that did. None when a start time is unreadable."""
    first = started_at(streak[0])
    if first is None:
        return None
    ran, ran_at = streak[0], first
    for run in streak[1:]:
        at = started_at(run)
        if at is None:
            return None
        if (at - ran_at).total_seconds() / 3600 >= max_age_hours:
            ran, ran_at = run, at
    return ran, ran_at


def evaluate(
    api: Api, *, workflow: str, branch: str, head: str, max_age_hours: float = DEFAULT_MAX_AGE_HOURS, now: datetime
) -> Since:
    """The pure part: every API failure becomes changed=true with the error as the reason. max_age_hours 0 turns
    the age rule off. `now` is when this run started, the same stamp a later run's replay reads for it."""
    try:
        runs, complete = scheduled_successes(api, workflow, branch)
    except ApiError as exc:
        return Since(True, "", head, f"could not read the last successful nightly of {workflow} ({exc}); the heavy tier runs", [])
    if not runs:
        return Since(True, "", head, f"no successful scheduled run of {workflow} on {branch} yet; the heavy tier runs", [])
    last = runs[0]
    since = str(last.get("head_sha") or "")
    if since == head:
        unchanged = f"no commit on {branch} since run {last.get('id')} ({since[:12]})"
        if not max_age_hours:
            return Since(False, since, head, f"{unchanged}, and max-age-hours is 0; the heavy tier is skipped", [])
        streak = list(reversed(list(takewhile(lambda r: r.get("head_sha") == head, runs))))
        if not complete:
            return Since(
                True,
                since,
                head,
                f"{unchanged}, but its {len(streak)} successful runs do not reach the first one, which tested it;"
                " the heavy tier runs",
                [],
            )
        full = last_full_run(streak, max_age_hours)
        if full is None:
            return Since(
                True, since, head, f"{unchanged}, but a run on this head has no readable start time; the heavy tier runs", []
            )
        run, at = full
        age = (now - at).total_seconds() / 3600
        window = f"the last run that tested it, {run.get('id')}, started {age:.1f} h ago (max-age-hours {max_age_hours:g})"
        if age >= max_age_hours:
            return Since(True, since, head, f"{unchanged}, but {window}; the heavy tier runs", [])
        return Since(False, since, head, f"{unchanged}, and {window}; the heavy tier is skipped", [])
    try:
        cmp = api.get(f"/repos/{{repo}}/compare/{since}...{head}")
    except ApiError as exc:
        return Since(True, since, head, f"{branch} moved since run {last.get('id')}; the commit list is unavailable ({exc})", [])
    commits = list(cmp.get("commits") or [])
    total = int(cmp.get("total_commits") or len(commits))
    return Since(True, since, head, f"{total} commit(s) on {branch} since run {last.get('id')} ({since[:12]})", commits, total)


def summary(s: Since, repo: str, server: str) -> str:
    lines = ["### nightly-since", "", f"{s.reason}.", ""]
    if s.since_sha:
        lines += [f"Range: [`{s.since_sha[:12]}..{s.head_sha[:12]}`]({server}/{repo}/compare/{s.since_sha}...{s.head_sha})", ""]
    if s.commits:
        shown = s.commits[-MAX_LISTED:]
        lines += ["| Commit | Author | Subject |", "|---|---|---|"]
        for c in reversed(shown):
            sha = str(c.get("sha", ""))
            commit = c.get("commit") or {}
            subject = (str(commit.get("message") or "").splitlines() or [""])[0]
            author = (c.get("author") or {}).get("login") or (commit.get("author") or {}).get("name", "")
            lines.append(f"| [`{sha[:12]}`]({server}/{repo}/commit/{sha}) | {author} | {subject.replace('|', '/')} |")
        if s.total > len(shown):
            lines.append(f"\n{s.total - len(shown)} older commit(s) not listed.")
    return "\n".join(lines)


def max_age() -> float:
    raw = gha.env("CIWF_MAX_AGE_HOURS").strip() or str(DEFAULT_MAX_AGE_HOURS)
    try:
        hours = float(raw)
    except ValueError:
        hours = -1
    if hours < 0:
        raise CiwfError(f"max-age-hours must be a number of hours, 0 or more, not '{raw}'")
    return hours


def main() -> int:
    repo = gha.env("GITHUB_REPOSITORY")
    event = gha.env("GITHUB_EVENT_NAME")
    head = gha.env("CIWF_HEAD_SHA") or gha.env("GITHUB_SHA")
    always = gha.env_bool("CIWF_ALWAYS_CHECK")
    hours = max_age()  # a typo fails the job instead of hiding behind the fail-closed fallback
    if event != "schedule" and not always:
        s = Since(True, "", head, f"{event} is not a schedule; the heavy tier runs", [])
    else:
        try:
            api = Api(gha.env("CIWF_READ_TOKEN"), repo)
            workflow = workflow_file(gha.env("GITHUB_WORKFLOW_REF"), gha.env("CIWF_WORKFLOW"))
            branch = gha.env("CIWF_BRANCH") or gha.env("CIWF_DEFAULT_BRANCH")
            if not branch:
                branch = api.get("/repos/{repo}")["default_branch"]
            now = started_at(api.get(f"/repos/{{repo}}/actions/runs/{gha.env('GITHUB_RUN_ID')}"))
            if now is None:
                raise CiwfError("this run has no readable start time")
            s = evaluate(api, workflow=workflow, branch=branch, head=head, max_age_hours=hours, now=now)
        except (ApiError, CiwfError) as exc:
            s = Since(True, "", head, f"could not check the last nightly ({exc}); the heavy tier runs", [])
    gha.write_outputs(
        {
            "changed": str(s.changed).lower(),
            "since-sha": s.since_sha,
            "head-sha": s.head_sha,
            "range": s.range,
            "reason": s.reason,
        }
    )
    gha.write_summary(summary(s, repo, os.environ.get("GITHUB_SERVER_URL", "https://github.com")))
    print(f"changed={str(s.changed).lower()} {s.reason}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
