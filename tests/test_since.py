"""ciwf.since (nightly-since.yml): the heavy tier's skip-if-unchanged check (docs/test-tiers.md)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from ciwf import since
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

ROOT = Path(__file__).parents[1]
HEAD = "h" * 40
OLD = "o" * 40
NOW = datetime(2026, 12, 21, 3, 0, tzinfo=UTC)


class Runs(Api):
    """Answers the two reads the check makes; `fail` names a path fragment that returns HTTP 500."""

    def __init__(
        self, runs: list[dict[str, Any]], *, fail: str = "", commits: int = 2, current: dict[str, Any] | None = None
    ) -> None:
        super().__init__("t", "o/r", sleep=lambda _s: None)
        self.runs = runs
        self.fail = fail
        self.commits = commits
        self.current = current
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, params or {}))
        if self.fail and self.fail in path:
            raise ApiError("GET", path, 500, "boom")
        if path.endswith("/runs"):
            p = params or {}
            hits = [
                r
                for r in self.runs
                if r["event"] == p.get("event") and r["head_branch"] == p.get("branch") and r["conclusion"] == p.get("status")
            ]
            size, page = p.get("per_page", 30), p.get("page", 1)
            return {"workflow_runs": sorted(hits, key=lambda r: -r["id"])[(page - 1) * size : page * size]}
        if self.current and path.endswith(f"/actions/runs/{self.current['id']}"):
            return self.current
        if "/compare/" in path:
            commits = [{"sha": f"{i:040d}", "commit": {"message": f"change {i}\n\nbody"}} for i in range(self.commits)]
            return {"total_commits": self.commits, "commits": commits}
        raise AssertionError(path)


def run(rid: int, sha: str, event: str = "schedule", conclusion: str = "success", hours_ago: float = 3) -> dict[str, Any]:
    started = (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
    return {
        "id": rid,
        "head_sha": sha,
        "event": event,
        "head_branch": "main",
        "conclusion": conclusion,
        "run_started_at": started,
    }


def evaluate(api: Api, **kw: Any) -> since.Since:
    return since.evaluate(api, workflow="nightly.yml", branch="main", head=HEAD, now=NOW, **kw)


def test_same_head_as_the_last_successful_nightly_skips():
    s = evaluate(Runs([run(9, HEAD)]))
    assert (s.changed, s.since_sha, s.range) == (False, HEAD, f"{HEAD}..{HEAD}")


@pytest.mark.parametrize(("hours_ago", "changed"), [(19.9, False), (20, True), (24.5, True)])
def test_an_unchanged_head_runs_once_the_last_nightly_is_max_age_old(hours_ago, changed):
    # A daily schedule runs the full suite every day; a more frequent one skips until the window ends.
    s = evaluate(Runs([run(8, OLD, hours_ago=48), run(9, HEAD, hours_ago=hours_ago)]), max_age_hours=20)
    assert (s.changed, s.since_sha) == (changed, HEAD)
    assert f"run that tested it, 9, started {hours_ago:.1f} h ago (max-age-hours 20)" in s.reason
    assert s.reason.endswith("the heavy tier runs" if changed else "the heavy tier is skipped")


@pytest.mark.parametrize(("hours_ago", "head", "changed"), [(26, HEAD, False), (169, HEAD, True), (26, OLD, True)])
def test_by_default_an_unchanged_head_runs_once_a_week_and_a_new_commit_runs(hours_ago, head, changed):
    s = evaluate(Runs([run(9, head, hours_ago=hours_ago)]))
    assert s.changed is changed


def test_the_workflow_and_the_script_share_the_one_week_default(monkeypatch):
    monkeypatch.delenv("CIWF_MAX_AGE_HOURS", raising=False)
    workflow = yaml.safe_load((ROOT / ".github/workflows/nightly-since.yml").read_text(encoding="utf-8"))
    declared = workflow[True]["workflow_call"]["inputs"]["max-age-hours"]["default"]
    assert (declared, since.max_age()) == (168, 168)


def test_max_age_zero_skips_every_unchanged_head_and_says_so():
    s = evaluate(Runs([run(9, HEAD, hours_ago=72)]), max_age_hours=0)
    assert not s.changed and "max-age-hours is 0" in s.reason


def test_a_successful_skip_is_not_the_baseline():
    # The run 24 h ago tested HEAD; the one 6 h ago (18 h later, inside the window) skipped and still succeeded.
    s = evaluate(Runs([run(8, OLD, hours_ago=30), run(9, HEAD, hours_ago=24), run(10, HEAD, hours_ago=6)]), max_age_hours=20)
    assert s.changed and "run that tested it, 9, started 24.0 h ago" in s.reason


def test_an_hourly_schedule_replays_which_runs_tested_the_head():
    # Runs 24 h to 1 h ago at HEAD: 24 h ago tested it, then 4 h ago (20 h later); now is 4 h after that.
    runs = [run(100 - h, HEAD, hours_ago=h) for h in range(24, 0, -1)]
    s = evaluate(Runs(runs), max_age_hours=20)
    assert not s.changed and "run that tested it, 96, started 4.0 h ago" in s.reason


def test_a_long_half_hourly_streak_reads_back_to_the_first_run():
    # 150 half-hourly successes at HEAD (two pages): the first, 75 h ago, tested it, then every 20 h after.
    runs = [run(1000 - i, HEAD, hours_ago=i / 2) for i in range(1, 151)]
    s = evaluate(Runs([run(1, OLD, hours_ago=80), *runs]), max_age_hours=20)
    assert not s.changed and "started 15.0 h ago" in s.reason


def test_a_streak_past_the_last_page_runs(monkeypatch):
    monkeypatch.setattr(since, "MAX_PAGES", 2)
    runs = [run(1000 - i, HEAD, hours_ago=i / 2) for i in range(1, 201)]
    s = evaluate(Runs(runs), max_age_hours=20)
    assert s.changed and "do not reach the first one" in s.reason


def test_an_unchanged_head_without_a_start_time_runs():
    last = run(9, HEAD) | {"run_started_at": None, "created_at": "not a time"}
    s = evaluate(Runs([last]))
    assert s.changed and "no readable start time" in s.reason


@pytest.mark.parametrize("raw", ["x", "-1"])
def test_a_bad_max_age_fails_the_job(monkeypatch, raw):
    monkeypatch.setenv("CIWF_MAX_AGE_HOURS", raw)
    with pytest.raises(CiwfError, match="max-age-hours"):
        since.max_age()


def test_new_commits_run_and_name_the_range():
    s = evaluate(Runs([run(9, OLD)], commits=3))
    assert (s.changed, s.range, s.total) == (True, f"{OLD}..{HEAD}", 3)
    text = since.summary(s, "o/r", "https://github.com")
    assert f"https://github.com/o/r/compare/{OLD}...{HEAD}" in text
    assert "| change 2 |" in text


def test_a_successful_manual_run_does_not_stand_in_for_a_nightly():
    # The dispatch at HEAD succeeded, but only the older scheduled run counts.
    api = Runs([run(9, OLD), run(10, HEAD, event="workflow_dispatch")])
    s = evaluate(api)
    assert (s.changed, s.since_sha) == (True, OLD)
    assert api.calls[0][1]["event"] == "schedule"


def test_a_failed_nightly_at_the_same_head_does_not_skip():
    s = evaluate(Runs([run(9, OLD), run(10, HEAD, conclusion="failure")]))
    assert (s.changed, s.since_sha) == (True, OLD)


def test_no_successful_nightly_yet_runs():
    s = evaluate(Runs([]))
    assert (s.changed, s.since_sha, s.range) == (True, "", "")


@pytest.mark.parametrize("fail", ["/runs", "/compare/"])
def test_a_read_failure_fails_closed_to_run(fail):
    s = evaluate(Runs([run(9, OLD)], fail=fail))
    assert s.changed is True
    assert "boom" in s.reason


@pytest.mark.parametrize(
    ("ref", "override", "want"),
    [
        ("o/r/.github/workflows/nightly.yml@refs/heads/main", "", "nightly.yml"),
        ("o/r/.github/workflows/nightly.yml@refs/heads/main", ".github/workflows/other.yaml", "other.yaml"),
    ],
)
def test_workflow_file(ref, override, want):
    assert since.workflow_file(ref, override) == want


def test_workflow_file_without_a_ref_is_refused():
    with pytest.raises(CiwfError, match="pass the workflow input"):
        since.workflow_file("", "")


@pytest.mark.parametrize(("start_age_minutes", "want"), [(167 * 60 + 59, [False, True]), (168 * 60 + 1, [True, False])])
def test_two_nights_at_the_weekly_boundary_run_the_heavy_tier_once(tmp_path, monkeypatch, start_age_minutes, want):
    """The step executes later than its run started; both nights must measure age from the run start."""
    tested = NOW - timedelta(minutes=start_age_minutes)
    seventh, eighth = NOW, NOW + timedelta(hours=24)
    runs = [run(1, HEAD, hours_ago=start_age_minutes / 60)]
    assert since.started_at(runs[0]) == tested
    got = []
    for rid, start in ((2, seventh), (3, eighth)):
        current = {**run(rid, HEAD), "run_started_at": start.isoformat(), "conclusion": None}
        api = Runs([*runs], current=current)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None, executes=start + timedelta(minutes=2)):
                return executes

        out = tmp_path / f"out{rid}"
        monkeypatch.setattr(since, "Api", lambda token, repo, api=api: api)
        for name, value in {
            "GITHUB_OUTPUT": str(out),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_EVENT_NAME": "schedule",
            "GITHUB_SHA": HEAD,
            "GITHUB_RUN_ID": str(rid),
            "CIWF_WORKFLOW": "nightly.yml",
            "CIWF_BRANCH": "main",
            "CIWF_MAX_AGE_HOURS": "168",
        }.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(since, "datetime", Clock)
        assert since.main() == 0
        got.append("changed=true" in out.read_text(encoding="utf-8").splitlines())
        runs.append({**current, "conclusion": "success"})
    assert got == want


@pytest.mark.parametrize("body", [None, [], "text"])
def test_an_unreadable_current_run_runs_the_heavy_tier_and_the_job_succeeds(tmp_path, monkeypatch, body):
    """An empty or non-object answer for this run is a missing start time: fail safe, never crash."""

    class Empty(Runs):
        def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
            return body if path.endswith("/actions/runs/7") else super().get(path, params)

    out = tmp_path / "out"
    monkeypatch.setattr(since, "Api", lambda token, repo: Empty([run(1, OLD)]))
    for name, value in {
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_SHA": HEAD,
        "GITHUB_RUN_ID": "7",
        "CIWF_WORKFLOW": "nightly.yml",
        "CIWF_BRANCH": "main",
        "CIWF_MAX_AGE_HOURS": "168",
    }.items():
        monkeypatch.setenv(name, value)
    assert since.main() == 0
    assert "changed=true" in out.read_text(encoding="utf-8").splitlines()
