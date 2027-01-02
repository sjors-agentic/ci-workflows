"""cargo-dist-evidence.yml's steps against a fake `gh` and the runs list in tests/data/cargo-dist-evidence: a
release passes only when a completed, successful run of the named CI workflow, on an accepted event, in this
repository and not a fork, has head_sha exactly the release run's commit; a publishing run must also be the
dispatch of its plan's tag on `release-verify/<tag>`. Anything else, an unreadable answer included, fails. A
merge_group run that is still queued or in progress is polled for, up to `wait-minutes`; the fake `sleep` returns at
once and logs its seconds."""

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
RUNS = f"repos/o/r/actions/workflows/ci.yml/runs?head_sha={SHA}&per_page=100"
TAG = "v1.2.3"
PLAN = json.dumps({"announcement_tag": TAG, "announcement_is_prerelease": False})
# Logs the path it was called with; prints `replies[path]` (a string verbatim, anything else as JSON), or exits 1
# when it is null or missing. `{"polls": [...]}` is the replies of successive calls, the last one repeating.
# `status=success` filters the runs as the API does.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d, path = os.environ["FAKE_GH"], sys.argv[-1]
key = path.replace("status=success&", "")
log = f"{d}/calls"
earlier = open(log).read().splitlines().count(path) if os.path.exists(log) else 0
open(log, "a").write(path + "\\n")
reply = json.load(open(f"{d}/replies")).get(key)
if isinstance(reply, dict) and "polls" in reply:
    reply = reply["polls"][min(earlier, len(reply["polls"]) - 1)]
if reply is None:
    sys.exit(1)
if key != path and isinstance(reply, dict):
    found = [r for r in reply["workflow_runs"] if r["conclusion"] == "success"]
    total = reply["total_count"] - len(reply["workflow_runs"]) + len(found)
    reply = {"total_count": total, "workflow_runs": found}
print(reply if isinstance(reply, str) else json.dumps(reply))
"""
FAKE_SLEEP = """#!/usr/bin/env bash
echo "$1" >> "$FAKE_GH/sleeps"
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
    for tool, source in (("gh", FAKE_GH), ("sleep", FAKE_SLEEP)):
        (tmp_path / "bin" / tool).write_text(source, encoding="utf-8")
        (tmp_path / "bin" / tool).chmod(0o755)
    (tmp_path / "replies").write_text(json.dumps(replies))
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    values |= {"GITHUB_OUTPUT": str(tmp_path / "output"), "GITHUB_SHA": SHA}
    values |= job().get("env", {}) | env
    done = subprocess.run(["bash", "-c", step(name)["run"]], env=values, capture_output=True, text=True, check=False, timeout=60)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], done.stdout


DEFAULT_EVENTS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]["events"]["default"]
HEADGREEN = {"CIWF_EVENTS": "merge_group workflow_dispatch"}


def run_path(run_id: int) -> str:
    return f"repos/o/r/actions/runs/{run_id}"


def find(tmp_path: Path, reply: object, env: dict | None = None, recheck: dict | None = None) -> tuple[int, list[str], str]:
    """Step "Find the CI run of this commit" under the workflow's default events unless `env` names others. The
    recheck of a run reads it as the list showed it, unless `recheck` maps its path to another answer."""
    replies = {}
    for answer in reply.get("polls", [reply]) if isinstance(reply, dict) else []:
        listed = answer.get("workflow_runs") if isinstance(answer, dict) else None
        if isinstance(listed, list):
            replies |= {run_path(r["id"]): r for r in listed if isinstance(r, dict) and "id" in r}
    replies |= (recheck or {}) | {RUNS: reply}
    values = {"CIWF_WORKFLOW": "ci.yml", "CIWF_EVENTS": DEFAULT_EVENTS, "CIWF_SHA": SHA, "CIWF_WAIT_MINUTES": "0"}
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


WAIT = {"CIWF_WAIT_MINUTES": "30"}


def run(**changes) -> dict:
    return runs_with(**changes)["workflow_runs"][0]


def pending(status: str = "in_progress", **changes) -> dict:
    return run(status=status, conclusion=None, **changes)


def listing(*found: dict) -> dict:
    return {"total_count": len(found), "workflow_runs": list(found)}


def polls(*answers: object) -> dict:
    return {"polls": list(answers)}


def sleeps(tmp_path: Path) -> list[str]:
    log = tmp_path / "sleeps"
    return log.read_text().splitlines() if log.exists() else []


def output(tmp_path: Path) -> str:
    written = tmp_path / "output"
    return written.read_text() if written.exists() else ""


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_waits_for_a_run_that_is_still_going_and_takes_it_when_it_succeeds(tmp_path, status):
    replies = polls(listing(pending(status)), listing(pending()), listing(run()))
    code, calls, stdout = find(tmp_path, replies, WAIT)
    assert (code, calls, output(tmp_path)) == (0, [RUNS, RUNS, RUNS, run_path(9)], "run-id=9\n")
    assert sleeps(tmp_path) == ["30", "30"]
    assert f"run 9 is {status}" in stdout and "run 9 is in_progress" in stdout


