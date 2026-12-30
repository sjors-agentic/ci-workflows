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
BODY = '{"ref":"release-x","inputs":{"dry-run":"true"},"return_run_details":true}'
DISPATCH, RUN = f"repos/o/r/actions/workflows/publish.yml/dispatches {BODY}", "repos/o/r/actions/runs/42"
# Logs each call; answers a dispatch from `dispatch`, a run read from the next entry of `runs`; null exits 1.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_GH"]
path = next(a for a in sys.argv if a.startswith("repos/"))
open(f"{d}/calls", "a").write((path + " " + (sys.stdin.read() if "--input" in sys.argv else "")).strip() + "\\n")
runs = json.load(open(f"{d}/runs"))
reply = json.load(open(f"{d}/dispatch")) if path.endswith("/dispatches") else {} if path.endswith("/cancel") else (
    runs.pop(0) if len(runs) > 1 else runs[0]
)
json.dump(runs, open(f"{d}/runs", "w"))
sys.exit(1) if reply is None else print(json.dumps(reply))
"""


def poll(conclusion: str | None = "success", status: str = "completed", head: str = SHA) -> dict:
    return {"head_sha": head, "status": status, "conclusion": conclusion}


def preflight(tmp_path: Path, runs: list, dispatch: object, env: dict) -> tuple[int, list[str]]:
    """(exit code, the gh calls) of the step."""
    step = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["preflight"]["steps"][0]
    (tmp_path / "bin").mkdir()
    for name, text in {"gh": FAKE_GH, "sleep": "#!/bin/sh\n"}.items():
        (tmp_path / "bin" / name).write_text(text, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "dispatch").write_text(json.dumps(dispatch))
    (tmp_path / "runs").write_text(json.dumps(runs))
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REF_TYPE": "branch", "GITHUB_REF_NAME": "7/merge"}
    values |= {"CIWF_WORKFLOW": "publish.yml", "CIWF_BRANCH": "release-x", "CIWF_SHA": SHA, "CIWF_HEAD_REPO": "o/r"}
    values |= {"CIWF_DEADLINE_SECONDS": "600"} | env
    done = subprocess.run(["bash", "-c", step["run"]], env=values, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else []


def test_polls_only_the_dispatched_run_and_passes_on_its_success(tmp_path):
    runs = [poll(None, "queued"), None, poll()]
    assert preflight(tmp_path, runs, {"workflow_run_id": 42}, {}) == (0, [DISPATCH, RUN, RUN, RUN])


@pytest.mark.parametrize(
    ("runs", "dispatch", "env", "calls"),
    [
        *[([poll(c)], 42, {}, [DISPATCH, RUN]) for c in ["failure", "skipped", "cancelled", "startup_failure", None]],
        ([poll(head="b" * 40)], 42, {}, [DISPATCH, RUN, f"{RUN}/cancel"]),  # another commit: cancelled
        ([poll()], 42, {"CIWF_DEADLINE_SECONDS": "0"}, [DISPATCH, RUN]),  # success read after the deadline
        ([None], 42, {}, [DISPATCH] + [RUN] * 5),  # five failed reads in a row
        *[([poll()], d, {}, [DISPATCH]) for d in [None, {}, 0, "42"]],  # refused, or no positive integer id
        ([poll()], 42, {"CIWF_BRANCH": "", "CIWF_SHA": "", "GITHUB_REF_TYPE": "tag"}, []),
        ([poll()], 42, {"CIWF_HEAD_REPO": "fork/r"}, []),
        ([poll()], 42, {"CIWF_WORKFLOW": "../publish.yml"}, []),
    ],
)
def test_fails_closed(tmp_path, runs, dispatch, env, calls):
    reply = dispatch if dispatch in (None, {}) else {"workflow_run_id": dispatch}
    assert preflight(tmp_path, runs, reply, env) == (1, calls)
