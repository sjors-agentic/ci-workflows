"""nightly-since.yml: has the default branch moved since the last successful nightly? (docs/test-tiers.md)

`python -m ciwf.since` reads the last successful **scheduled** run of the caller's workflow on the
default branch and compares its head commit with the run's head commit. It writes:

- `changed`: `false` only when that run's head equals this run's head, so the heavy tier would
  test the same commit again, and that run started less than `max-age-hours` ago; `true` otherwise.
  So a daily nightly runs the full suite every day even on an unchanged branch, and only a schedule
  more frequent than daily skips. Every read failure is `true` (fail closed to run);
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
from datetime import UTC, datetime
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

MAX_LISTED = 50
DEFAULT_MAX_AGE_HOURS = 20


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


def last_scheduled_success(api: Api, workflow: str, branch: str) -> dict[str, Any] | None:
    runs = api.get(
        f"/repos/{{repo}}/actions/workflows/{workflow}/runs",
        {"branch": branch, "event": "schedule", "status": "success", "per_page": 1},
    )["workflow_runs"]
    return runs[0] if runs else None


def age_hours(run: dict[str, Any], now: datetime) -> float | None:
    """Hours since the run started, or None when the run carries no readable start time."""
    stamp = str(run.get("run_started_at") or run.get("created_at") or "")
    try:
        started = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return (now - started).total_seconds() / 3600 if started.tzinfo else None


def evaluate(
    api: Api, *, workflow: str, branch: str, head: str, max_age_hours: float = DEFAULT_MAX_AGE_HOURS, now: datetime
) -> Since:
    """The pure part: every API failure becomes changed=true with the error as the reason. max_age_hours 0 turns
    the age rule off."""
    try:
        last = last_scheduled_success(api, workflow, branch)
    except ApiError as exc:
        return Since(True, "", head, f"could not read the last successful nightly of {workflow} ({exc}); the heavy tier runs", [])
    if not last:
        return Since(True, "", head, f"no successful scheduled run of {workflow} on {branch} yet; the heavy tier runs", [])
    since = str(last.get("head_sha") or "")
    if since == head:
        age = age_hours(last, now)
        unchanged = f"no commit on {branch} since run {last.get('id')} ({since[:12]})"
        if max_age_hours and (age is None or age >= max_age_hours):
            started = "has no readable start time" if age is None else f"started {age:.1f} h ago"
            return Since(
                True,
                since,
                head,
                f"{unchanged}, but that run {started} (max-age-hours {max_age_hours:g}); the heavy tier runs",
                [],
            )
        return Since(False, since, head, f"{unchanged}; the heavy tier is skipped", [])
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
            s = evaluate(api, workflow=workflow, branch=branch, head=head, max_age_hours=hours, now=datetime.now(UTC))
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
