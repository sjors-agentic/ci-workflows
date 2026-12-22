"""The exact-head step (docs/rc-gate.md#exact-head-checkouts): which commit a block checks out."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SNIPPET = ROOT / "scripts" / "snippets" / "exact-head.yml"
HEAD = "a" * 40
RELEASE = "release-please--branches--main--components--x"
REPO = "o/r"


def decide(tmp_path, exact: str, event: str, head_ref: str, head_repo: str = REPO) -> tuple[int, str, str]:
    """(exit code, the step's GITHUB_OUTPUT, its log)."""
    script = yaml.safe_load(SNIPPET.read_text(encoding="utf-8"))[0]["run"]
    tmp_path.mkdir(parents=True, exist_ok=True)
    out = tmp_path / "out"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(out),
        "CIWF_EXACT_HEAD": exact,
        "CIWF_EVENT": event,
        "CIWF_HEAD_REF": head_ref,
        "CIWF_HEAD_SHA": HEAD if event == "pull_request" else "",
        "CIWF_HEAD_REPO": head_repo if event == "pull_request" else "",
        "CIWF_REPO": REPO,
    }
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)
    return done.returncode, out.read_text() if out.exists() else "", done.stdout + done.stderr


@pytest.mark.parametrize(
    ("exact", "event", "head_ref", "ref"),
    [
        ("auto", "pull_request", RELEASE, HEAD),
        ("auto", "pull_request", "feat/x", ""),
        ("auto", "pull_request", "Release-Please--example", ""),
        ("true", "pull_request", "feat/x", HEAD),
        ("false", "pull_request", RELEASE, ""),
        ("true", "merge_group", "", ""),
        ("true", "push", "", ""),
        ("auto", "schedule", "", ""),
    ],
)
def test_the_pr_head_only_on_a_pull_request_that_asks_for_it(tmp_path, exact, event, head_ref, ref):
    assert decide(tmp_path, exact, event, head_ref)[:2] == (0, f"ref={ref}\n")


def test_a_bad_value_fails_the_job(tmp_path):
    code, output, log = decide(tmp_path, "yes", "pull_request", RELEASE)
    assert (code, output) == (1, "") and "exact-head must be auto, true or false" in log


def test_a_fork_branch_named_like_a_release_pr_keeps_the_merge_commit(tmp_path):
    assert decide(tmp_path, "auto", "pull_request", RELEASE, head_repo="fork/r")[:2] == (0, "ref=\n")
    assert decide(tmp_path / "true", "true", "pull_request", "feat/x", head_repo="fork/r")[:2] == (0, f"ref={HEAD}\n")


@pytest.mark.parametrize("event", ["push", "merge_group", "schedule"])
def test_other_events_ignore_the_input_a_bad_value_included(tmp_path, event):
    assert decide(tmp_path, "yes", event, "")[:2] == (0, "ref=\n")


def steps_of(workflow: str, job: str) -> list[dict]:
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    return doc["jobs"][job]["steps"]


def test_plan_action_checks_out_the_commit_plan_yml_does():
    """self-test-blocks-e compares actions/plan with plan.yml (default exact-head auto): same decision, same checkout."""
    live, action = steps_of("plan.yml", "plan"), steps_of("self-test-blocks-e.yml", "plan-action")
    decide_live, decide_action = live[0], action[0]
    assert decide_live["id"] == decide_action["id"] == "exact-head"
    assert decide_live["run"] == decide_action["run"]
    assert decide_live["env"] | {"CIWF_EXACT_HEAD": "auto"} == decide_action["env"]
    inputs = yaml.safe_load((ROOT / ".github" / "workflows" / "plan.yml").read_text(encoding="utf-8"))[True]["workflow_call"][
        "inputs"
    ]
    assert inputs["exact-head"]["default"] == "auto"
    assert live[1]["with"] == action[1]["with"]
    assert action[1]["with"]["ref"] == "${{ steps.exact-head.outputs.ref }}"
