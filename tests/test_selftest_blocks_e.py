import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import selftest_blocks_e

OUTPUTS = {"lanes": '{"lint":true}', "heavy": "false"}


def needs(planner: str, action_result: str, action_outputs: dict | None = None) -> dict:
    return {
        "plan-scope": {"result": "success", "outputs": {"planner": planner}},
        "plan-live": {"result": "success", "outputs": OUTPUTS},
        "plan-action": {"result": action_result, "outputs": action_outputs or {}},
    }


def test_plan_action_must_run_and_match_when_a_planner_file_changed():
    assert selftest_blocks_e.check_plan_action(needs("true", "success", OUTPUTS)) == []
    assert "differ" in selftest_blocks_e.check_plan_action(needs("true", "success", {**OUTPUTS, "heavy": "true"}))[0]
    assert "expected success" in selftest_blocks_e.check_plan_action(needs("true", "skipped"))[0]


def test_plan_action_must_be_skipped_when_no_planner_file_changed():
    assert selftest_blocks_e.check_plan_action(needs("false", "skipped")) == []
    assert "expected skipped" in selftest_blocks_e.check_plan_action(needs("false", "success", OUTPUTS))[0]


def test_plan_scope_must_report_a_boolean():
    assert "planner output" in selftest_blocks_e.check_plan_action({"plan-live": {"outputs": OUTPUTS}})[0]


WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "self-test-blocks-e.yml"


def scope_planner(tmp_path: Path, files: dict[str, str], change) -> str:
    """Runs the plan-scope step on a pull request whose last commit applies `change` to a repo holding `files`."""
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["plan-scope"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "scope")
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid"}
    env |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)

    git("init", "-q")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    change(repo, git)
    git("add", "-A")
    git("commit", "-q", "-m", "change")
    out = tmp_path / "out"
    subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=repo,
        env={**env, "EVENT": "pull_request", "GITHUB_OUTPUT": str(out)},
        check=True,
        capture_output=True,
    )
    return out.read_text(encoding="utf-8").strip()


def touch(rel: str):
    return lambda repo, git: (repo / rel).write_text("changed\n", encoding="utf-8")


BASE_TREE = {
    "actions/plan/action.yml": "name: plan\n" * 20,
    "scripts/ciwf/__init__.py": "",
    "scripts/ciwf/plan.py": "import ciwf\n",
    "docs/a.md": "# a\n",
}


@pytest.mark.parametrize("rel", ["scripts/ciwf/__init__.py", "scripts/ciwf/plan.py", "actions/plan/action.yml"])
def test_plan_scope_sees_every_file_of_the_planner_import_closure(tmp_path, rel):
    assert scope_planner(tmp_path, BASE_TREE, touch(rel)) == "planner=true"


def test_plan_scope_ignores_a_file_the_planner_does_not_use(tmp_path):
    assert scope_planner(tmp_path, BASE_TREE, touch("docs/a.md")) == "planner=false"


def test_plan_scope_sees_a_rename_out_of_a_planner_directory(tmp_path):
    def move(repo, git):
        (repo / "elsewhere").mkdir()
        git("mv", "actions/plan/action.yml", "elsewhere/action.yml")

    assert scope_planner(tmp_path, BASE_TREE, move) == "planner=true"
