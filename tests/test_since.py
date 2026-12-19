"""ciwf.since (nightly-since.yml): the heavy tier's skip-if-unchanged check (docs/test-tiers.md)."""

from __future__ import annotations

from typing import Any

import pytest
from ciwf import since
from ciwf.gha import CiwfError
from ciwf.ghapi import Api, ApiError

HEAD = "h" * 40
OLD = "o" * 40


class Runs(Api):
    """Answers the two reads the check makes; `fail` names a path fragment that returns HTTP 500."""

    def __init__(self, runs: list[dict[str, Any]], *, fail: str = "", commits: int = 2) -> None:
        super().__init__("t", "o/r", sleep=lambda _s: None)
        self.runs = runs
        self.fail = fail
        self.commits = commits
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
            return {"workflow_runs": sorted(hits, key=lambda r: -r["id"])[: p.get("per_page", 30)]}
        if "/compare/" in path:
            commits = [{"sha": f"{i:040d}", "commit": {"message": f"change {i}\n\nbody"}} for i in range(self.commits)]
            return {"total_commits": self.commits, "commits": commits}
        raise AssertionError(path)


def run(rid: int, sha: str, event: str = "schedule", conclusion: str = "success") -> dict[str, Any]:
    return {"id": rid, "head_sha": sha, "event": event, "head_branch": "main", "conclusion": conclusion}


def test_same_head_as_the_last_successful_nightly_skips():
    s = since.evaluate(Runs([run(9, HEAD)]), workflow="nightly.yml", branch="main", head=HEAD)
    assert (s.changed, s.since_sha, s.range) == (False, HEAD, f"{HEAD}..{HEAD}")


def test_new_commits_run_and_name_the_range():
    s = since.evaluate(Runs([run(9, OLD)], commits=3), workflow="nightly.yml", branch="main", head=HEAD)
    assert (s.changed, s.range, s.total) == (True, f"{OLD}..{HEAD}", 3)
    text = since.summary(s, "o/r", "https://github.com")
    assert f"https://github.com/o/r/compare/{OLD}...{HEAD}" in text
    assert "| change 2 |" in text


def test_a_successful_manual_run_does_not_stand_in_for_a_nightly():
    # The dispatch at HEAD succeeded, but only the older scheduled run counts.
    api = Runs([run(9, OLD), run(10, HEAD, event="workflow_dispatch")])
    s = since.evaluate(api, workflow="nightly.yml", branch="main", head=HEAD)
    assert (s.changed, s.since_sha) == (True, OLD)
    assert api.calls[0][1]["event"] == "schedule"


def test_a_failed_nightly_at_the_same_head_does_not_skip():
    s = since.evaluate(Runs([run(9, OLD), run(10, HEAD, conclusion="failure")]), workflow="nightly.yml", branch="main", head=HEAD)
    assert (s.changed, s.since_sha) == (True, OLD)


def test_no_successful_nightly_yet_runs():
    s = since.evaluate(Runs([]), workflow="nightly.yml", branch="main", head=HEAD)
    assert (s.changed, s.since_sha, s.range) == (True, "", "")


@pytest.mark.parametrize("fail", ["/runs", "/compare/"])
def test_a_read_failure_fails_closed_to_run(fail):
    s = since.evaluate(Runs([run(9, OLD)], fail=fail), workflow="nightly.yml", branch="main", head=HEAD)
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
