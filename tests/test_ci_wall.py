"""ciwf.ci_wall: the per-run CI wall-time collector (docs/ci-wall.md). Every gh call is a canned fake."""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from ciwf import ci_wall
from ciwf.ci_wall import AttemptRow, GhError
from ciwf.gha import CiwfError

REPO = "o/r"
SHA = "a" * 40


def job(
    jid: int,
    name: str,
    created: str | None,
    started: str | None,
    completed: str | None,
    conclusion: str | None = "success",
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "id": jid,
        "name": name,
        "labels": ["ubuntu-latest"],
        "runner_name": "r1",
        "conclusion": conclusion,
        "status": status,
        "created_at": created,
        "started_at": started,
        "completed_at": completed,
        "html_url": f"https://github.com/o/r/actions/runs/1/job/{jid}",
    }


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def t(minute: int, second: int = 0) -> str:
    return f"2025-01-01T10:{minute:02d}:{second:02d}Z"


def run(
    run_id: int = 1,
    attempt: int = 1,
    event: str = "pull_request",
    sha: str = SHA,
    name: str = "ci",
    created: str | None = None,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "run_attempt": attempt,
        "event": event,
        "head_sha": sha,
        "head_branch": "b",
        "name": name,
        "created_at": created,
    }


class FakeGh:
    """Answers `gh api` reads from a dict keyed by endpoint; a missing key or a GhError value fails the call."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, endpoint: str, paginate: bool) -> list[Any]:
        self.calls.append((endpoint, paginate))
        value = self.responses.get(endpoint)
        if value is None or isinstance(value, GhError):
            raise value or GhError(f"no canned response for {endpoint}")
        return value


def attempt_endpoint(run_id: int, n: int) -> str:
    return f"repos/{REPO}/actions/runs/{run_id}/attempts/{n}"


def one_attempt(
    jobs: list[dict[str, Any]], *, run_id: int = 1, n: int = 1, conclusion: str = "success", status: str = "completed"
) -> dict:
    return {
        attempt_endpoint(run_id, n): [{"conclusion": conclusion, "status": status, "name": "ci", "event": "pull_request"}],
        f"{attempt_endpoint(run_id, n)}/jobs?per_page=100": [{"total_count": len(jobs), "jobs": jobs}],
    }


def collect_one(responses: dict[str, Any], r: dict[str, Any]) -> tuple[list[AttemptRow], list[dict[str, Any]]]:
    return ci_wall.collect_attempts(REPO, r, FakeGh(responses))


def test_wall_ignores_skipped_jobs_and_starts_at_earliest_creation() -> None:
    jobs = [
        job(1, "build", t(0), t(1), t(3)),
        job(2, "test", t(0, 30), t(2), t(5)),
        job(3, "skipped-late", t(0), t(0), t(9), conclusion="skipped"),
        job(4, "advisory", t(0, 10), t(4), t(4, 50), conclusion="failure"),
    ]
    attempts, rows = collect_one(one_attempt(jobs), run())
    (a,) = attempts
    assert a.flags == []
    assert a.wall_s == 300  # created 10:00:00, last completed 10:05:00; not started 10:01:00
    assert a.first_created == "2025-01-01T10:00:00+00:00"
    assert (a.last_job, a.queue_s, a.exec_s) == ("test", 90, 180)
    assert a.conclusion == "success"
    assert len(rows) == 4
    assert rows[0]["labels"] == ["ubuntu-latest"] and rows[0]["runner_name"] == "r1"


def test_missing_completed_at_flags_incomplete_and_has_no_wall() -> None:
    jobs = [job(1, "a", t(0), t(1), t(2)), job(2, "b", t(0), t(1), None, conclusion=None, status="in_progress")]
    (a,), _ = collect_one(one_attempt(jobs, conclusion="", status="in_progress"), run())
    assert ci_wall.FLAG_INCOMPLETE in a.flags
    assert a.wall_s is None


def test_missing_created_at_flags_missing_timestamps() -> None:
    (a,), _ = collect_one(one_attempt([job(1, "a", None, t(1), t(2))]), run())
    assert a.flags == [ci_wall.FLAG_MISSING_TIMESTAMPS]
    assert a.wall_s is None


def test_out_of_order_timestamps_flag_missing_timestamps() -> None:
    (a,), _ = collect_one(one_attempt([job(1, "a", t(5), t(1), t(2))]), run())
    assert a.flags == [ci_wall.FLAG_MISSING_TIMESTAMPS]


def test_job_cancelled_before_start_has_no_started_at_and_is_not_flagged() -> None:
    (a,), _ = collect_one(one_attempt([job(1, "a", t(0), None, t(1), conclusion="cancelled")], conclusion="cancelled"), run())
    assert a.flags == []
    assert a.wall_s == 60
    assert a.queue_s is None


def test_attempt_without_jobs_or_only_skipped_jobs_is_no_jobs() -> None:
    (empty,), _ = collect_one(one_attempt([]), run())
    (skipped,), _ = collect_one(one_attempt([job(1, "a", t(0), t(0), t(0), conclusion="skipped")]), run())
    assert empty.flags == [ci_wall.FLAG_NO_JOBS] and skipped.flags == [ci_wall.FLAG_NO_JOBS]
    assert empty.idle and skipped.idle


def test_api_error_on_jobs_flags_api_error_not_empty() -> None:
    responses = one_attempt([])
    responses[f"{attempt_endpoint(1, 1)}/jobs?per_page=100"] = GhError("HTTP 502")
    (a,), rows = collect_one(responses, run())
    assert a.flags == [ci_wall.FLAG_API_ERROR]
    assert not a.idle
    assert a.wall_s is None and rows == []


def test_api_error_on_attempt_keeps_jobs_and_flags_api_error() -> None:
    responses = one_attempt([job(1, "a", t(0), t(1), t(2))])
    responses[attempt_endpoint(1, 1)] = GhError("HTTP 404")
    (a,), rows = collect_one(responses, run())
    assert a.flags == [ci_wall.FLAG_API_ERROR]
    assert a.conclusion == "" and a.wall_s is None
    assert len(rows) == 1


def test_malformed_jobs_page_is_an_api_error() -> None:
    responses = one_attempt([])
    responses[f"{attempt_endpoint(1, 1)}/jobs?per_page=100"] = [{"unexpected": 1}]
    (a,), _ = collect_one(responses, run())
    assert ci_wall.FLAG_API_ERROR in a.flags


def test_multi_page_jobs_are_flattened_and_deduplicated() -> None:
    pages = [
        {"total_count": 3, "jobs": [job(1, "a", t(0), t(0), t(1)), job(2, "b", t(0), t(0), t(2))]},
        {"total_count": 3, "jobs": [job(2, "b", t(0), t(0), t(2)), job(3, "c", t(0), t(1), t(4))]},
    ]
    responses = one_attempt([])
    responses[f"{attempt_endpoint(1, 1)}/jobs?per_page=100"] = pages
    gh = FakeGh(responses)
    (a,), rows = ci_wall.collect_attempts(REPO, run(), gh)
    assert sorted(r["job_id"] for r in rows) == [1, 2, 3]
    assert a.wall_s == 240
    assert (f"{attempt_endpoint(1, 1)}/jobs?per_page=100", True) in gh.calls


def test_attempts_one_to_n_are_enumerated_and_retries_flagged() -> None:
    responses: dict[str, Any] = {}
    for n in (1, 2, 3):
        responses.update(
            one_attempt([job(10 * n, f"j{n}", t(n), t(n), t(n + 1))], n=n, conclusion="failure" if n < 3 else "success")
        )
    attempts, rows = collect_one(responses, run(attempt=3))
    assert [a.attempt for a in attempts] == [1, 2, 3]
    assert [a.retry for a in attempts] == [False, True, True]
    assert [a.conclusion for a in attempts] == ["failure", "failure", "success"]
    assert [r["attempt"] for r in rows] == [1, 2, 3]


@pytest.mark.parametrize("value", [None, 0, "2", True])
def test_run_without_a_positive_integer_run_attempt_fails(value: Any) -> None:
    r = run()
    if value is None:
        del r["run_attempt"]
    else:
        r["run_attempt"] = value
    with pytest.raises(CiwfError, match="run_attempt"):
        collect_one(one_attempt([job(1, "a", t(0), t(0), t(1))]), r)


@pytest.mark.parametrize("value", [None, "1"])
def test_job_without_an_integer_id_fails_instead_of_deduplicating(value: Any) -> None:
    jobs = [job(1, "a", t(0), t(0), t(1)), job(2, "b", t(0), t(0), t(2))]
    for j in jobs:
        if value is None:
            del j["id"]
        else:
            j["id"] = value
    with pytest.raises(CiwfError, match="'id'"):
        collect_one(one_attempt(jobs), run())


def test_decode_pages_reads_back_to_back_documents() -> None:
    assert ci_wall.decode_pages('{"a": 1}\n{"b": [2]}\n') == [{"a": 1}, {"b": [2]}]
    with pytest.raises(GhError):
        ci_wall.decode_pages('{"a": ')


def test_list_runs_paginates_until_a_short_page_and_respects_limit() -> None:
    full = [run(i) for i in range(100, 0, -1)]
    base = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&created=2025-01-01..2025-01-31"
    gh = FakeGh({f"{base}&page=1": [{"workflow_runs": full}], f"{base}&page=2": [{"workflow_runs": [run(0)]}]})
    got = ci_wall.list_runs(REPO, "pull_request", date(2025, 1, 1), date(2025, 1, 31), None, gh)
    assert len(got.runs) == 101 and not got.truncated
    gh = FakeGh({f"{base}&page=1": [{"workflow_runs": full}]})
    limited = ci_wall.list_runs(REPO, "pull_request", date(2025, 1, 1), date(2025, 1, 31), 5, gh)
    assert [r["id"] for r in limited.runs] == [100, 99, 98, 97, 96]
    assert limited.truncated
    assert [c[0] for c in gh.calls] == [f"{base}&page=1"]


def test_list_runs_failure_is_fatal_not_empty() -> None:
    with pytest.raises(CiwfError):
        ci_wall.list_runs(REPO, "pull_request", None, None, None, FakeGh({}))


def test_created_filter_forms() -> None:
    assert ci_wall.created_filter(date(2025, 1, 1), date(2025, 1, 2)) == "2025-01-01..2025-01-02"
    assert ci_wall.created_filter(date(2025, 1, 1), None) == ">=2025-01-01"
    assert ci_wall.created_filter(None, date(2025, 1, 2)) == "<=2025-01-02"
    assert ci_wall.created_filter(None, None) == ""


def make_attempt(
    run_id: int, created: str, completed: str, *, sha: str = SHA, event: str = "pull_request", **kw: Any
) -> AttemptRow:
    jobs = [job(run_id, f"job{run_id}", created, created, completed)]
    meta = {"conclusion": kw.pop("conclusion", "success"), "status": "completed", "name": f"wf{run_id}"}
    r = run(run_id, event=event, sha=sha, name=f"wf{run_id}", created=kw.pop("run_created", created))
    return ci_wall.build_attempt(REPO, r, 1, meta, jobs)


def test_siblings_within_120s_group_and_wall_spans_earliest_to_latest() -> None:
    a = make_attempt(1, t(0), t(2))
    b = make_attempt(2, t(1, 59), t(9))  # created 119 s after the earliest: a sibling, and it ends last
    c = make_attempt(3, t(2, 1), t(3))  # 121 s after the earliest: another update
    other_sha = make_attempt(4, t(0), t(1), sha="b" * 40)
    updates = ci_wall.group_updates([a, b, c, other_sha])
    by_runs = {tuple(u.run_ids): u for u in updates}
    assert set(by_runs) == {(1, 2), (3,), (4,)}
    assert by_runs[(1, 2)].wall_s == 540  # 10:00:00 -> 10:09:00, not the sum 120 + 421
    assert by_runs[(3,)].wall_s == 59
    assert by_runs[(1, 2)].workflows == ["wf1", "wf2"]


def test_update_wall_is_unknown_when_a_member_is_incomplete() -> None:
    done = make_attempt(1, t(0), t(2))
    pending = ci_wall.build_attempt(
        REPO,
        run(2, name="wf2", created=t(0, 10)),
        1,
        {"conclusion": None, "status": "in_progress"},
        [job(2, "j", t(0, 10), t(0, 20), None, conclusion=None, status="in_progress")],
    )
    (update,) = ci_wall.group_updates([done, pending])
    assert update.wall_s is None
    assert update.run_ids == [1, 2]


def test_update_with_an_unplaceable_member_is_unknown_and_never_split() -> None:
    ok = make_attempt(1, t(0), t(2))
    no_run_created = make_attempt(2, t(0), t(1), run_created=None)
    (update,) = ci_wall.group_updates([ok, no_run_created])
    assert update.wall_s is None and update.run_ids == [1, 2]


def test_failed_jobs_read_loses_only_its_own_update_not_a_later_one() -> None:
    """A push and a retitle two hours apart share an event and SHA; run creation times keep them apart."""
    push = make_attempt(1, t(0), t(2))
    broken = ci_wall.build_attempt(
        REPO, run(2, created=t(0, 5)), 1, {"conclusion": "success", "status": "completed"}, None
    )  # jobs read failed: no job timestamps at all
    retitle = make_attempt(3, "2025-01-01T12:00:00Z", "2025-01-01T12:01:00Z")
    by_runs = {tuple(u.run_ids): u for u in ci_wall.group_updates([push, broken, retitle])}
    assert set(by_runs) == {(1, 2), (3,)}
    assert by_runs[(1, 2)].wall_s is None
    assert by_runs[(3,)].wall_s == 60
    assert by_runs[(3,)].first_created == "2025-01-01T12:00:00+00:00"  # job times still drive the wall


def test_queued_sibling_without_jobs_keeps_the_update_unknown() -> None:
    done = make_attempt(1, t(0), t(1))  # a 60 s sibling
    queued = ci_wall.build_attempt(REPO, run(2, name="wf2", created=t(0, 5)), 1, {"conclusion": None, "status": "queued"}, [])
    assert not queued.idle and queued.flags == [ci_wall.FLAG_INCOMPLETE, ci_wall.FLAG_NO_JOBS]
    (update,) = ci_wall.group_updates([done, queued])
    assert update.run_ids == [1, 2] and update.wall_s is None and update.outcome == "other"
    text = ci_wall.summary([done, queued], [update])
    assert "| Update, success | 0 | | | | |" in text  # not a timed success


def test_startup_failure_without_jobs_keeps_the_update_unknown_and_failed() -> None:
    done = make_attempt(1, t(0), t(1))
    failed = ci_wall.build_attempt(
        REPO, run(2, name="wf2", created=t(0, 5)), 1, {"conclusion": "startup_failure", "status": "completed"}, []
    )
    assert not failed.idle
    (update,) = ci_wall.group_updates([done, failed])
    assert update.run_ids == [1, 2] and update.wall_s is None and update.outcome == "failure"


def test_collect_marks_a_truncated_listing_and_boundary_groups_have_unknown_wall() -> None:
    """--limit 1: the newer 60 s workflow has a 400 s sibling one second older, past the cut."""
    newer = run(2, name="wf2", created=t(0, 1))
    older = run(1, name="wf1", created=t(0))
    runs_endpoint = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&page=1"
    responses: dict[str, Any] = {runs_endpoint: [{"workflow_runs": [newer, older]}]}
    responses.update(one_attempt([job(2, "j", t(0, 1), t(0, 1), t(1, 1))], run_id=2))
    responses.update(one_attempt([job(1, "j", t(0), t(0), t(6, 40))], run_id=1))
    _jobs, attempts, cutoffs = ci_wall.collect(REPO, ["pull_request"], None, None, 1, FakeGh(responses))
    assert [a.run_id for a in attempts] == [2]  # the attempt figures respect the limit
    assert cutoffs == {(REPO, "pull_request"): ci_wall.Edges(lower=[datetime(2025, 1, 1, 10, 0, 1, tzinfo=UTC)], upper=[])}
    (update,) = ci_wall.group_updates(attempts, cutoffs)
    assert update.boundary and update.wall_s is None
    assert update.outcome == "partial"  # the visible sibling succeeded; the unseen one may not have
    text = ci_wall.summary(attempts, [update])
    assert "| Update, success | 0 | | | | |" in text
    assert "Updates with a wall unknown at the listing boundary: 1" in text
    # without truncation the same group is a timed update
    (plain,) = ci_wall.group_updates(attempts)
    assert not plain.boundary and plain.wall_s == 60


def test_groups_far_from_the_cutoff_keep_their_wall() -> None:
    old = make_attempt(1, t(0), t(1))
    new = make_attempt(2, t(30), t(31), sha="b" * 40)
    cutoffs: ci_wall.Cutoffs = {(REPO, "pull_request"): ci_wall.Edges(lower=[parse(t(0))], upper=[])}
    by_runs = {tuple(u.run_ids): u for u in ci_wall.group_updates([old, new], cutoffs)}
    assert by_runs[(1,)].boundary and by_runs[(1,)].wall_s is None
    assert not by_runs[(2,)].boundary and by_runs[(2,)].wall_s == 60
    unknown_cutoff = ci_wall.group_updates([new], {(REPO, "pull_request"): ci_wall.Edges(lower=[None], upper=[])})
    assert unknown_cutoff[0].boundary


def test_a_cutoff_cannot_regroup_the_runs_next_to_it() -> None:
    """Runs created at 0, 1, 121 and 122 s group as (0, 1) and (121, 122). --limit 3 drops the run at 0 s, which
    would leave (1, 121) and 122 alone; the 122 s run must not pass the 300 s budget beside a 400 s sibling."""
    created = [t(0), t(0, 1), t(2, 1), t(2, 2)]
    walls = [(t(0), t(1)), (t(0, 1), t(1, 1)), (t(2, 1), t(8, 41)), (t(2, 2), t(3, 2))]
    runs = [run(i + 1, name=f"wf{i + 1}", created=created[i]) for i in range(4)]
    runs_endpoint = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&page=1"
    responses: dict[str, Any] = {runs_endpoint: [{"workflow_runs": runs[::-1]}]}
    for i, (start, end) in enumerate(walls):
        responses.update(one_attempt([job(i + 1, "j", start, start, end)], run_id=i + 1))
    _jobs, attempts, cutoffs = ci_wall.collect(REPO, ["pull_request"], None, None, 3, FakeGh(responses))
    assert sorted(a.run_id for a in attempts) == [2, 3, 4]
    updates = ci_wall.group_updates(attempts, cutoffs)
    assert sorted(u.run_ids for u in updates) == [[2, 3], [4]]
    assert all(u.boundary and u.wall_s is None and u.outcome == "partial" for u in updates)
    text = ci_wall.summary(attempts, updates)
    assert "| Update, success | 0 | | | | |" in text
    # the full listing has no edge: the same runs form the two plain updates
    full = ci_wall.group_updates(attempts + ci_wall.collect_attempts(REPO, runs[0], FakeGh(responses))[0])
    assert {tuple(u.run_ids): u.wall_s for u in full} == {(1, 2): 61, (3, 4): 400}


def test_a_chain_of_runs_is_one_boundary_until_a_gap_over_120s() -> None:
    near = [make_attempt(i + 1, t(*divmod(100 * i, 60)), t(*divmod(100 * i + 30, 60))) for i in range(3)]  # 0, 100, 200 s
    far = make_attempt(9, t(10), t(11))  # 400 s after the chain: free
    cutoffs: ci_wall.Cutoffs = {(REPO, "pull_request"): ci_wall.Edges(lower=[parse(t(0))], upper=[])}
    updates = ci_wall.group_updates([*near, far], cutoffs)
    assert [(u.run_ids, u.boundary) for u in updates] == [([1, 2], True), ([3], True), ([9], False)]
    assert updates[2].wall_s == 60 and updates[2].outcome == "success"


def test_since_start_of_day_splits_siblings_so_the_early_group_is_a_boundary() -> None:
    """A 400 s workflow created at 23:59:59 is outside --since 2025-01-02; its 60 s sibling created at midnight is not."""
    runs_endpoint = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&created=>=2025-01-02&page=1"
    midnight = "2025-01-02T00:00:00Z"
    midday = "2025-01-02T12:00:00Z"
    runs = [
        run(1, name="wf1", created=midnight),
        run(2, name="wf2", created=midday, sha="b" * 40),
    ]
    responses: dict[str, Any] = {runs_endpoint: [{"workflow_runs": runs}]}
    responses.update(one_attempt([job(1, "j", midnight, midnight, "2025-01-02T00:01:00Z")], run_id=1))
    responses.update(one_attempt([job(2, "j", midday, midday, "2025-01-02T12:01:00Z")], run_id=2))
    _jobs, attempts, cutoffs = ci_wall.collect(REPO, ["pull_request"], date(2025, 1, 2), None, None, FakeGh(responses))
    assert cutoffs == {(REPO, "pull_request"): ci_wall.Edges(lower=[datetime(2025, 1, 2, tzinfo=UTC)], upper=[])}
    by_runs = {tuple(u.run_ids): u for u in ci_wall.group_updates(attempts, cutoffs)}
    assert by_runs[(1,)].boundary and by_runs[(1,)].wall_s is None and by_runs[(1,)].outcome == "partial"
    assert not by_runs[(2,)].boundary and by_runs[(2,)].wall_s == 60
    assert [a.run_id for a in attempts] == [1, 2]  # attempt figures keep the requested dates


def test_until_end_of_day_splits_siblings_so_the_late_group_is_a_boundary() -> None:
    """--until 2025-01-01 omits a sibling created at 2025-01-02T00:00:00."""
    runs_endpoint = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&created=<=2025-01-01&page=1"
    late = "2025-01-01T23:59:59Z"
    responses: dict[str, Any] = {runs_endpoint: [{"workflow_runs": [run(1, name="wf1", created=late)]}]}
    responses.update(one_attempt([job(1, "j", late, late, "2025-01-02T00:00:59Z")], run_id=1))
    _jobs, attempts, cutoffs = ci_wall.collect(REPO, ["pull_request"], None, date(2025, 1, 1), None, FakeGh(responses))
    assert cutoffs == {(REPO, "pull_request"): ci_wall.Edges(lower=[], upper=[datetime(2025, 1, 2, tzinfo=UTC)])}
    (update,) = ci_wall.group_updates(attempts, cutoffs)
    assert update.boundary and update.wall_s is None and update.outcome == "partial"
    (earlier,) = ci_wall.group_updates([make_attempt(2, t(0), t(1))], cutoffs)
    assert not earlier.boundary and earlier.wall_s == 60


def test_a_boundary_group_reports_partial_not_success_but_keeps_a_visible_failure() -> None:
    cutoffs: ci_wall.Cutoffs = {(REPO, "pull_request"): ci_wall.Edges(lower=[parse(t(0))], upper=[])}
    ok = make_attempt(1, t(0), t(1))
    bad = make_attempt(2, t(0), t(1), sha="b" * 40, conclusion="failure")
    updates = ci_wall.group_updates([ok, bad], cutoffs)
    assert [(u.run_ids, u.outcome, u.boundary) for u in updates] == [([1], "partial", True), ([2], "failure", True)]
    text = ci_wall.summary([ok, bad], updates)
    assert "| Updates | 2 | 0 | 1 | 0 | 0 | 1 | 2 |" in text


def test_action_required_run_without_jobs_stays_in_the_update_with_an_unknown_wall() -> None:
    done = make_attempt(1, t(0), t(1))  # a 60 s sibling
    approval = ci_wall.build_attempt(
        REPO, run(2, name="wf2", created=t(0, 5)), 1, {"conclusion": "action_required", "status": "completed"}, []
    )
    assert not approval.idle
    (update,) = ci_wall.group_updates([done, approval])
    assert update.run_ids == [1, 2] and update.wall_s is None and update.outcome == "other"
    harmless = ci_wall.build_attempt(REPO, run(3), 1, {"conclusion": "success", "status": "completed"}, [])
    assert harmless.idle


def test_list_runs_marks_the_api_cap_and_an_exact_fit_as_truncated() -> None:
    pages = {
        f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&page={p}": [
            {"workflow_runs": [run(1000 - 100 * (p - 1) - i) for i in range(100)]}
        ]
        for p in range(1, 11)
    }
    capped = ci_wall.list_runs(REPO, "pull_request", None, None, None, FakeGh(pages))
    assert len(capped.runs) == 1000 and capped.truncated
    short = {next(iter(pages)): [{"workflow_runs": [run(i) for i in range(1, 4)]}]}
    assert not ci_wall.list_runs(REPO, "pull_request", None, None, 3, FakeGh(short)).truncated


def test_updates_use_first_attempts_only_and_skip_idle_attempts() -> None:
    first = make_attempt(1, t(0), t(2))
    retry = ci_wall.build_attempt(
        REPO, run(1, 2), 2, {"conclusion": "success", "status": "completed"}, [job(9, "j", t(50), t(50), t(59))]
    )
    idle = ci_wall.build_attempt(REPO, run(2), 1, {"conclusion": "skipped", "status": "completed"}, [])
    (update,) = ci_wall.group_updates([first, retry, idle])
    assert update.run_ids == [1] and update.wall_s == 120


def test_over_budget_counts_only_successes_and_shows_other_outcomes() -> None:
    def attempt(run_id: int, wall: int, conclusion: str) -> AttemptRow:
        return make_attempt(run_id, t(0), t(wall // 60, wall % 60), sha=f"{run_id:040d}", conclusion=conclusion)

    attempts = [
        attempt(1, 200, "success"),
        attempt(2, 301, "success"),  # over 300
        attempt(3, 600, "failure"),  # slow, but not a success: never judged
        attempt(4, 10, "cancelled"),  # fast, but not a success: never counted as passing
    ]
    attempts.append(ci_wall.build_attempt(REPO, run(5, name="wf5"), 1, {"conclusion": "success", "status": "completed"}, []))
    text = ci_wall.summary(attempts, ci_wall.group_updates(attempts))
    assert "| Attempt, success | 2 | 250.5 | 301 | 301 | 1/2 |" in text
    assert "| Attempt, not success | 2 | 305 | 600 | 600 | not judged |" in text
    assert "| Attempts | 5 | 3 | 1 | 1 | 0 | 0 | 1 |" in text  # the no-jobs success has an unknown wall
    assert "Budget: 300 s" in text


def test_budgets_per_event() -> None:
    queue = make_attempt(1, t(0), t(10, 1), event="merge_group")
    push = make_attempt(2, t(0), t(30), event="push", sha="c" * 40)
    text = ci_wall.summary([queue, push], ci_wall.group_updates([queue, push]))
    assert "Budget: 600 s" in text and "| Attempt, success | 1 | 601 | 601 | 601 | 1/1 |" in text
    assert "Budget: none" in text and "| Attempt, success | 1 | 1800 | 1800 | 1800 | no budget |" in text


def test_median_keeps_a_half_second() -> None:
    a = make_attempt(1, t(0), t(5), sha="1" * 40)  # 300 s
    b = make_attempt(2, t(0), t(5, 1), sha="2" * 40)  # 301 s
    text = ci_wall.summary([a, b], ci_wall.group_updates([a, b]))
    assert "| Attempt, success | 2 | 300.5 | 301 | 301 | 1/2 |" in text
    assert "| Update, success | 2 | 300.5 | 301 | 301 | 1/2 |" in text


def test_retries_are_labelled_with_unknown_scope_and_apart_from_first_attempts() -> None:
    first = make_attempt(1, t(0), t(2))
    retry = ci_wall.build_attempt(
        REPO, run(1, 2), 2, {"conclusion": "success", "status": "completed"}, [job(9, "j", t(50), t(50), t(59))]
    )
    text = ci_wall.summary([first, retry], ci_wall.group_updates([first, retry]))
    assert "Retries (attempt > 1, scope unknown): 1" in text
    assert "Partial" not in text
    assert "| Attempts | 1 | 1 | 0 | 0 | 0 | 0 |" in text
    assert ci_wall.attempt_csv_row(retry)["retry"] == "true" and "partial_retry" not in ci_wall.ATTEMPT_COLUMNS


def test_a_requested_event_with_no_runs_is_shown_as_unverified() -> None:
    queue_free = make_attempt(1, t(0), t(1))
    requested = [(REPO, "merge_group"), (REPO, "pull_request")]
    text = ci_wall.summary([queue_free], ci_wall.group_updates([queue_free]), requested)
    section = text.split("## o/r merge_group")[1].split("## o/r pull_request")[0]
    assert "Unverified: 0 runs observed" in section and "Budget: 600 s" in section
    assert "| Attempts |" not in section
    assert "## o/r pull_request" in text and "| Attempts | 1 |" in text
    assert "merge_group" not in ci_wall.summary([queue_free], [], [(REPO, "pull_request")])


def test_percentile_is_nearest_rank() -> None:
    values = list(range(1, 21))
    assert ci_wall.percentile(values, 0.95) == 19
    assert ci_wall.percentile([7], 0.95) == 7


def test_main_writes_the_four_outputs(tmp_path: Path) -> None:
    runs_endpoint = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&page=1"
    responses: dict[str, Any] = {runs_endpoint: [{"workflow_runs": [run(1, created=t(0)), run(2, sha="d" * 40, created=t(0))]}]}
    responses.update(one_attempt([job(1, "a", t(0), t(1), t(4))], run_id=1))
    responses[attempt_endpoint(2, 1)] = GhError("HTTP 500")
    responses[f"{attempt_endpoint(2, 1)}/jobs?per_page=100"] = GhError("HTTP 500")
    out = tmp_path / "out"
    code = ci_wall.main(["--repo", REPO, "--event", "pull_request", "--out", str(out)], FakeGh(responses))
    assert code == 0
    jobs = [json.loads(line) for line in (out / "jobs.jsonl").read_text().splitlines()]
    assert [j["job_id"] for j in jobs] == [1]
    attempts = list(csv.DictReader((out / "attempts.csv").open()))
    assert [(r["run_id"], r["wall_s"], r["flags"]) for r in attempts] == [("1", "240", ""), ("2", "", "api-error")]
    updates = list(csv.DictReader((out / "updates.csv").open()))
    assert [(u["wall_s"], u["grouping"]) for u in updates] == [("240", "head_sha+120s"), ("unknown", "head_sha+120s")]
    assert [u["boundary"] for u in updates] == ["false", "false"]
    assert (out / "summary.md").exists()


def test_main_rejects_a_bad_repo(tmp_path: Path) -> None:
    with pytest.raises(CiwfError):
        ci_wall.main(["--repo", "nope", "--event", "pull_request", "--out", str(tmp_path)], FakeGh({}))
