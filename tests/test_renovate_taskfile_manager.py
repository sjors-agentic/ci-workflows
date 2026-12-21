"""The custom manager in renovate/ci-workflows.json bumps a stable `?ref=vX.Y.Z` tag, and no other."""

import json
import re
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "renovate" / "ci-workflows.json"
URL = "https://github.com/sjors-agentic/ci-workflows.git//taskfiles/ci.yml?ref="


def matcher() -> re.Pattern[str]:
    pattern = json.loads(CONFIG.read_text(encoding="utf-8"))["customManagers"][0]["matchStrings"][0]
    return re.compile(pattern.replace("(?<", "(?P<"))  # Renovate's RE2 names groups (?<n>), Python (?P<n>)


@pytest.mark.parametrize(
    "line",
    [f"    taskfile: {URL}v3.0.0\n", f"    taskfile: '{URL}v3.0.0'\n", f'    taskfile: "{URL}v3.0.0"\n', f"x: {URL}v3.0.0"],
)
def test_a_stable_tag_is_captured_in_full(line):
    m = matcher().search(line)
    assert m is not None
    assert m["depName"] == "sjors-agentic/ci-workflows"
    assert m["currentValue"] == "v3.0.0"


@pytest.mark.parametrize(
    "line", [f"    taskfile: {URL}v3.0.0-rc.1\n", f"    taskfile: {URL}v3.0\n", f"    taskfile: {URL}main\n"]
)
def test_a_prerelease_or_a_branch_is_left_alone(line):
    assert matcher().search(line) is None
