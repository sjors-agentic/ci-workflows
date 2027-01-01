"""release-verified-run.yml's steps against a fake `gh`: the run must be the first and only attempt of a
successful merge_group run of the named workflow in this repository for exactly the commit, with exactly one
artifact of the name; the run must still qualify after the download; and the calling run gets the files under
the artifact's name, as actions/download-artifact at the pinned SHA lays them out. A run that is still queued or
in progress is polled for, up to `wait-minutes`; the fake `sleep` returns at once and logs its seconds."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release-verified-run.yml"
SHA = "a" * 40
RUNS = f"repos/o/r/actions/workflows/ci.yml/runs?event=merge_group&head_sha={SHA}&per_page=100"
ARTIFACTS = "repos/o/r/actions/runs/9/artifacts?name=release-dist&per_page=100"
RUN = "repos/o/r/actions/runs/9"
# Logs the path it was called with; prints `replies[path]`, or exits 1 when it is null or missing. A list is the
# replies of successive calls, the last one repeating. `status=success` filters the runs as the API does.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d, path = os.environ["FAKE_GH"], sys.argv[-1]
key = path.replace("status=success&", "")
log = f"{d}/calls"
earlier = open(log).read().splitlines().count(path) if os.path.exists(log) else 0
open(log, "a").write(path + "\\n")
reply = json.load(open(f"{d}/replies")).get(key)
if isinstance(reply, list):
    reply = reply[min(earlier, len(reply) - 1)]
if reply is None:
    sys.exit(1)
if key != path:
    found = [r for r in reply["workflow_runs"] if r["conclusion"] == "success"]
    total = reply["total_count"] - len(reply["workflow_runs"]) + len(found)
    reply = {"total_count": total, "workflow_runs": found}
print(json.dumps(reply))
"""
FAKE_SLEEP = """#!/usr/bin/env bash
echo "$1" >> "$FAKE_GH/sleeps"
"""


def job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["fetch"]


def step(name: str) -> dict:
    return next(s for s in job()["steps"] if s["name"] == name)


def run(**changes) -> dict:
    """A run that the find step accepts, with `changes` applied."""
    repo = {"full_name": "o/r"}
    base = {"id": 9, "run_attempt": 1, "event": "merge_group", "status": "completed", "conclusion": "success"}
    return base | {"head_sha": SHA, "repository": repo, "head_repository": repo} | changes


def runs(*items: dict, total: int | None = None) -> dict:
    return {"total_count": len(items) if total is None else total, "workflow_runs": list(items)}


def artifact(**changes) -> dict:
    base = {"id": 5, "name": "release-dist", "expired": False, "workflow_run": {"id": 9, "head_sha": SHA}}
    return base | changes


def artifacts(*items: dict, total: int | None = None) -> dict:
    return {"total_count": len(items) if total is None else total, "artifacts": list(items)}


