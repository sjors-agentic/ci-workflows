"""The exact-head step (docs/rc-gate.md#exact-head-checkouts): which commit a block checks out."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

SNIPPET = Path(__file__).resolve().parent.parent / "scripts" / "snippets" / "exact-head.yml"
HEAD = "a" * 40
RELEASE = "release-please--branches--main--components--x"


def decide(tmp_path, exact: str, event: str, head_ref: str) -> tuple[int, str, str]:
    """(exit code, the step's GITHUB_OUTPUT, its log)."""
    script = yaml.safe_load(SNIPPET.read_text(encoding="utf-8"))[0]["run"]
    out = tmp_path / "out"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(out),
        "CIWF_EXACT_HEAD": exact,
        "CIWF_EVENT": event,
        "CIWF_HEAD_REF": head_ref,
        "CIWF_HEAD_SHA": HEAD if event == "pull_request" else "",
    }
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)
    return done.returncode, out.read_text() if out.exists() else "", done.stdout + done.stderr


@pytest.mark.parametrize(
    ("exact", "event", "head_ref", "ref"),
    [
        ("auto", "pull_request", RELEASE, HEAD),
        ("auto", "pull_request", "feat/x", ""),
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
