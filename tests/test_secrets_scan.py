"""The SARIF report check in actions/secrets-scan, run with jq against the filter in the action."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parent.parent / "actions" / "secrets-scan" / "action.yml"
TOOL = {"driver": {"name": "gitleaks"}}


def report_filter() -> str:
    m = re.search(r"""n=\$\(jq -e '(.*?)' "\$report" """.strip(), WORKFLOW.read_text(encoding="utf-8"), re.DOTALL)
    assert m, "the SARIF report check is missing from actions/secrets-scan"
    return m.group(1)


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")
@pytest.mark.parametrize(
    ("report", "count"),
    [
        ({"version": "2.1.0", "runs": [{"tool": TOOL, "results": []}]}, "0"),
        ({"version": "2.1.0", "runs": [{"tool": TOOL}]}, "0"),
        ({"version": "2.1.0", "runs": [{"tool": TOOL, "results": [{}, {}]}]}, "2"),
        ({"version": "2.1.0", "runs": [{"tool": TOOL, "results": False}]}, None),
        ({"version": "2.1.0", "runs": [{"tool": TOOL, "results": None}]}, None),
        ({"version": "2.1.0", "runs": [{"tool": TOOL, "results": {}}]}, None),
        ({"version": "2.1.0", "runs": [{"results": {}}]}, None),
        ({"version": "2.1.0", "runs": [{"tool": "gitleaks", "results": []}]}, None),
        ({"version": "2.1.0", "runs": []}, None),
        ({"version": "2.0.0", "runs": [{"tool": TOOL, "results": []}]}, None),
    ],
)
def test_report_check_counts_only_well_formed_reports(report, count):
    p = subprocess.run(["jq", "-e", report_filter()], input=json.dumps(report), capture_output=True, text=True, check=False)
    assert (p.stdout.strip() if p.returncode == 0 else None) == count
