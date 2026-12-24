"""ci-gate-carry.yml: the `ci-gate / verdict` of a metadata-only pull_request event (docs/ci-gate-carry.md).

A body edit, or a label other than the heavy label, changes nothing CI checks, so the caller skips its plan,
its lanes and ci-gate on it. This step reproduces the verdict of the newest real run of the same workflow for
the same PR head instead: the conclusion of that run's gate job. It waits while that run is in progress, up
to the job timeout, and fails closed when there is no real run, the gate did not succeed, the lookup fails
or the wait times out.

    python -m ciwf.carry_forward   # writes verdict=pass|fail, carried-run and reason
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.ghapi import API, Api, ApiError
from ciwf.pr_title import DEFAULT_TYPES
from ciwf.pr_title import check as check_title
from ciwf.release_pr import is_release_pr

# The name of this module's step in ci-gate-carry.yml. A gate job with a step of this name is a carried
# verdict, never a real one, so carried runs never carry each other forward.
CARRY_STEP = "carry-forward"
# The script stops waiting this long before the job timeout, so it can still report why.
TIMEOUT_MARGIN_SECONDS = 120
MIN_TIMEOUT_MINUTES = 3


@dataclass(frozen=True)
class Carry:
    """One lookup: `verdict` is pass, fail or wait; `run` is the real run read, 0 when none."""

    verdict: str
    run: int
    reason: str


def not_metadata_only(event_name: str, payload: dict[str, Any], *, bot_login: str, release_pr_head_ref: str,
                      heavy_label: str) -> str:  # fmt: skip
    """Why this event is not metadata-only, or "" when it is. Metadata-only is the caller template's
    predicate: a pull_request `edited` with no title or base change, or `labeled` with a label other than
    the heavy label, on a PR that is not a release PR. Any other event must run CI for real."""
    if event_name != "pull_request":
        return f"the event is {event_name or 'unknown'}, not pull_request"
    action = payload.get("action")
    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        return "the pull_request payload has no pull_request object"
    if is_release_pr(pr, bot_login, release_pr_head_ref):
        return "this is a release PR, which always runs CI in full"
    if action == "edited":
        changes = payload.get("changes") or {}
        changed = [k for k in ("title", "base") if k in changes]
        if changed:
            return f"the edit changes the {' and '.join(changed)}"
        return ""
    if action == "labeled":
        label = (payload.get("label") or {}).get("name") or ""
        if not isinstance(label, str) or not label.strip():
            return "the labeled event names no label"
        if heavy_label and label == heavy_label:
            return f"the label is {heavy_label}, which starts the heavy tier"
        return ""
    return f"the action is {action or 'unknown'}, not edited or labeled"


def gate_of(jobs: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """The job `name` among the jobs of one run attempt, or None."""
    mine = [j for j in jobs if j.get("name") == name]
    if not mine:
        return None
    return max(mine, key=lambda j: (j.get("run_attempt", 0), j.get("completed_at") or ""))


def is_legacy_metadata_run(run: dict[str, Any], jobs: list[dict[str, Any]]) -> bool:
    """A completed run in which every job was skipped: a metadata run of a caller without the carry. A run
    with no jobs (cancelled while pending) or any job that did not skip is not one."""
    return run.get("status") == "completed" and bool(jobs) and all(j.get("conclusion") == "skipped" for j in jobs)


def is_carried(job: dict[str, Any]) -> bool:
    return any(s.get("name") == CARRY_STEP for s in job.get("steps") or [])


def candidates(api: Api, own: dict[str, Any], pr: dict[str, Any]) -> list[dict[str, Any]]:
    """The pull_request runs of this workflow for this PR's head commit and branch that started before
    this run, newest first. A run that names other PRs only is another PR's and is dropped. A run that names
    no PR stays in the list, and `look` fails closed on it."""
    head = pr.get("head") or {}
    sha, ref = head.get("sha", ""), head.get("ref", "")
    repo = (head.get("repo") or {}).get("full_name", "")
    listed = api.paginate(
        f"/repos/{{repo}}/actions/workflows/{own['workflow_id']}/runs",
        {"head_sha": sha, "event": "pull_request", "branch": ref},
        key="workflow_runs",
    )
    out = []
    for r in listed:
        named = [p.get("number") for p in r.get("pull_requests") or []]
        if (
            r.get("id") != own["id"]
            and r.get("run_number", 0) < own["run_number"]
            and r.get("event") == "pull_request"
            and r.get("head_sha") == sha
            and r.get("head_branch") == ref
            and (r.get("head_repository") or {}).get("full_name") == repo
            and (not named or pr.get("number") in named)
        ):
            out.append(r)
    return sorted(out, key=lambda r: (r.get("run_number", 0), r.get("id", 0)), reverse=True)


def look(api: Api, own: dict[str, Any], pr: dict[str, Any], gate_job: str) -> Carry:
    """One pass over the candidates: the verdict of the newest real run, or wait while the newest
    candidate is still running (it may be the real run)."""
    sha = (pr.get("head") or {}).get("sha", "")
    for r in candidates(api, own, pr):
        rid = r["id"]
        if r.get("status") != "completed":
            return Carry("wait", rid, f"run {rid} is {r.get('status')}")
        if not r.get("pull_requests"):
            # A fork PR's runs and a merged sibling PR's runs both name no PR, so the run may not be this PR's.
            return Carry(
                "fail",
                rid,
                f"run {rid} for {sha[:12]} names no PR (a fork PR or a merged sibling); push, or re-run the real run",
            )
        attempt = r.get("run_attempt")
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            return Carry(
                "fail",
                rid,
                f"run {rid} reports no valid run_attempt ({attempt!r}), so its latest attempt is unknown. "
                f"Re-run run {rid} and then re-run this job, or push a commit",
            )
        # The latest attempt alone: an older attempt's gate never stands in for a newer attempt's.
        jobs = list(api.paginate(f"/repos/{{repo}}/actions/runs/{rid}/attempts/{attempt}/jobs", key="jobs"))
        job = gate_of(jobs, gate_job)
        if job is None:
            if is_legacy_metadata_run(r, jobs):
                print(f"run {rid}: every job skipped; a metadata run with no verdict")
                continue
            # Cancelled before the gate started, failed at startup, or otherwise unknown: it may be a real run
            # whose verdict differs, so an older verdict never stands in for it.
            return Carry(
                "fail",
                rid,
                f"run {rid} for {sha[:12]} has no {gate_job} job in attempt {attempt} (run conclusion "
                f"{r.get('conclusion')}). Push a commit, or re-run run {rid} and then re-run this job",
            )
        if is_carried(job):
            print(f"run {rid}: {gate_job} is a carried verdict; skipped")
            continue
        conclusion = job.get("conclusion")
        if conclusion != "success":
            return Carry(
                "fail",
                rid,
                f"the newest real run {rid} for {sha[:12]} ended {gate_job} {conclusion}. Fix it and push, "
                f"or re-run run {rid} and then re-run this job",
            )
        if not job.get("steps"):
            return Carry(
                "fail",
                rid,
                f"run {rid} reports {gate_job} success with no steps, so no gate ran. "
                f"Re-run run {rid} and then re-run this job, or push a commit",
            )
        # A re-run may have started since the listing: the gate read above counts only while the run is still
        # completed at that attempt. Otherwise wait for the new attempt.
        live = api.get(f"/repos/{{repo}}/actions/runs/{rid}") or {}
        if live.get("status") != "completed" or live.get("run_attempt") != attempt:
            return Carry(
                "wait",
                rid,
                f"run {rid} is now attempt {live.get('run_attempt')} {live.get('status')}, not completed attempt {attempt}",
            )
        return Carry("pass", rid, f"carried {gate_job} success from run {rid}")
    return Carry(
        "fail",
        0,
        f"no real CI run of this workflow for {sha[:12]} in PR #{pr.get('number')} to carry a verdict from. "
        "Push a commit, or close and reopen the PR",
    )


def carry(api: Api, run_id: int, pr: dict[str, Any], gate_job: str, *, wait_seconds: float, poll_seconds: float,
          sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
          title_rules: dict[str, Any] | None = None) -> Carry:  # fmt: skip
    """The carried verdict, polling while the newest candidate runs, for at most wait_seconds."""
    deadline = clock() + wait_seconds
    try:
        own = api.get(f"/repos/{{repo}}/actions/runs/{run_id}")
        while True:
            got = look(api, own, pr, gate_job)
            if got.verdict == "pass":
                return live_head(api, pr, got, title_rules)
            if got.verdict != "wait":
                return got
            if clock() + poll_seconds > deadline:
                return Carry(
                    "fail",
                    got.run,
                    f"timed out waiting for run {got.run}: {got.reason}. Re-run this job when run {got.run} ends",
                )
            print(f"{got.reason}; waiting {poll_seconds:g}s", flush=True)
            sleep(poll_seconds)
    except ApiError as exc:
        return Carry("fail", 0, f"the run lookup failed: {exc}. Re-run this job")


def live_head(api: Api, pr: dict[str, Any], got: Carry, title_rules: dict[str, Any] | None = None) -> Carry:
    """The carried pass, unless the PR changed while the job ran. A moved head fails: the new head's own run
    decides. With `title_rules` (pr-title on), the live title is checked with those rules: a title edited while
    the carry waited keeps the same head, so the event's title alone would let an unchecked title go green."""
    sha = (pr.get("head") or {}).get("sha", "")
    live = api.get(f"/repos/{{repo}}/pulls/{pr.get('number')}") or {}
    now = (live.get("head") or {}).get("sha", "")
    if now != sha:
        return Carry(
            "fail", got.run, f"the PR head moved to {now or 'an unknown commit'}; that commit's own run gives the verdict"
        )
    if title_rules is None:
        return got
    title = live.get("title")
    if not isinstance(title, str):
        return Carry("fail", got.run, "the PR re-read has no title, so the live title is unchecked. Re-run this job")
    try:
        errors = check_title(title, **title_rules)
    except CiwfError as exc:
        return Carry("fail", got.run, f"the live PR title could not be checked: {exc}")
    if errors:
        return Carry("fail", got.run, f'the PR title is now "{title}" and fails the check: {"; ".join(errors)}')
    event_title = pr.get("title")
    if title != event_title:
        gha.annotate("notice", f'carry-forward: the PR title changed from "{event_title}" to "{title}"; the new title passes')
    return got


