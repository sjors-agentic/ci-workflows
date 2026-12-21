"""ci_wall: a read-only collector of CI wall time per workflow run attempt (docs/ci-wall.md).

    python -m ciwf.ci_wall --repo OWNER/REPO --event pull_request --event merge_group \\
        --since 2025-01-01 --until 2025-01-31 --limit 200 --out DIR

It reads the runs of one repository through `gh api` (REST only), and for every run each attempt
`1..run_attempt` with that attempt's jobs. It writes, into DIR:

- `jobs.jsonl`: one row per job, with the run, attempt, workflow, runner and timestamps;
- `attempts.csv`: one row per (repo, run_id, attempt) with its wall time and `flags`;
- `updates.csv`: sibling workflows of one code update (same event and head SHA, started within
  120 s of each other), with the wall across them;
- `summary.md`: count, median, p95, max and budget compliance per repository and event.

The wall of an attempt is the latest job completion minus the earliest job creation among the
non-skipped jobs, so runner waits and advisory jobs count. An API failure is missing data: the row
carries the flag `api-error`, never an empty result.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError

GROUPING = "head_sha+120s"
GROUP_WINDOW_S = 120
BUDGET_S = {"pull_request": 300, "merge_group": 600}
RUNS_PER_PAGE = 100
MAX_RUN_PAGES = 10  # the runs API returns at most 1,000 results per query
SLOWEST = 5

FLAG_INCOMPLETE = "incomplete"
FLAG_MISSING_TIMESTAMPS = "missing-timestamps"
FLAG_API_ERROR = "api-error"
FLAG_NO_JOBS = "no-jobs"

ATTEMPT_COLUMNS = [
    "repo",
    "run_id",
    "attempt",
    "workflow",
    "event",
    "head_sha",
    "head_branch",
    "conclusion",
    "first_created",
    "last_completed",
    "wall_s",
    "last_job",
    "last_job_url",
    "queue_s",
    "exec_s",
    "partial_retry",
    "flags",
    "url",
]
UPDATE_COLUMNS = [
    "repo",
    "event",
    "head_sha",
    "grouping",
    "first_created",
    "last_completed",
    "wall_s",
    "outcome",
    "run_ids",
    "workflows",
]

# One `gh api` read: (endpoint, paginate) -> the decoded response pages. Raises GhError on failure.
GhApi = Callable[[str, bool], list[Any]]


class GhError(Exception):
    """A `gh api` call failed or returned something unusable."""


def decode_pages(text: str) -> list[Any]:
    """`gh api --paginate` prints one JSON document per page, back to back."""
    decoder = json.JSONDecoder()
    pages: list[Any] = []
    pos = 0
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        try:
            doc, pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            raise GhError(f"unreadable JSON ({exc})") from exc
        pages.append(doc)
    return pages


def gh_api(endpoint: str, paginate: bool) -> list[Any]:
    cmd = ["gh", "api", endpoint] + (["--paginate"] if paginate else [])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise GhError("the gh CLI is not installed") from exc
    if proc.returncode != 0:
        raise GhError(f"gh api {endpoint} exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    pages = decode_pages(proc.stdout)
    if not pages:
        raise GhError(f"gh api {endpoint} returned no data")
    return pages


@dataclass
class AttemptRow:
    repo: str
    run_id: int
    attempt: int
    workflow: str
    event: str
    head_sha: str
    head_branch: str
    conclusion: str
    first_created: str
    last_completed: str
    wall_s: int | None
    last_job: str
    last_job_url: str
    queue_s: int | None
    exec_s: int | None
    flags: list[str] = field(default_factory=list)
    url: str = ""

    @property
    def partial_retry(self) -> bool:
        return self.attempt > 1

    @property
    def idle(self) -> bool:
        """Fetched fine, but no non-skipped job: the attempt has no clock."""
        return FLAG_NO_JOBS in self.flags and FLAG_API_ERROR not in self.flags

    @property
    def outcome(self) -> str:
        return outcome(self.conclusion)


@dataclass
class UpdateRow:
    repo: str
    event: str
    head_sha: str
    first_created: str
    last_completed: str
    wall_s: int | None
    outcome: str
    run_ids: list[int]
    workflows: list[str]


def outcome(conclusion: str) -> str:
    if conclusion == "success":
        return "success"
    if conclusion in ("failure", "timed_out", "startup_failure"):
        return "failure"
    if conclusion == "cancelled":
        return "cancelled"
    return "other"


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def seconds(start: datetime | None, end: datetime | None) -> int | None:
    return None if start is None or end is None else int((end - start).total_seconds())


def jobs_of(pages: list[Any]) -> list[dict[str, Any]]:
    """Flatten the pages of an attempt's jobs and drop repeated job ids."""
    seen: set[Any] = set()
    jobs: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("jobs"), list):
            raise GhError("a jobs page has no 'jobs' list")
        for job in page["jobs"]:
            if job.get("id") in seen:
                continue
            seen.add(job.get("id"))
            jobs.append(job)
    return jobs


