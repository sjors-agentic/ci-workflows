"""cargo-dist-evidence.yml's steps against a fake `gh` and the runs list in tests/data/cargo-dist-evidence: a
release passes only when a completed, successful run of the named CI workflow, on an accepted event, in this
repository and not a fork, has head_sha exactly the release run's commit; a publishing run must also be the
dispatch of its plan's tag on `release-verify/<tag>`. Anything else, an unreadable answer included, fails."""

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "cargo-dist-evidence.yml"
RUNS_FIXTURE = Path(__file__).resolve().parent / "data" / "cargo-dist-evidence" / "runs.json"
SHA = "a" * 40
RUNS = f"repos/o/r/actions/workflows/ci.yml/runs?head_sha={SHA}&status=success&per_page=100"
TAG = "v1.2.3"
PLAN = json.dumps({"announcement_tag": TAG, "announcement_is_prerelease": False})
# Logs the path it was called with; prints `replies[path]` (a string verbatim, anything else as JSON), or exits 1
# when it is null or missing.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_GH"]
open(f"{d}/calls", "a").write(sys.argv[-1] + "\\n")
reply = json.load(open(f"{d}/replies")).get(sys.argv[-1])
if reply is None:
    sys.exit(1)
print(reply if isinstance(reply, str) else json.dumps(reply))
"""


def job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["evidence"]


def step(name: str) -> dict:
    return next(s for s in job()["steps"] if s["name"] == name)


def fixture_runs() -> dict:
    return json.loads(RUNS_FIXTURE.read_text(encoding="utf-8"))


def runs_with(**changes) -> dict:
    """The fixture's one successful merge_group run, with `changes` applied to it."""
    runs = fixture_runs()
    runs["workflow_runs"][0] |= changes
    return runs


def execute(tmp_path: Path, name: str, replies: dict, env: dict) -> tuple[int, list[str], str]:
    """(exit code, the gh calls, stdout) of step `name`."""
    (tmp_path / "bin").mkdir(exist_ok=True)
    (tmp_path / "bin" / "gh").write_text(FAKE_GH, encoding="utf-8")
    (tmp_path / "bin" / "gh").chmod(0o755)
    (tmp_path / "replies").write_text(json.dumps(replies))
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    values |= {"GITHUB_OUTPUT": str(tmp_path / "output"), "GITHUB_SHA": SHA}
    values |= job().get("env", {}) | env
    done = subprocess.run(["bash", "-c", step(name)["run"]], env=values, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], done.stdout


DEFAULT_EVENTS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]["events"]["default"]
HEADGREEN = {"CIWF_EVENTS": "merge_group workflow_dispatch"}


def run_path(run_id: int) -> str:
    return f"repos/o/r/actions/runs/{run_id}"


def find(tmp_path: Path, reply: object, env: dict | None = None, recheck: dict | None = None) -> tuple[int, list[str], str]:
    """Step "Find the CI run of this commit" under the workflow's default events unless `env` names others. The
    recheck of a run reads it as the list showed it, unless `recheck` maps its path to another answer."""
    listed = reply.get("workflow_runs") if isinstance(reply, dict) else None
    replies = {run_path(r["id"]): r for r in listed if isinstance(r, dict) and "id" in r} if isinstance(listed, list) else {}
    replies |= (recheck or {}) | {RUNS: reply}
    values = {"CIWF_WORKFLOW": "ci.yml", "CIWF_EVENTS": DEFAULT_EVENTS, "CIWF_SHA": SHA}
    return execute(tmp_path, "Find the CI run of this commit", replies, values | (env or {}))


def bind(tmp_path: Path, **env: str) -> tuple[int, list[str], str]:
    values = {"CIWF_EVENT": "workflow_dispatch", "CIWF_DISPATCH_TAG": TAG, "CIWF_PLAN": PLAN}
    values |= {"GITHUB_REF": f"refs/heads/release-verify/{TAG}"}
    return execute(tmp_path, "Bind the run to its tag", {}, values | env)


def test_the_job_reads_runs_only_and_tests_nothing():
    assert job()["permissions"] == {"actions": "read"}
    assert "if" not in job()  # dist decides when the job runs; a skip inside it would let `host` through
    for s in job()["steps"]:
        assert "uses" not in s  # no checkout, no download, no action
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets." not in text and "secrets:" not in text


def test_the_default_evidence_is_a_merge_group_run_only():
    assert DEFAULT_EVENTS == "merge_group"