def title_problem(title_check: bool, title_verdict: str) -> str:
    if not title_check or title_verdict == "pass":
        return ""
    if title_verdict == "fail":
        return "the PR title fails the check (step Check the title)"
    return "the title check did not finish"


def main() -> int:
    dry_run = gha.env_bool("CIWF_DRY_RUN")
    path = gha.env("GITHUB_EVENT_PATH")
    if not path or not os.path.isfile(path):
        raise CiwfError(f"carry-forward: no event payload at GITHUB_EVENT_PATH '{path}'")
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict):
        raise CiwfError("carry-forward: the event payload is not a JSON object")
    try:
        timeout = int(gha.env("CIWF_TIMEOUT_MINUTES", "0") or 0)
        poll = float(gha.env("CIWF_POLL_SECONDS", "30") or 30)
    except ValueError as exc:
        raise CiwfError("carry-forward: timeout-minutes and the poll interval must be numbers") from exc
    gate_job = gha.env_raw("CIWF_GATE_JOB").strip()
    raw_pr = payload.get("pull_request")
    pr: dict[str, Any] = raw_pr if isinstance(raw_pr, dict) else {}

    problems = []
    if timeout < MIN_TIMEOUT_MINUTES:
        problems.append(f"timeout-minutes must be at least {MIN_TIMEOUT_MINUTES}, not {timeout}")
    if not gate_job:
        problems.append("gate-job must name the gate job, for example 'ci-gate / verdict'")
    wrong = not_metadata_only(
        gha.env("GITHUB_EVENT_NAME"),
        payload,
        bot_login=gha.env("CIWF_BOT_LOGIN"),
        release_pr_head_ref=gha.env("CIWF_RELEASE_PR_HEAD_REF"),
        heavy_label=gha.env_raw("CIWF_HEAVY_LABEL"),
    )
    if wrong:
        # Both caller jobs would then report the gate in one run. The caller's `if` on the carry job must be
        # the exact complement of the one on ci-gate (docs/ci-gate-carry.md).
        problems.append(
            f"ci-gate-carry runs on metadata-only pull_request events only, and {wrong}. "
            "Make the caller's `if` on this job the exact complement of the one on ci-gate"
        )
    elif pr.get("draft") is True:
        problems.append("draft PR: CI did not run. Mark the PR ready for review")
    title_check = gha.env_bool("CIWF_TITLE_CHECK")
    title_rules: dict[str, Any] | None = None
    if title_check:
        # The pr-title inputs, under the names ciwf.pr_title reads, for the live title at the re-read.
        try:
            title_rules = {
                "types": gha.env("CIWF_TYPES") or DEFAULT_TYPES,
                "scope_pattern": gha.env("CIWF_SCOPE_PATTERN") or r"[a-z0-9._/-]+",
                "require_scope": gha.env_bool("CIWF_REQUIRE_SCOPE"),
                "allow_breaking": gha.env_bool("CIWF_ALLOW_BREAKING", True),
                "max_length": int(gha.env("CIWF_MAX_LENGTH", "0") or 0),
            }
        except (ValueError, CiwfError) as exc:
            problems.append(f"the pr-title inputs are invalid: {exc}")
    problem = title_problem(title_check, gha.env("CIWF_TITLE_VERDICT"))
    if problem:
        problems.append(problem)

    result = Carry("fail", 0, "")
    if not problems:
        api = Api(gha.env("CIWF_READ_TOKEN"), gha.env("GITHUB_REPOSITORY"), base=gha.env("GITHUB_API_URL") or API)
        result = carry(
            api,
            int(gha.env("GITHUB_RUN_ID", "0") or 0),
            pr,
            gate_job,
            wait_seconds=timeout * 60 - TIMEOUT_MARGIN_SECONDS,
            poll_seconds=poll,
            title_rules=title_rules,
        )
        if result.verdict != "pass":
            problems.append(result.reason)
    for p in problems:
        gha.annotate("error", f"carry-forward: {p}")
    verdict = "fail" if problems else "pass"
    reason = "; ".join(problems) or result.reason
    gha.write_outputs({"verdict": verdict, "carried-run": str(result.run or ""), "reason": reason})
    gha.write_summary(f"### ci-gate carry-forward: {verdict}\n\n{reason}")
    print(f"carry-forward: {verdict}: {reason}")
    return 1 if verdict == "fail" and not dry_run else 0


if __name__ == "__main__":
    gha.run_main(main)