def job_row(repo: str, run: dict[str, Any], attempt: int, job: dict[str, Any]) -> dict[str, Any]:
    return {
        "repo": repo,
        "run_id": run["id"],
        "attempt": attempt,
        "workflow": run.get("name") or job.get("workflow_name") or "",
        "event": run.get("event") or "",
        "head_sha": run.get("head_sha") or job.get("head_sha") or "",
        "job_id": job.get("id"),
        "name": job.get("name") or "",
        "labels": job.get("labels") or [],
        "runner_name": job.get("runner_name"),
        "conclusion": job.get("conclusion"),
        "status": job.get("status"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
        "url": job.get("html_url") or "",
    }


def timeline_flags(job: dict[str, Any]) -> list[str]:
    """What is wrong with one non-skipped job's timestamps."""
    flags = []
    created, started, completed = (parse_ts(job.get(k)) for k in ("created_at", "started_at", "completed_at"))
    if job.get("status") != "completed" or completed is None:
        flags.append(FLAG_INCOMPLETE)
    # A job cancelled in the queue may never get a start time.
    start_missing = started is None and job.get("conclusion") != "cancelled"
    ordered = [t for t in (created, started, completed) if t is not None]
    if created is None or start_missing or ordered != sorted(ordered):
        flags.append(FLAG_MISSING_TIMESTAMPS)
    return flags


def build_attempt(
    repo: str, run: dict[str, Any], attempt: int, meta: dict[str, Any] | None, jobs: list[dict[str, Any]] | None
) -> AttemptRow:
    """One attempt row. `meta` or `jobs` is None when its API call failed."""
    source = meta if meta is not None else run
    flags: list[str] = []
    if meta is None or jobs is None:
        flags.append(FLAG_API_ERROR)
    if meta is not None and meta.get("status") != "completed":
        flags.append(FLAG_INCOMPLETE)
    counted = [j for j in jobs or [] if j.get("conclusion") != "skipped"]
    if jobs is not None and not counted:
        flags.append(FLAG_NO_JOBS)
    for job in counted:
        flags += timeline_flags(job)
    flags = list(dict.fromkeys(flags))

    created = [t for t in (parse_ts(j.get("created_at")) for j in counted) if t]
    finished = [(t, j) for j in counted if (t := parse_ts(j.get("completed_at")))]
    first = min(created) if created else None
    last_time, last = max(finished, key=lambda p: p[0]) if finished else (None, None)
    wall = seconds(first, last_time) if not flags else None
    return AttemptRow(
        repo=repo,
        run_id=run["id"],
        attempt=attempt,
        workflow=str(source.get("name") or run.get("name") or ""),
        event=str(source.get("event") or run.get("event") or ""),
        head_sha=str(source.get("head_sha") or run.get("head_sha") or ""),
        head_branch=str(source.get("head_branch") or run.get("head_branch") or ""),
        conclusion=str((meta or {}).get("conclusion") or ""),
        first_created=first.isoformat() if first else "",
        last_completed=last_time.isoformat() if last_time else "",
        wall_s=wall,
        last_job=str(last.get("name") or "") if last else "",
        last_job_url=str(last.get("html_url") or "") if last else "",
        queue_s=seconds(parse_ts(last.get("created_at")), parse_ts(last.get("started_at"))) if last else None,
        exec_s=seconds(parse_ts(last.get("started_at")), parse_ts(last.get("completed_at"))) if last else None,
        flags=flags,
        url=f"https://github.com/{repo}/actions/runs/{run['id']}/attempts/{attempt}",
    )


def collect_attempts(repo: str, run: dict[str, Any], gh: GhApi) -> tuple[list[AttemptRow], list[dict[str, Any]]]:
    """Attempts 1..run_attempt of one run, and their job rows."""
    attempts: list[AttemptRow] = []
    rows: list[dict[str, Any]] = []
    for n in range(1, int(run.get("run_attempt") or 1) + 1):
        base = f"repos/{repo}/actions/runs/{run['id']}/attempts/{n}"
        meta: dict[str, Any] | None
        jobs: list[dict[str, Any]] | None
        try:
            meta = gh(base, False)[0]
            if not isinstance(meta, dict):
                raise GhError("the attempt is not an object")
        except GhError:
            meta = None
        try:
            jobs = jobs_of(gh(f"{base}/jobs?per_page=100", True))
        except GhError:
            jobs = None
        attempts.append(build_attempt(repo, run, n, meta, jobs))
        rows += [job_row(repo, run, n, j) for j in jobs or []]
    return attempts, rows


def created_filter(since: date | None, until: date | None) -> str:
    if since and until:
        return f"{since.isoformat()}..{until.isoformat()}"
    if since:
        return f">={since.isoformat()}"
    if until:
        return f"<={until.isoformat()}"
    return ""


def list_runs(
    repo: str, event: str, since: date | None, until: date | None, limit: int | None, gh: GhApi
) -> list[dict[str, Any]]:
    """Runs of one event, newest first. A failure here is fatal: nothing is known about the window."""
    query = f"event={event}&per_page={RUNS_PER_PAGE}"
    window = created_filter(since, until)
    if window:
        query += f"&created={window}"
    runs: list[dict[str, Any]] = []
    seen: set[int] = set()
    for page in range(1, MAX_RUN_PAGES + 1):
        try:
            doc = gh(f"repos/{repo}/actions/runs?{query}&page={page}", False)[0]
            batch = doc["workflow_runs"]
        except (GhError, KeyError, TypeError) as exc:
            raise CiwfError(f"cannot list {event} runs of {repo}: {exc}") from exc
        for run in batch:
            if run["id"] not in seen:
                seen.add(run["id"])
                runs.append(run)
        if limit is not None and len(runs) >= limit:
            return runs[:limit]
        if len(batch) < RUNS_PER_PAGE:
            return runs
    gha.annotate(
        "warning",
        f"{repo} {event}: {MAX_RUN_PAGES * RUNS_PER_PAGE} runs is the API maximum for one window; narrow --since and --until",
    )
    return runs


def collect(
    repo: str, events: list[str], since: date | None, until: date | None, limit: int | None, gh: GhApi
) -> tuple[list[dict[str, Any]], list[AttemptRow]]:
    jobs: list[dict[str, Any]] = []
    attempts: list[AttemptRow] = []
    for event in events:
        for run in list_runs(repo, event, since, until, limit, gh):
            a, j = collect_attempts(repo, run, gh)
            attempts += a
            jobs += j
    return jobs, attempts


def update_outcome(members: list[AttemptRow]) -> str:
    outcomes = [m.outcome for m in members if m.conclusion != "skipped"]
    for kind in ("failure", "cancelled", "other"):
        if kind in outcomes:
            return kind
    return "success" if outcomes else "other"


def make_update(members: list[AttemptRow], *, known: bool) -> UpdateRow:
    first = min((m.first_created for m in members if m.first_created), default="")
    last = max((m.last_completed for m in members if m.last_completed), default="")
    wall = seconds(parse_ts(first), parse_ts(last)) if known and first and last else None
    return UpdateRow(
        repo=members[0].repo,
        event=members[0].event,
        head_sha=members[0].head_sha,
        first_created=first,
        last_completed=last,
        wall_s=wall,
        outcome=update_outcome(members),
        run_ids=[m.run_id for m in members],
        workflows=sorted({m.workflow for m in members}),
    )


def group_updates(attempts: list[AttemptRow]) -> list[UpdateRow]:
    """Sibling workflows of one code update: first attempts with one event and head SHA whose first job
    was created within GROUP_WINDOW_S of the group's earliest. The wall runs from the earliest creation to
    the latest completion across the group, and is unknown when any member lacks a trustworthy wall."""
    keys: dict[tuple[str, str, str], list[AttemptRow]] = {}
    for a in attempts:
        if a.attempt == 1 and not a.idle:
            keys.setdefault((a.repo, a.event, a.head_sha), []).append(a)
    updates: list[UpdateRow] = []
    for members in keys.values():
        if any(not m.first_created for m in members):
            updates.append(make_update(members, known=False))
            continue
        members.sort(key=lambda m: m.first_created)
        group: list[AttemptRow] = []
        origin = datetime.min
        for m in members:
            created = parse_ts(m.first_created) or origin
            if group and (created - origin).total_seconds() > GROUP_WINDOW_S:
                updates.append(make_update(group, known=all(g.wall_s is not None for g in group)))
                group = []
            if not group:
                origin = created
            group.append(m)
        updates.append(make_update(group, known=all(g.wall_s is not None for g in group)))
    return updates


def percentile(values: list[int], q: float) -> int:
    """Nearest-rank percentile of a non-empty list."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def stats_row(label: str, walls: list[int], budget: int | None, *, judge: bool) -> str:
    if not walls:
        return f"| {label} | 0 | | | | |"
    if not judge:
        over = "not judged"
    elif budget is None:
        over = "no budget"
    else:
        over = f"{sum(w > budget for w in walls)}/{len(walls)}"
    return f"| {label} | {len(walls)} | {int(statistics.median(walls))} | {percentile(walls, 0.95)} | {max(walls)} | {over} |"


def outcome_counts(items: list[Any]) -> list[int]:
    return [sum(i.outcome == k for i in items) for k in ("success", "failure", "cancelled", "other")]


def summary(attempts: list[AttemptRow], updates: list[UpdateRow]) -> str:
    lines = [
        "# CI wall time",
        "",
        "Wall is in seconds. Budget compliance counts successful attempts and updates with a known wall only;",
        "failed, cancelled and never-started ones are listed beside them and never count as passing.",
        f"Update grouping is a heuristic (`{GROUPING}`). Retries (attempt > 1) are counted apart and left out of every wall figure.",
    ]
    for repo, event in sorted({(a.repo, a.event) for a in attempts}):
        budget = BUDGET_S.get(event)
        fresh = [a for a in attempts if (a.repo, a.event) == (repo, event) and a.attempt == 1]
        retries = sum(a.repo == repo and a.event == event and a.attempt > 1 for a in attempts)
        ups = [u for u in updates if (u.repo, u.event) == (repo, event)]
        lines += ["", f"## {repo} {event}", "", f"Budget: {f'{budget} s' if budget is not None else 'none'}", ""]
        lines += ["| | total | success | failure | cancelled | other | unknown wall |", "|---|---:|---:|---:|---:|---:|---:|"]
        lines.append(
            "| Attempts | "
            + " | ".join(str(n) for n in [len(fresh), *outcome_counts(fresh), sum(a.wall_s is None for a in fresh)])
            + " |"
        )
        lines.append(
            "| Updates | "
            + " | ".join(str(n) for n in [len(ups), *outcome_counts(ups), sum(u.wall_s is None for u in ups)])
            + " |"
        )
        lines += ["", f"Partial retries (attempt > 1): {retries}", ""]
        lines += ["| Wall | n | median | p95 | max | over budget |", "|---|---:|---:|---:|---:|---:|"]
        for label, items in (("Attempt", fresh), ("Update", ups)):
            known = [i for i in items if i.wall_s is not None]
            ok = [i.wall_s for i in known if i.outcome == "success" and i.wall_s is not None]
            rest = [i.wall_s for i in known if i.outcome != "success" and i.wall_s is not None]
            lines.append(stats_row(f"{label}, success", ok, budget, judge=True))
            lines.append(stats_row(f"{label}, not success", rest, budget, judge=False))
        slowest = sorted((a for a in fresh if a.wall_s is not None), key=lambda a: -(a.wall_s or 0))[:SLOWEST]
        if slowest:
            lines += ["", f"Slowest {len(slowest)} attempts:", ""]
            lines += [
                f"- [{a.workflow} run {a.run_id}]({a.url}): {a.wall_s} s, {a.conclusion or 'no conclusion'}" for a in slowest
            ]
    return "\n".join(lines) + "\n"


def attempt_csv_row(a: AttemptRow) -> dict[str, Any]:
    return {
        "repo": a.repo,
        "run_id": a.run_id,
        "attempt": a.attempt,
        "workflow": a.workflow,
        "event": a.event,
        "head_sha": a.head_sha,
        "head_branch": a.head_branch,
        "conclusion": a.conclusion,
        "first_created": a.first_created,
        "last_completed": a.last_completed,
        "wall_s": "" if a.wall_s is None else a.wall_s,
        "last_job": a.last_job,
        "last_job_url": a.last_job_url,
        "queue_s": "" if a.queue_s is None else a.queue_s,
        "exec_s": "" if a.exec_s is None else a.exec_s,
        "partial_retry": str(a.partial_retry).lower(),
        "flags": ";".join(a.flags),
        "url": a.url,
    }


def update_csv_row(u: UpdateRow) -> dict[str, Any]:
    return {
        "repo": u.repo,
        "event": u.event,
        "head_sha": u.head_sha,
        "grouping": GROUPING,
        "first_created": u.first_created,
        "last_completed": u.last_completed,
        "wall_s": "unknown" if u.wall_s is None else u.wall_s,
        "outcome": u.outcome,
        "run_ids": " ".join(str(i) for i in u.run_ids),
        "workflows": ";".join(u.workflows),
    }


def write_csv(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def write_outputs(out: Path, jobs: list[dict[str, Any]], attempts: list[AttemptRow]) -> list[UpdateRow]:
    out.mkdir(parents=True, exist_ok=True)
    updates = group_updates(attempts)
    (out / "jobs.jsonl").write_text("".join(json.dumps(j, sort_keys=True) + "\n" for j in jobs), encoding="utf-8")
    write_csv(out / "attempts.csv", ATTEMPT_COLUMNS, [attempt_csv_row(a) for a in attempts])
    write_csv(out / "updates.csv", UPDATE_COLUMNS, [update_csv_row(u) for u in updates])
    (out / "summary.md").write_text(summary(attempts, updates), encoding="utf-8")
    return updates


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"'{value}' is not a YYYY-MM-DD date") from exc


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="ciwf.ci_wall", description="Read-only CI wall time per workflow run attempt.")
    p.add_argument("--repo", required=True, help="OWNER/REPO")
    p.add_argument("--event", action="append", required=True, help="a workflow event, such as pull_request; repeatable")
    p.add_argument("--since", type=parse_date, help="first run creation date, YYYY-MM-DD")
    p.add_argument("--until", type=parse_date, help="last run creation date, YYYY-MM-DD")
    p.add_argument("--limit", type=int, help="most runs to read per event")
    p.add_argument("--out", required=True, type=Path, help="directory for the output files")
    return p.parse_args(argv)


def main(argv: list[str] | None = None, gh: GhApi = gh_api) -> int:
    args = parse_args(argv)
    if args.repo.count("/") != 1 or not all(args.repo.split("/")):
        raise CiwfError(f"--repo must be OWNER/REPO, not '{args.repo}'")
    if args.limit is not None and args.limit < 1:
        raise CiwfError("--limit must be at least 1")
    jobs, attempts = collect(args.repo, list(dict.fromkeys(args.event)), args.since, args.until, args.limit, gh)
    updates = write_outputs(args.out, jobs, attempts)
    flagged = sum(bool(a.flags) for a in attempts)
    print(f"{len(attempts)} attempts ({flagged} flagged), {len(jobs)} jobs, {len(updates)} updates written to {args.out}")
    return 0


if __name__ == "__main__":
    gha.run_main(main)
