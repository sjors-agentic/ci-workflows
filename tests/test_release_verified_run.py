"""release-verified-run.yml's steps against a fake `gh`: the run must be a successful merge_group run of the
named workflow in this repository for exactly the commit, and a run without matching artifacts fails closed."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release-verified-run.yml"
SHA = "a" * 40
LIST = f"repos/o/r/actions/workflows/ci.yml/runs?event=merge_group&status=success&head_sha={SHA}&per_page=100"
# Logs the path it was called with; prints the file `reply`, or exits 1 when it is null.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_GH"]
open(f"{d}/calls", "a").write(sys.argv[-1] + "\\n")
reply = json.load(open(f"{d}/reply"))
sys.exit(1) if reply is None else print(json.dumps(reply))
"""


def steps() -> dict[str, str]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return {step["name"]: step.get("run", "") for step in jobs["fetch"]["steps"]}


def run(**changes) -> dict:
    """A run that the find step accepts, with `changes` applied."""
    repo = {"full_name": "o/r"}
    base = {"id": 7, "event": "merge_group", "status": "completed", "conclusion": "success", "head_sha": SHA}
    return base | {"repository": repo, "head_repository": repo} | changes


def find(tmp_path: Path, reply: object, env: dict | None = None) -> tuple[int, list[str], str, str]:
    """(exit code, the gh calls, the step's outputs, its stdout) of the find step."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "gh").write_text(FAKE_GH, encoding="utf-8")
    (tmp_path / "bin" / "gh").chmod(0o755)
    (tmp_path / "reply").write_text(json.dumps(reply))
    output = tmp_path / "output"
    output.write_text("")
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_OUTPUT": str(output)}
    values |= {"CIWF_WORKFLOW": "ci.yml", "CIWF_SHA": SHA} | (env or {})
    script = steps()["Find the verified run"]
    done = subprocess.run(["bash", "-c", script], env=values, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], output.read_text(), done.stdout


def test_takes_the_newest_verified_run_of_the_commit(tmp_path):
    reply = {"workflow_runs": [run(), run(id=9), run(id=8)]}
    assert find(tmp_path, reply)[:3] == (0, [LIST], "run-id=9\n")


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
    ],
)
def test_a_run_that_is_not_verified_fails_closed(tmp_path, candidate):
    assert find(tmp_path, {"workflow_runs": [candidate]})[:3] == (1, [LIST], "")


@pytest.mark.parametrize(
    ("reply", "env", "calls"),
    [
        (None, {}, [LIST]),  # the list fails
        ({}, {}, [LIST]),  # no runs
        ({"workflow_runs": []}, {}, [LIST]),
        ({"workflow_runs": [run()]}, {"CIWF_WORKFLOW": "../ci.yml"}, []),
        ({"workflow_runs": [run()]}, {"CIWF_SHA": "main"}, []),
        ({"workflow_runs": [run()]}, {"CIWF_SHA": ""}, []),
    ],
)
def test_fails_closed(tmp_path, reply, env, calls):
    assert find(tmp_path, reply, env)[:3] == (1, calls, "")


def test_names_the_missing_run(tmp_path):
    stdout = find(tmp_path, {"workflow_runs": [run(event="workflow_dispatch")]})[3]
    assert f"::error::found no successful merge_group run of ci.yml in o/r with head_sha {SHA}" in stdout


@pytest.mark.parametrize(("files", "code"), [([], 1), (["release-dist/x.whl"], 0)])
def test_no_matching_artifact_fails_closed(tmp_path, files, code):
    directory = tmp_path / "verified"
    for name in files:
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text("x")
    env = {"PATH": os.environ["PATH"], "CIWF_DIR": str(directory), "CIWF_PATTERN": "release-dist", "CIWF_RUN": "run"}
    env |= {"GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    done = subprocess.run(["bash", "-c", steps()["Require the artifacts"]], env=env, capture_output=True, text=True, check=False)
    assert done.returncode == code, done.stdout
