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
ALL_ACTIONS = REPO / "fixtures" / "dist-plan" / "all-actions"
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


def dist_default_actions() -> dict[str, str]:
    """{action: major tag} that dist 0.34.0 uses for an action no table pins. fixtures/dist-plan/all-actions turns on
    every feature whose jobs use an action (homebrew and npm publishing, attestations, build caching, Azure Windows
    signing) and pins none, and self-test-build's dist-plan job checks that dist generates its release.yml."""
    found: dict[str, str] = {}
    for ref in uses(ALL_ACTIONS / ".github" / "workflows" / "release.yml"):
        name, _, tag = ref.partition("@")
        assert re.fullmatch(r"v[0-9]+", tag), ref
        assert found.setdefault(name, tag) == tag, ref
    return found


def test_the_generated_release_workflow_pins_every_action_by_commit():
    assert unpinned(GENERATED) == []


def test_the_all_actions_fixture_pins_nothing():
    config = tomllib.loads((ALL_ACTIONS / "dist-workspace.toml").read_text(encoding="utf-8"))
    assert "github-action-commits" not in config["dist"]


def test_the_table_pins_every_action_dist_can_emit():
    defaults = dist_default_actions()
    table = recipe_config()["dist"]["github-action-commits"]
    assert set(table) == set(defaults)
    for action, value in table.items():
        sha, _, comment = value.partition(" # ")
        assert re.fullmatch(r"[0-9a-f]{40}", sha), action
        assert comment.startswith(defaults[action] + "."), f"{action} leaves dist's {defaults[action]} line"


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


# binstall's pkg-fmt for each of dist's unix-archive values (dist's config reference, `unix-archive`).
PKG_FMT = {".tar.gz": "tgz", ".tar.xz": "txz", ".tar.zstd": "tzstd", ".tar.zst": "tzstd", ".zip": "zip"}


def test_the_binstall_metadata_names_the_archive_the_recipe_publishes():
    archive = recipe_config()["dist"].get("unix-archive")
    assert archive in PKG_FMT, "set unix-archive explicitly: binstall's pkg-fmt must name it"
    blocks = re.findall(r"```toml\n(\[package\.metadata\.binstall\].*?)```", DOC.read_text(encoding="utf-8"), re.DOTALL)
    assert len(blocks) == 1
    assert tomllib.loads(blocks[0])["package"]["metadata"]["binstall"]["pkg-fmt"] == PKG_FMT[archive]


def test_the_setup_empties_the_release_verify_namespace_after_the_ruleset_and_before_any_environment():
    text = DOC.read_text(encoding="utf-8")
    setup = text[text.index("## Repository setup") : text.index("## dist config")]
    ruleset = setup.index("refs/heads/release-verify/v*")
    enumerate_ = setup.index("git/matching-refs/heads/release-verify/")
    stop = setup.index("Stop", enumerate_)
    environment = setup.index("admits `release-verify/v*`")
    assert ruleset < enumerate_ < stop < environment