def execute(tmp_path: Path, name: str, replies: dict, env: dict) -> tuple[int, list[str], str, str]:
    """(exit code, the gh calls, the step's outputs, its stdout) of step `name`."""
    (tmp_path / "bin").mkdir(exist_ok=True)
    for tool, source in (("gh", FAKE_GH), ("sleep", FAKE_SLEEP)):
        (tmp_path / "bin" / tool).write_text(source, encoding="utf-8")
        (tmp_path / "bin" / tool).chmod(0o755)
    (tmp_path / "replies").write_text(json.dumps(replies))
    output = tmp_path / "output"
    output.write_text("")
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_OUTPUT": str(output)}
    values |= {"GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    values |= job().get("env", {}) | env
    done = subprocess.run(["bash", "-c", step(name)["run"]], env=values, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], output.read_text(), done.stdout


def find(tmp_path: Path, replies: dict, env: dict | None = None) -> tuple[int, list[str], str, str]:
    values = {"CIWF_WORKFLOW": "ci.yml", "CIWF_NAME": "release-dist", "CIWF_SHA": SHA, "CIWF_WAIT_MINUTES": "0"} | (env or {})
    return execute(tmp_path, "Find the verified run", replies, values)


def sleeps(tmp_path: Path) -> list[str]:
    log = tmp_path / "sleeps"
    return log.read_text().splitlines() if log.exists() else []


def pending(status: str = "in_progress", **changes) -> dict:
    return run(status=status, conclusion=None, **changes)


def recheck(tmp_path: Path, reply: object) -> tuple[int, list[str], str, str]:
    return execute(tmp_path, "Recheck the run", {RUN: reply}, {"CIWF_RUN_ID": "9", "CIWF_SHA": SHA})


def test_takes_the_newest_verified_run_of_the_commit_and_its_one_artifact(tmp_path):
    replies = {RUNS: runs(run(id=7), run(), run(id=8)), ARTIFACTS: artifacts(artifact())}
    assert find(tmp_path, replies)[:3] == (0, [RUNS, ARTIFACTS], "run-id=9\nartifact-id=5\n")


@pytest.mark.parametrize(
    "candidate",
    [
        run(event="pull_request"),  # a fork's pull request included
        run(event="workflow_dispatch"),
        run(event="push"),
        run(conclusion="failure"),
        run(conclusion=None, status="in_progress"),
        run(head_sha="b" * 40),
        run(repository={"full_name": "fork/r"}),
        run(head_repository={"full_name": "fork/r"}),
        run(run_attempt=2),  # a rerun: its artifacts may come from either attempt
        {k: v for k, v in run().items() if k != "run_attempt"},
    ],
)
def test_a_run_that_is_not_verified_fails_closed_and_names_the_missing_run(tmp_path, candidate):
    code, calls, output, stdout = find(tmp_path, {RUNS: runs(candidate), ARTIFACTS: artifacts(artifact())})
    assert (code, calls, output) == (1, [RUNS], "")
    assert f"::error::found no first-attempt successful merge_group run of ci.yml in o/r with head_sha {SHA}" in stdout


@pytest.mark.parametrize(
    "found",
    [
        artifacts(),  # none, or expired and deleted
        artifacts(artifact(expired=True)),
        artifacts(artifact(name="release-dist-2")),
        artifacts(artifact(workflow_run={"id": 8, "head_sha": SHA})),
        artifacts(artifact(workflow_run={"id": 9, "head_sha": "b" * 40})),
        artifacts(artifact(), artifact(id=6)),  # two of the name: which one the producer uploaded is unknown
        artifacts(artifact(), total=101),  # a next page: the answer is incomplete
        None,  # the list fails
    ],
)
def test_a_run_without_exactly_one_artifact_of_the_name_fails_closed(tmp_path, found):
    code, calls, output, _ = find(tmp_path, {RUNS: runs(run()), ARTIFACTS: found})
    assert (code, calls, output) == (1, [RUNS, ARTIFACTS], "run-id=9\n")


@pytest.mark.parametrize(
    ("replies", "env", "calls"),
    [
        ({}, {}, [RUNS]),  # the list fails
        ({RUNS: {}}, {}, [RUNS]),  # no runs
        ({RUNS: runs()}, {}, [RUNS]),
        ({RUNS: runs(run(), total=101)}, {}, [RUNS]),  # a next page could hold a newer run
        ({RUNS: runs(run())}, {"CIWF_WORKFLOW": "../ci.yml"}, []),
        ({RUNS: runs(run())}, {"CIWF_NAME": "../release-dist"}, []),
        ({RUNS: runs(run())}, {"CIWF_NAME": "release-*"}, []),
        ({RUNS: runs(run())}, {"CIWF_SHA": "main"}, []),
        ({RUNS: runs(run())}, {"CIWF_SHA": ""}, []),
    ],
)
def test_fails_closed(tmp_path, replies, env, calls):
    assert find(tmp_path, replies, env)[:3] == (1, calls, "")


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (run(), 0),
        (run(run_attempt=2, status="queued", conclusion=None), 1),  # rerun after the lookup
        (run(run_attempt=2), 1),  # and finished
        (None, 1),
    ],
)
def test_the_run_must_still_be_the_verified_first_attempt_after_the_download(tmp_path, reply, code):
    assert recheck(tmp_path, reply)[:2] == (code, [RUN])


WAIT = {"CIWF_WAIT_MINUTES": "30"}


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_waits_for_a_run_that_is_still_going_and_takes_it_when_it_succeeds(tmp_path, status):
    replies = {RUNS: [runs(pending(status)), runs(pending()), runs(run())], ARTIFACTS: artifacts(artifact())}
    code, calls, output, stdout = find(tmp_path, replies, WAIT)
    assert (code, calls, output) == (0, [RUNS, RUNS, RUNS, ARTIFACTS], "run-id=9\nartifact-id=5\n")
    assert sleeps(tmp_path) == ["30", "30"]
    assert f"run 9 is {status}" in stdout and "run 9 is in_progress" in stdout


@pytest.mark.parametrize(
    "last",
    [
        run(conclusion="failure"),
        run(conclusion="cancelled"),
        run(run_attempt=2),  # rerun during the wait, and finished
        pending(run_attempt=2),  # rerun during the wait, still going
    ],
)
def test_a_waited_for_run_that_does_not_verify_fails_closed(tmp_path, last):
    replies = {RUNS: [runs(pending()), runs(last)], ARTIFACTS: artifacts(artifact())}
    code, calls, output, stdout = find(tmp_path, replies, WAIT)
    assert (code, calls, output, sleeps(tmp_path)) == (1, [RUNS, RUNS], "", ["30"])
    assert "::error::found no first-attempt successful merge_group run" in stdout