def test_the_fixture_run_is_the_evidence(tmp_path):
    code, calls, stdout = find(tmp_path, fixture_runs())
    assert (code, calls) == (0, [RUNS, run_path(9)])
    assert (tmp_path / "output").read_text() == "run-id=9\n"
    assert "https://github.com/o/r/actions/runs/9" in stdout


def test_a_workflow_dispatch_run_is_refused_under_the_default_events(tmp_path):
    code, calls, stdout = find(tmp_path, runs_with(event="workflow_dispatch"))
    assert (code, calls) == (1, [RUNS])
    assert f"::error::found no successful first-attempt run of ci.yml in o/r on merge_group at {SHA}" in stdout


def test_a_workflow_dispatch_run_counts_only_when_headgreen_opts_in(tmp_path):
    assert find(tmp_path, runs_with(event="workflow_dispatch"), HEADGREEN)[:2] == (0, [RUNS, run_path(9)])


def test_the_newest_of_several_matching_runs_is_named(tmp_path):
    runs = fixture_runs()
    second = copy.deepcopy(runs["workflow_runs"][0]) | {"id": 12, "event": "workflow_dispatch"}
    runs["workflow_runs"].append(second)
    runs["total_count"] = 2
    code, calls, stdout = find(tmp_path, runs, HEADGREEN)
    assert code == 0 and "actions/runs/12" in stdout and calls == [RUNS, run_path(12)]


def test_a_rerun_that_succeeded_is_not_evidence(tmp_path):
    code, calls, stdout = find(tmp_path, runs_with(run_attempt=2))
    assert (code, calls) == (1, [RUNS])
    assert "::error::found no successful first-attempt run" in stdout


def test_a_first_attempt_is_named_beside_a_newer_rerun(tmp_path):
    runs = fixture_runs()
    runs["workflow_runs"].append(copy.deepcopy(runs["workflow_runs"][0]) | {"id": 12, "run_attempt": 3})
    runs["total_count"] = 2
    code, calls, _ = find(tmp_path, runs)
    assert (code, calls) == (0, [RUNS, run_path(9)])


@pytest.mark.parametrize(
    "now",
    [
        pytest.param(runs_with(run_attempt=2)["workflow_runs"][0], id="rerun-since-the-lookup"),
        pytest.param(runs_with(conclusion="failure")["workflow_runs"][0], id="failed-since-the-lookup"),
        pytest.param(runs_with(head_sha="b" * 40)["workflow_runs"][0], id="other-commit"),
        pytest.param(runs_with(id=10)["workflow_runs"][0], id="another-run"),
        pytest.param(None, id="api-error"),
        pytest.param("not json", id="not-json"),
    ],
)
def test_the_run_is_judged_again_before_the_verdict(tmp_path, now):
    code, calls, stdout = find(tmp_path, fixture_runs(), recheck={run_path(9): now})
    assert (code, calls) == (1, [RUNS, run_path(9)])
    assert "::error::" in stdout and not (tmp_path / "output").exists()


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"head_sha": "b" * 40}, id="wrong-sha"),
        pytest.param({"event": "pull_request"}, id="wrong-event-pull-request"),
        pytest.param({"event": "push"}, id="wrong-event-push"),
        pytest.param({"status": "in_progress", "conclusion": None}, id="in-progress"),
        pytest.param({"status": "in_progress"}, id="in-progress-with-a-conclusion"),
        pytest.param({"status": "completed", "conclusion": "failure"}, id="failure"),
        pytest.param({"conclusion": "cancelled"}, id="cancelled"),
        pytest.param({"head_repository": {"full_name": "fork/r"}}, id="fork-head-repo"),
        pytest.param({"repository": {"full_name": "other/r"}}, id="other-repo"),
    ],
)
def test_a_run_that_is_not_evidence_fails_closed(tmp_path, changes):
    code, calls, stdout = find(tmp_path, runs_with(**changes))
    assert (code, calls) == (1, [RUNS])
    assert f"::error::found no successful first-attempt run of ci.yml in o/r on merge_group at {SHA}" in stdout


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(None, id="api-error"),
        pytest.param("", id="empty-answer"),
        pytest.param("not json", id="not-json"),
        pytest.param([], id="a-list"),
        pytest.param({}, id="no-runs-key"),
        pytest.param({"total_count": 1, "workflow_runs": None}, id="runs-null"),
        pytest.param({"total_count": 1, "workflow_runs": {"id": 9}}, id="runs-object"),
        pytest.param({"workflow_runs": []}, id="no-total-count"),
        pytest.param('{"total_count": 0, "workflow_runs": []}\n{"total_count": 0, "workflow_runs": []}', id="two-answers"),
        pytest.param({"total_count": 0, "workflow_runs": []}, id="no-runs"),
        pytest.param(runs_with() | {"total_count": 101}, id="next-page"),
    ],
)
def test_a_malformed_empty_or_partial_answer_fails_closed(tmp_path, reply):
    code, calls, stdout = find(tmp_path, reply, HEADGREEN)
    assert (code, calls) == (1, [RUNS])
    assert "::error::" in stdout


