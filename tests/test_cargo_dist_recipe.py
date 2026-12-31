"""The cargo-dist recipe of docs/cargo-dist.md, kept as fixtures/dist-plan/recipe: the docs' dist-workspace.toml is
the fixture's, the fixture's committed release.yml is what dist 0.34.0 generates from it (self-test-build's
dist-plan job runs `dist generate --check` on it), and that file uses no action by a moving tag."""

import re
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
RECIPE = REPO / "fixtures" / "dist-plan" / "recipe"
GENERATED = RECIPE / ".github" / "workflows" / "release.yml"
DOC = REPO / "docs" / "cargo-dist.md"
# dist 0.34.0's default_action_versions (cargo-dist/src/backend/ci/github.rs): every action its template can
# emit. An action the table leaves out is used at the moving tag beside it.
DIST_ACTIONS = {
    "actions/checkout": "v6",
    "actions/upload-artifact": "v7",
    "actions/download-artifact": "v8",
    "actions/attest": "v4",
    "swatinem/rust-cache": "v2",
    "actions/setup-node": "v6",
    "azure/login": "v2",
}
PINNED = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
LOCAL = re.compile(r"^[.$]/\.github/workflows/[A-Za-z0-9_.-]+\.yml$")


def uses(workflow: Path) -> list[str]:
    """Every `uses:` value of the workflow, its comment dropped."""
    found = re.findall(r"^\s*(?:-\s+)?uses:\s*(\S+)", workflow.read_text(encoding="utf-8"), re.MULTILINE)
    assert found, f"{workflow} uses no action"
    return found


def unpinned(workflow: Path) -> list[str]:
    return [u for u in uses(workflow) if not PINNED.match(u) and not LOCAL.match(u)]


def recipe_config() -> dict:
    return tomllib.loads((RECIPE / "dist-workspace.toml").read_text(encoding="utf-8"))


def test_the_generated_release_workflow_pins_every_action_by_commit():
    assert unpinned(GENERATED) == []


def test_the_check_flags_a_workflow_generated_without_the_table():
    # fixtures/dist-plan/app sets no github-action-commits, so dist wrote moving tags.
    assert "actions/checkout@v6" in unpinned(REPO / "fixtures" / "dist-plan" / "app" / ".github" / "workflows" / "release.yml")


def test_the_table_pins_every_action_dist_can_emit():
    table = recipe_config()["dist"]["github-action-commits"]
    assert set(table) == set(DIST_ACTIONS)
    for action, value in table.items():
        sha, _, comment = value.partition(" # ")
        assert re.fullmatch(r"[0-9a-f]{40}", sha), action
        assert comment.startswith(DIST_ACTIONS[action] + "."), f"{action} leaves dist's {DIST_ACTIONS[action]} line"


def test_the_docs_show_the_fixture_s_dist_workspace_toml():
    blocks = re.findall(r"```toml\n(.*?)```", DOC.read_text(encoding="utf-8"), re.DOTALL)
    assert (RECIPE / "dist-workspace.toml").read_text(encoding="utf-8") in blocks


def test_the_recipe_has_no_plan_job_and_host_waits_for_the_evidence():
    dist = recipe_config()["dist"]
    assert "plan-jobs" not in dist and dist["local-artifacts-jobs"] == ["./release-evidence"]
    assert dist["pr-run-mode"] == "plan" and dist["dispatch-releases"] is True
    jobs = yaml.safe_load(GENERATED.read_text(encoding="utf-8"))["jobs"]
    # A skipped evidence job passes host's check, so nothing it needs may be fallible but plan, which host requires.
    assert jobs["custom-release-evidence"]["needs"] == ["plan"]
    assert "needs.plan.outputs.publishing == 'true'" in jobs["custom-release-evidence"]["if"]
    assert "custom-release-evidence" in jobs["host"]["needs"]
    assert "needs.plan.result == 'success'" in jobs["host"]["if"]
    assert "needs.custom-release-evidence.result" in jobs["host"]["if"]


@pytest.mark.parametrize("job", ["build-local-artifacts", "build-global-artifacts", "host", "announce"])
def test_no_release_job_runs_the_test_suite(job):
    steps = yaml.safe_load(GENERATED.read_text(encoding="utf-8"))["jobs"][job].get("steps", [])
    assert not any("cargo test" in s.get("run", "") or "nextest" in s.get("run", "") for s in steps)


def doc_workflow(name: str) -> dict:
    """The YAML block that follows the docs' heading for `.github/workflows/<name>`."""
    text = DOC.read_text(encoding="utf-8")
    start = text.index(f"`.github/workflows/{name}`")
    block = re.search(r"```yaml\n(.*?)```", text[start:], re.DOTALL)
    assert block, name
    return yaml.safe_load(block.group(1))


def test_one_publish_job_signs_then_publishes_the_crate_then_creates_the_tag():
    assert recipe_config()["dist"]["publish-jobs"] == ["./release-publish"]
    jobs = doc_workflow("release-publish.yml")["jobs"]
    assert jobs["sign"]["uses"].startswith("sjors-agentic/ci-workflows/.github/workflows/cargo-dist-sign.yml@")
    assert "secrets" not in jobs["sign"]
    assert jobs["crates"]["needs"] == "sign"
    assert jobs["tag"]["uses"].startswith("sjors-agentic/ci-workflows/.github/workflows/cargo-dist-tag.yml@")
    assert jobs["tag"]["needs"] == ["sign", "crates"]
    # A caller job's token caps its called jobs: crates needs id-token, the tag job none.
    perms = recipe_config()["dist"]["github-custom-job-permissions"]["release-publish"]
    assert perms == {"contents": "read", "id-token": "write"}
