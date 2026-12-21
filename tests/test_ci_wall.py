"""ciwf.ci_wall: the per-run CI wall-time collector (docs/ci-wall.md). Every gh call is a canned fake."""

from __future__ import annotations

import csv
import json
from datetime import date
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


def t(minute: int, second: int = 0) -> str:
    return f"2025-01-01T10:{minute:02d}:{second:02d}Z"


def run(run_id: int = 1, attempt: int = 1, event: str = "pull_request", sha: str = SHA, name: str = "ci") -> dict[str, Any]:
    return {"id": run_id, "run_attempt": attempt, "event": event, "head_sha": sha, "head_branch": "b", "name": name}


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
    assert [a.partial_retry for a in attempts] == [False, True, True]
    assert [a.conclusion for a in attempts] == ["failure", "failure", "success"]
    assert [r["attempt"] for r in rows] == [1, 2, 3]


def test_decode_pages_reads_back_to_back_documents() -> None:
    assert ci_wall.decode_pages('{"a": 1}\n{"b": [2]}\n') == [{"a": 1}, {"b": [2]}]
    with pytest.raises(GhError):
        ci_wall.decode_pages('{"a": ')


def test_list_runs_paginates_until_a_short_page_and_respects_limit() -> None:
    full = [run(i) for i in range(100, 0, -1)]
    base = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&created=2025-01-01..2025-01-31"
    gh = FakeGh({f"{base}&page=1": [{"workflow_runs": full}], f"{base}&page=2": [{"workflow_runs": [run(0)]}]})
    got = ci_wall.list_runs(REPO, "pull_request", date(2025, 1, 1), date(2025, 1, 31), None, gh)
    assert len(got) == 101
    gh = FakeGh({f"{base}&page=1": [{"workflow_runs": full}]})
    limited = ci_wall.list_runs(REPO, "pull_request", date(2025, 1, 1), date(2025, 1, 31), 5, gh)
    assert [r["id"] for r in limited] == [100, 99, 98, 97, 96]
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
    return ci_wall.build_attempt(REPO, run(run_id, event=event, sha=sha, name=f"wf{run_id}"), 1, meta, jobs)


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
        run(2, name="wf2"),
        1,
        {"conclusion": None, "status": "in_progress"},
        [job(2, "j", t(0, 10), t(0, 20), None, conclusion=None, status="in_progress")],
    )
    (update,) = ci_wall.group_updates([done, pending])
    assert update.wall_s is None
    assert update.run_ids == [1, 2]


def test_update_with_an_unplaceable_member_is_unknown_and_never_split() -> None:
    ok = make_attempt(1, t(0), t(2))
    no_created = ci_wall.build_attempt(
        REPO, run(2), 1, {"conclusion": "success", "status": "completed"}, [job(2, "j", None, t(0), t(1))]
    )
    (update,) = ci_wall.group_updates([ok, no_created])
    assert update.wall_s is None and update.run_ids == [1, 2]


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
    assert "| Attempt, success | 2 | 250 | 301 | 301 | 1/2 |" in text
    assert "| Attempt, not success | 2 | 305 | 600 | 600 | not judged |" in text
    assert "| Attempts | 5 | 3 | 1 | 1 | 0 | 1 |" in text  # the no-jobs success has an unknown wall
    assert "Budget: 300 s" in text


def test_budgets_per_event() -> None:
    queue = make_attempt(1, t(0), t(10, 1), event="merge_group")
    push = make_attempt(2, t(0), t(30), event="push", sha="c" * 40)
    text = ci_wall.summary([queue, push], ci_wall.group_updates([queue, push]))
    assert "Budget: 600 s" in text and "| Attempt, success | 1 | 601 | 601 | 601 | 1/1 |" in text
    assert "Budget: none" in text and "| Attempt, success | 1 | 1800 | 1800 | 1800 | no budget |" in text


def test_percentile_is_nearest_rank() -> None:
    values = list(range(1, 21))
    assert ci_wall.percentile(values, 0.95) == 19
    assert ci_wall.percentile([7], 0.95) == 7


def test_main_writes_the_four_outputs(tmp_path: Path) -> None:
    runs_endpoint = f"repos/{REPO}/actions/runs?event=pull_request&per_page=100&page=1"
    responses: dict[str, Any] = {runs_endpoint: [{"workflow_runs": [run(1), run(2, sha="d" * 40)]}]}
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
    assert (out / "summary.md").exists()


def test_main_rejects_a_bad_repo(tmp_path: Path) -> None:
    with pytest.raises(CiwfError):
        ci_wall.main(["--repo", "nope", "--event", "pull_request", "--out", str(tmp_path)], FakeGh({}))
