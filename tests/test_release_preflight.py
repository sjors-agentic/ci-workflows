"""release-preflight.yml's step against a fake `gh`: it polls only the run its dispatch returned,
and passes only when that run concludes `success` on the PR head before the deadline."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release-preflight.yml"
SHA = "a" * 40
BODY = '{"ref":"release-please--branches--main","inputs":{"dry-run":"true"},"return_run_details":true}'
DISPATCH = f"repos/o/r/actions/workflows/publish.yml/dispatches {BODY}"
RUN = "repos/o/r/actions/runs/42"
RETURNED = {"workflow_run_id": 42, "html_url": "https://github.com/o/r/actions/runs/42"}
# Logs each call; answers a dispatch from `dispatch`, a run read from the next entry of `runs` (null: an API error).
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_GH"]
path = next(a for a in sys.argv if a.startswith("repos/"))
body = sys.stdin.read().strip() if "--input" in sys.argv else ""
open(f"{d}/calls", "a").write(f"{path} {body}".strip() + "\\n")
replies = json.load(open(f"{d}/runs"))
if path.endswith("/dispatches"):
    reply = json.load(open(f"{d}/dispatch"))
elif path.endswith("/cancel"):
    reply = {}
else:
    reply = replies.pop(0) if len(replies) > 1 else replies[0]
    json.dump(replies, open(f"{d}/runs", "w"))
if reply is None:
    sys.exit(1)
print(json.dumps(reply))
"""


def poll(conclusion: str | None = "success", status: str = "completed", head: str = SHA) -> dict:
    return {"head_sha": head, "status": status, "conclusion": conclusion}


def preflight(tmp_path: Path, runs: list, dispatch: object = RETURNED, **env: str) -> tuple[int, list[str]]:
    """(exit code, the gh calls) of the step, given the dispatch reply and the run reads."""
    step = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["preflight"]["steps"][0]
    (tmp_path / "bin").mkdir()
    for name, text in {"gh": FAKE_GH, "sleep": "#!/bin/sh\n"}.items():
        (tmp_path / "bin" / name).write_text(text, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "dispatch").write_text(json.dumps(dispatch))
    (tmp_path / "runs").write_text(json.dumps(runs))
    values = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "FAKE_GH": str(tmp_path),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REF_TYPE": "branch",
        "GITHUB_REF_NAME": "7/merge",
        "CIWF_WORKFLOW": "publish.yml",
        "CIWF_BRANCH": "release-please--branches--main",
        "CIWF_SHA": SHA,
        "CIWF_HEAD_REPO": "o/r",
        "CIWF_DEADLINE_SECONDS": "600",
    } | env
    done = subprocess.run(["bash", "-c", step["run"]], env=values, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else []


def test_polls_only_the_dispatched_run_and_passes_on_its_success(tmp_path):
    assert preflight(tmp_path, [poll(None, "queued"), None, poll()]) == (0, [DISPATCH, RUN, RUN, RUN])


@pytest.mark.parametrize("conclusion", ["failure", "skipped", "cancelled", "startup_failure", "timed_out", None])
def test_any_other_conclusion_fails(tmp_path, conclusion):
    assert preflight(tmp_path, [poll(conclusion)]) == (1, [DISPATCH, RUN])


def test_a_run_on_another_commit_fails_and_is_cancelled(tmp_path):
    assert preflight(tmp_path, [poll(head="b" * 40)]) == (1, [DISPATCH, RUN, f"{RUN}/cancel"])


def test_a_success_read_after_the_deadline_fails(tmp_path):
    assert preflight(tmp_path, [poll()], CIWF_DEADLINE_SECONDS="0") == (1, [DISPATCH, RUN])


def test_a_run_that_stays_unreadable_fails(tmp_path):
    assert preflight(tmp_path, [None]) == (1, [DISPATCH] + [RUN] * 5)


@pytest.mark.parametrize("dispatch", [None, {}, {"workflow_run_id": 0}, {"workflow_run_id": "42"}])
def test_a_refused_dispatch_or_one_without_a_run_id_fails(tmp_path, dispatch):
    assert preflight(tmp_path, [poll()], dispatch) == (1, [DISPATCH])


@pytest.mark.parametrize(
    "env",
    [
        {"CIWF_BRANCH": "", "CIWF_SHA": "", "GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v1.0.0"},
        {"CIWF_HEAD_REPO": "fork/r"},
        {"CIWF_WORKFLOW": "../publish.yml"},
    ],
)
def test_refuses_a_tag_ref_a_fork_and_a_bad_file_name(tmp_path, env):
    assert preflight(tmp_path, [poll()], **env) == (1, [])