@pytest.mark.parametrize(
    "found",
    [
        runs(),  # a tag on a commit that never went through the queue
        runs(run(conclusion="failure")),
        runs(pending(run_attempt=2)),
        runs(pending(event="pull_request")),
        runs(pending(head_sha="b" * 40)),
        runs(pending(repository={"full_name": "fork/r"})),
        runs(pending(head_repository={"full_name": "fork/r"})),
    ],
)
def test_does_not_wait_when_no_run_of_the_commit_can_still_verify(tmp_path, found):
    assert find(tmp_path, {RUNS: found}, WAIT)[:3] == (1, [RUNS], "")
    assert sleeps(tmp_path) == []


def test_a_verified_run_is_taken_without_waiting_for_another_one(tmp_path):
    replies = {RUNS: runs(run(), pending(id=10)), ARTIFACTS: artifacts(artifact())}
    assert find(tmp_path, replies, WAIT)[:3] == (0, [RUNS, ARTIFACTS], "run-id=9\nartifact-id=5\n")
    assert sleeps(tmp_path) == []


def test_the_wait_ends_after_wait_minutes(tmp_path):
    code, calls, output, stdout = find(tmp_path, {RUNS: runs(pending())}, {"CIWF_WAIT_MINUTES": "2"})
    assert (code, calls, output, sleeps(tmp_path)) == (1, [RUNS] * 5, "", ["30"] * 4)
    assert "after waiting 2 minutes" in stdout and "run 9 is in_progress" in stdout


@pytest.mark.parametrize("later", [None, runs(run(), total=101)])  # the list fails; a next page
def test_a_list_that_fails_during_the_wait_fails_closed(tmp_path, later):
    assert find(tmp_path, {RUNS: [runs(pending()), later]}, WAIT)[:3] == (1, [RUNS, RUNS], "")


@pytest.mark.parametrize("minutes", ["", "-1", "1.5", "61", "08", "thirty"])
def test_wait_minutes_outside_0_to_60_fails_closed(tmp_path, minutes):
    assert find(tmp_path, {RUNS: runs(run())}, {"CIWF_WAIT_MINUTES": minutes})[:3] == (1, [], "")


def test_wait_minutes_is_wired_and_the_job_outlives_the_longest_wait():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    wait = workflow[True]["workflow_call"]["inputs"]["wait-minutes"]
    assert (wait["type"], wait["default"]) == ("number", 30)
    assert step("Find the verified run")["env"]["CIWF_WAIT_MINUTES"] == "${{ inputs.wait-minutes }}"
    assert job()["timeout-minutes"] >= 60 + 15


def download_artifact(artifacts: dict[str, dict[str, str]], path: Path) -> None:
    """actions/download-artifact@9000827 by `artifact-ids`: a single artifact goes straight into `path`, several
    into one directory each (src/download-artifact.ts lines 185-194)."""
    for name, files in artifacts.items():
        for relative, text in files.items():
            target = (path if len(artifacts) == 1 else path / name) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)


def resolve(text: str, temp: Path) -> Path:
    return Path(text.replace("${{ runner.temp }}", str(temp)).replace("${{ inputs.name }}", "release-dist"))


def test_the_calling_run_gets_the_files_under_the_artifact_s_name(tmp_path):
    download = step("Download the artifact")["with"]
    assert download["artifact-ids"] == "${{ steps.find.outputs.artifact-id }}"
    assert download["run-id"] == "${{ steps.find.outputs.run-id }}"
    assert "pattern" not in download and "name" not in download
    # The queue's release-dist artifact as release-dist.yml uploads it: its directory's contents at the root.
    download_artifact({"release-dist": {"wheels/x.whl": "w", "archives/x.tar.gz": "a"}}, resolve(download["path"], tmp_path))
    uploaded = resolve(step("Upload it to this run")["with"]["path"], tmp_path)
    files = sorted(str(p.relative_to(uploaded)) for p in uploaded.rglob("*") if p.is_file())
    # The caller downloads `verified-run` into verified/ and reads verified/release-dist/wheels/.
    assert files == ["release-dist/archives/x.tar.gz", "release-dist/wheels/x.whl"]
    env = {"CIWF_DIR": str(uploaded), "CIWF_NAME": "release-dist", "CIWF_RUN": "run"}
    assert execute(tmp_path, "Require the files", {}, env)[0] == 0


def test_an_empty_download_fails_closed(tmp_path):
    env = {"CIWF_DIR": str(tmp_path / "verified"), "CIWF_NAME": "release-dist", "CIWF_RUN": "run"}
    assert execute(tmp_path, "Require the files", {}, env)[0] == 1