@pytest.mark.parametrize(
    "last",
    [
        pytest.param(run(conclusion="failure"), id="failure"),
        pytest.param(run(conclusion="cancelled"), id="cancelled"),
        pytest.param(run(run_attempt=2), id="rerun-during-the-wait-finished"),
        pytest.param(pending(run_attempt=2), id="rerun-during-the-wait-still-going"),
    ],
)
def test_a_waited_for_run_that_does_not_verify_fails_closed(tmp_path, last):
    code, calls, stdout = find(tmp_path, polls(listing(pending()), listing(last)), WAIT)
    assert (code, calls, output(tmp_path), sleeps(tmp_path)) == (1, [RUNS, RUNS], "", ["30"])
    assert "::error::found no successful first-attempt run" in stdout


def test_keeps_waiting_for_a_pending_run_beside_a_failed_one(tmp_path):
    replies = polls(listing(run(conclusion="failure"), pending(id=10)), listing(run(conclusion="failure"), run(id=10)))
    assert find(tmp_path, replies, WAIT)[:2] == (0, [RUNS, RUNS, run_path(10)])
    assert (output(tmp_path), sleeps(tmp_path)) == ("run-id=10\n", ["30"])


@pytest.mark.parametrize(
    "found, env",
    [
        pytest.param(listing(), {}, id="no-run"),
        pytest.param(listing(run(conclusion="failure")), {}, id="failed-run"),
        pytest.param(listing(pending(run_attempt=2)), {}, id="pending-rerun"),
        pytest.param(listing(pending(event="pull_request")), {}, id="pending-pull-request"),
        pytest.param(listing(pending(head_sha="b" * 40)), {}, id="pending-other-commit"),
        pytest.param(listing(pending(repository={"full_name": "fork/r"})), {}, id="pending-other-repo"),
        pytest.param(listing(pending(head_repository={"full_name": "fork/r"})), {}, id="pending-fork"),
        pytest.param(listing(pending(event="workflow_dispatch")), HEADGREEN, id="pending-dispatch-opted-in"),
        pytest.param(listing(pending(event="push")), {"CIWF_EVENTS": "push"}, id="pending-push-opted-in"),
        pytest.param(listing(pending()), {"CIWF_EVENTS": "push"}, id="pending-merge-group-not-accepted"),
    ],
)
def test_does_not_wait_when_no_merge_group_run_of_the_commit_can_still_verify(tmp_path, found, env):
    assert find(tmp_path, found, WAIT | env)[:2] == (1, [RUNS])
    assert (output(tmp_path), sleeps(tmp_path)) == ("", [])


def test_a_successful_run_is_taken_without_waiting_for_a_pending_one(tmp_path):
    assert find(tmp_path, listing(run(), pending(id=10)), WAIT)[:2] == (0, [RUNS, run_path(9)])
    assert (output(tmp_path), sleeps(tmp_path)) == ("run-id=9\n", [])


def test_the_wait_ends_after_wait_minutes(tmp_path):
    code, calls, stdout = find(tmp_path, listing(pending()), {"CIWF_WAIT_MINUTES": "2"})
    assert (code, calls, output(tmp_path), sleeps(tmp_path)) == (1, [RUNS] * 5, "", ["30"] * 4)
    assert "after waiting 2 minutes" in stdout and "run 9 is in_progress" in stdout


@pytest.mark.parametrize(
    "later",
    [
        pytest.param(None, id="api-error"),
        pytest.param("", id="empty-answer"),
        pytest.param(listing(run()) | {"total_count": 101}, id="next-page"),
    ],
)
def test_a_list_that_fails_during_the_wait_fails_closed(tmp_path, later):
    assert find(tmp_path, polls(listing(pending()), later), WAIT)[:2] == (1, [RUNS, RUNS])
    assert output(tmp_path) == ""


@pytest.mark.parametrize("minutes", ["", "-1", "1.5", "61", "08", "thirty"])
def test_wait_minutes_outside_0_to_60_fails_before_any_lookup(tmp_path, minutes):
    assert find(tmp_path, listing(run()), {"CIWF_WAIT_MINUTES": minutes})[:2] == (1, [])


def test_wait_minutes_is_wired_and_the_job_outlives_the_longest_wait():
    wait = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]["wait-minutes"]
    assert (wait["type"], wait["default"]) == ("number", 30)
    assert step("Find the CI run of this commit")["env"]["CIWF_WAIT_MINUTES"] == "${{ inputs.wait-minutes }}"
    assert job()["timeout-minutes"] >= 60 + 15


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
