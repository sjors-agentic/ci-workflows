"""cargo-dist-tag.yml's steps against a fake `gh`: the release App creates the plan's tag at the release commit, as
the last publish step, only on a publishing dispatch of that tag on `release-verify/<tag>` and only for a stable
version; an existing tag counts only when it already points at that commit."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from test_cargo_dist_dispatch import FAKE_GH

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "cargo-dist-tag.yml"
SHA = "a" * 40
TAG = "v1.2.3"
PLAN = json.dumps({"announcement_tag": TAG, "announcement_is_prerelease": False})
CREATE = "POST repos/o/r/git/refs"
REF = f"GET repos/o/r/git/ref/tags/{TAG}"


def job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["tag"]


def step(name: str) -> dict:
    return next(s for s in job()["steps"] if s.get("name") == name)


def execute(tmp_path: Path, name: str, replies: dict, env: dict) -> tuple[int, list[str], str, str]:
    """(exit code, the gh calls, the step's outputs, stdout) of step `name`."""
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bin" / "gh").write_text(FAKE_GH, encoding="utf-8")
    (tmp_path / "bin" / "gh").chmod(0o755)
    (tmp_path / "replies").write_text(json.dumps(replies))
    output = tmp_path / "output"
    output.write_text("")
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"GITHUB_OUTPUT": str(output), "GITHUB_SHA": SHA} | env
    done = subprocess.run(["bash", "-c", step(name)["run"]], env=values, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], output.read_text(), done.stdout


def bind(tmp_path: Path, **env: str) -> tuple[int, list[str], str, str]:
    values = {"CIWF_EVENT": "workflow_dispatch", "CIWF_DISPATCH_TAG": TAG, "CIWF_PLAN": PLAN}
    values |= {"GITHUB_REF": f"refs/heads/release-verify/{TAG}"}
    return execute(tmp_path, "Bind the tag to the run", {}, values | env)


def create(tmp_path: Path, replies: dict) -> tuple[int, list[str], str, str]:
    return execute(tmp_path, "Create the tag at the release commit", replies, {"CIWF_TAG": TAG})


def test_the_app_token_creates_the_tag_and_github_token_holds_nothing():
    assert job()["permissions"] == {}
    assert job()["environment"] == "${{ inputs.environment }}"
    token = step("Mint the release App token")["with"]
    assert {k for k in token if k.startswith("permission-")} == {"permission-contents"}
    assert step("Create the tag at the release commit")["env"]["GH_TOKEN"] == "${{ steps.token.outputs.token }}"
    names = [s.get("name") for s in job()["steps"]]
    assert names.index("Bind the tag to the run") < names.index("Mint the release App token")


def test_a_publishing_run_on_its_release_verify_branch_names_its_tag(tmp_path):
    assert bind(tmp_path)[::2] == (0, f"tag={TAG}\n")


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({"CIWF_DISPATCH_TAG": "dry-run"}, id="dry-run"),
        pytest.param({"CIWF_EVENT": "push"}, id="push"),
        pytest.param({"GITHUB_REF": "refs/heads/main"}, id="default-branch"),
        pytest.param(
            {"CIWF_PLAN": json.dumps({"announcement_tag": "v1.2.4", "announcement_is_prerelease": False})}, id="plan-differs"
        ),
        pytest.param(
            {
                "CIWF_PLAN": json.dumps({"announcement_tag": "v1.2.4", "announcement_is_prerelease": False}),
                "GITHUB_REF": "refs/heads/release-verify/v1.2.4",
            },
            id="plan-and-branch-differ-from-the-dispatch",
        ),
        pytest.param({"CIWF_PLAN": json.dumps({"announcement_tag": TAG, "announcement_is_prerelease": True})}, id="prerelease"),
        pytest.param({"CIWF_PLAN": json.dumps({"announcement_tag": TAG})}, id="no-prerelease-flag"),
        pytest.param({"CIWF_PLAN": "not json"}, id="plan-malformed"),
    ],
)
def test_anything_else_creates_no_tag(tmp_path, env):
    code, calls, output, stdout = bind(tmp_path, **env)
    assert (code, calls, output) == (1, [], "") and "::error::" in stdout


def test_the_tag_is_created_at_the_release_commit(tmp_path):
    assert create(tmp_path, {CREATE: {"ref": f"refs/tags/{TAG}"}})[:2] == (0, [CREATE])


def test_an_existing_tag_at_the_release_commit_is_accepted(tmp_path):
    ref = {"ref": f"refs/tags/{TAG}", "object": {"type": "commit", "sha": SHA}}
    assert create(tmp_path, {REF: ref})[:2] == (0, [CREATE, REF])


@pytest.mark.parametrize(
    "ref",
    [
        pytest.param({"ref": f"refs/tags/{TAG}", "object": {"type": "commit", "sha": "b" * 40}}, id="other-commit"),
        pytest.param({"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": SHA}}, id="annotated"),
        pytest.param({"ref": f"refs/tags/{TAG}.1", "object": {"type": "commit", "sha": SHA}}, id="other-ref"),
        pytest.param("not json", id="malformed"),
        pytest.param(None, id="absent-and-not-creatable"),
    ],
)
def test_a_tag_elsewhere_stops_the_release(tmp_path, ref):
    code, calls, _, stdout = create(tmp_path, {REF: ref})
    assert (code, calls) == (1, [CREATE, REF]) and "::error::" in stdout
