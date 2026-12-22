"""static-checks.yml's Verdict step (scripts/snippets/static-checks-verdict.sh): any enabled part that did not
succeed fails the job, and a disabled part reads `off`, never pass."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "snippets" / "static-checks-verdict.sh"
PARTS = ("supply-chain", "security", "secrets-scan")


def run(tmp_path: Path, **outcomes: str) -> tuple[int, str, str]:
    """outcomes: part (underscored) -> step outcome, or `off` for a disabled part."""
    parts = []
    for part in PARTS:
        outcome = outcomes.get(part.replace("-", "_"), "success")
        enabled = outcome != "off"
        parts.append({"part": part, "enabled": enabled, "outcome": outcome if enabled else "", "verdict": "pass"})
    summary = tmp_path / "summary"
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "CIWF_PARTS": json.dumps(parts),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    p = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    return p.returncode, p.stdout, summary.read_text()


pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")


def test_every_part_passing_passes(tmp_path):
    rc, out, summary = run(tmp_path)
    assert rc == 0, out
    assert "| supply-chain | success | pass |" in summary


@pytest.mark.parametrize("part", ["supply_chain", "security", "secrets_scan"])
@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped"])
def test_one_part_that_did_not_succeed_fails_the_job(tmp_path, part, outcome):
    rc, out, summary = run(tmp_path, **{part: outcome})
    assert rc == 1
    assert f"static-checks failed: {part.replace('_', '-')}" in out
    assert f"| {part.replace('_', '-')} | {outcome} |" in summary


def test_a_disabled_part_reads_off_and_does_not_fail(tmp_path):
    rc, _, summary = run(tmp_path, secrets_scan="off")
    assert rc == 0
    assert "| secrets-scan | off |" in summary


def test_an_enabled_part_with_no_outcome_fails(tmp_path):
    """A part whose step never ran reports an empty outcome: fail closed."""
    rc, _, summary = run(tmp_path, security="")
    assert rc == 1
    assert "| security | skipped |" in summary