@pytest.mark.parametrize(
    "env",
    [
        {"CIWF_EVENTS": "pull_request"},  # a pull_request run tests a merge ref, not the commit
        {"CIWF_EVENTS": "merge_group pull_request_target"},
        {"CIWF_EVENTS": ""},
        {"CIWF_EVENTS": "merge_group,workflow_dispatch"},
        {"CIWF_WORKFLOW": "../ci.yml"},
        {"CIWF_WORKFLOW": ""},
        {"CIWF_SHA": "main"},
        {"CIWF_SHA": ""},
    ],
)
def test_bad_inputs_fail_before_any_lookup(tmp_path, env):
    assert find(tmp_path, fixture_runs(), env)[:2] == (1, [])


def test_only_the_accepted_events_count(tmp_path):
    assert find(tmp_path, fixture_runs(), {"CIWF_EVENTS": "workflow_dispatch"})[0] == 1
    assert find(tmp_path, runs_with(event="push"), {"CIWF_EVENTS": "push"})[0] == 0


def test_a_publishing_dispatch_on_its_release_verify_branch_is_bound(tmp_path):
    assert bind(tmp_path)[0] == 0


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({"GITHUB_REF": "refs/heads/main"}, id="default-branch"),
        pytest.param({"GITHUB_REF": "refs/heads/release-verify/v1.2.4"}, id="other-version-branch"),
        pytest.param({"GITHUB_REF": f"refs/tags/{TAG}"}, id="tag-ref"),
        pytest.param({"CIWF_PLAN": json.dumps({"announcement_tag": "v1.2.4"})}, id="plan-tag-differs"),
        pytest.param(
            {"CIWF_PLAN": json.dumps({"announcement_tag": "v1.2.4"}), "GITHUB_REF": "refs/heads/release-verify/v1.2.4"},
            id="plan-and-branch-differ-from-the-dispatch",
        ),
        pytest.param({"CIWF_PLAN": json.dumps({"announcement_tag": None})}, id="plan-without-tag"),
        pytest.param({"CIWF_PLAN": "not json"}, id="plan-malformed"),
        pytest.param({"CIWF_PLAN": ""}, id="plan-empty"),
        pytest.param({"CIWF_EVENT": "push"}, id="push-event"),
        pytest.param(
            {
                "CIWF_PLAN": json.dumps({"announcement_tag": "v1.2.3-rc.1", "announcement_is_prerelease": True}),
                "CIWF_DISPATCH_TAG": "v1.2.3-rc.1",
                "GITHUB_REF": "refs/heads/release-verify/v1.2.3-rc.1",
            },
            id="prerelease-before-any-publisher",
        ),
        pytest.param({"CIWF_PLAN": json.dumps({"announcement_tag": TAG})}, id="plan-without-prerelease-flag"),
        pytest.param(
            {"CIWF_PLAN": json.dumps({"announcement_tag": TAG, "announcement_is_prerelease": "false"})},
            id="prerelease-flag-a-string",
        ),
    ],
)
def test_a_publishing_run_off_its_release_verify_branch_fails(tmp_path, env):
    code, _, stdout = bind(tmp_path, **env)
    assert code == 1 and "::error::" in stdout


@pytest.mark.parametrize(
    "env",
    [
        {"CIWF_DISPATCH_TAG": "dry-run", "GITHUB_REF": "refs/heads/main"},
        {"CIWF_DISPATCH_TAG": "", "GITHUB_REF": "refs/heads/main"},
        {"CIWF_EVENT": "pull_request", "CIWF_DISPATCH_TAG": "", "GITHUB_REF": "refs/pull/4/merge"},
    ],
)
def test_a_run_that_publishes_nothing_skips_the_binding_and_says_so(tmp_path, env):
    code, _, stdout = bind(tmp_path, **env)
    assert code == 0 and "publishes nothing" in stdout
