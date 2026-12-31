"""The cargo-dist recipe of docs/cargo-dist.md, kept as fixtures/dist-plan/recipe: the docs' dist-workspace.toml is
the fixture's, the fixture's committed release.yml is what dist 0.34.0 generates from it (self-test-build's
dist-plan job runs `dist generate --check` on it), and that file uses no action by a moving tag."""

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from test_cargo_dist_dispatch import FAKE_GH
from test_cargo_dist_tag import protect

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


APP_TOKEN = "actions/create-github-app-token@"


def app_tokens() -> list[tuple[str, dict]]:
    """Every create-github-app-token step of the cargo-dist workflows and of the docs' YAML blocks."""
    found = []
    texts = {p.name: p.read_text(encoding="utf-8") for p in (REPO / ".github" / "workflows").glob("cargo-dist-*.yml")}
    for i, block in enumerate(re.findall(r"```yaml\n(.*?)```", DOC.read_text(encoding="utf-8"), re.DOTALL)):
        texts[f"docs block {i}"] = block
    for name, text in texts.items():
        doc = yaml.safe_load(text)
        jobs = doc.get("jobs", {}) if isinstance(doc, dict) else {}
        for job in jobs.values():
            for s in job.get("steps", []) if isinstance(job, dict) else []:
                if s.get("uses", "").startswith(APP_TOKEN):
                    found.append((name, s["with"]))
    return found


def test_every_app_token_covers_this_repository_only():
    tokens = app_tokens()
    assert len(tokens) >= 3  # dispatch, the tag job, the docs' cleanup
    for name, with_ in tokens:
        assert with_.get("repositories") == "${{ github.event.repository.name }}", name


def test_the_tagged_job_can_read_the_commit_s_pull_requests():
    jobs = doc_workflow("release-after.yml")["jobs"]
    assert jobs["tagged"]["permissions"] == {"contents": "read", "pull-requests": "write"}


SHA = "a" * 40
TAG = "v1.2.3"
BRANCH = f"release-verify/{TAG}"
MATCHING = f"GET repos/o/r/git/matching-refs/heads/{BRANCH}"
DELETE = f"DELETE repos/o/r/git/refs/heads/{BRANCH}"


def cleanup(tmp_path: Path, replies: dict, **env: str) -> tuple[int, list[str], str]:
    """(exit code, the gh calls, stdout) of the docs' cleanup step, run against a fake gh."""
    script = doc_workflow("release-after.yml")["jobs"]["cleanup"]["steps"][-1]
    (tmp_path / "bin").mkdir(parents=True)
    (tmp_path / "bin" / "gh").write_text(FAKE_GH, encoding="utf-8")
    (tmp_path / "bin" / "gh").chmod(0o755)
    (tmp_path / "replies").write_text(json.dumps(replies))
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"PLAN": json.dumps({"announcement_tag": TAG}), "RELEASE_REF": f"refs/heads/{BRANCH}", "RELEASE_SHA": SHA}
    done = subprocess.run(["bash", "-c", script["run"]], env=values | env, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], done.stdout


def at(sha: str) -> list[dict]:
    return [{"ref": f"refs/heads/{BRANCH}", "object": {"sha": sha}}]


def test_the_cleanup_deletes_the_tag_s_branch_at_the_released_commit(tmp_path):
    assert cleanup(tmp_path, {MATCHING: at(SHA), DELETE: ""})[:2] == (0, [MATCHING, DELETE])


@pytest.mark.parametrize(
    "replies",
    [
        pytest.param({MATCHING: []}, id="already-deleted"),
        pytest.param({MATCHING: [{"ref": f"refs/heads/{BRANCH}.1", "object": {"sha": SHA}}]}, id="only-a-longer-name"),
        pytest.param({MATCHING: at(SHA), DELETE: {"__fail__": "gh: Not Found (HTTP 404)"}}, id="gone-before-the-delete"),
        pytest.param({MATCHING: at(SHA), DELETE: {"__fail__": "gh: Reference does not exist (HTTP 422)"}}, id="delete-says-422"),
    ],
)
def test_a_branch_already_gone_counts_as_deleted(tmp_path, replies):
    assert cleanup(tmp_path, replies)[0] == 0


@pytest.mark.parametrize(
    ("replies", "env"),
    [
        pytest.param({MATCHING: at("b" * 40), DELETE: ""}, {}, id="branch-moved"),
        pytest.param({MATCHING: at(SHA), DELETE: ""}, {"RELEASE_REF": "refs/heads/main"}, id="run-not-on-the-branch"),
        pytest.param(
            {MATCHING: at(SHA), DELETE: ""},
            {"PLAN": json.dumps({"announcement_tag": "v1.2.4"})},
            id="plan-names-another-tag",
        ),
        pytest.param({MATCHING: at(SHA), DELETE: ""}, {"PLAN": "not json"}, id="plan-malformed"),
        pytest.param({DELETE: ""}, {}, id="read-error"),
        pytest.param({MATCHING: at(SHA), DELETE: {"__fail__": "gh: Forbidden (HTTP 403)"}}, {}, id="delete-forbidden"),
    ],
)
def test_anything_but_the_released_branch_is_left_and_fails(tmp_path, replies, env):
    code, calls, stdout = cleanup(tmp_path, replies, **env)
    assert code == 1 and "::error::" in stdout
    if replies.get(DELETE) == "":
        assert DELETE not in calls


def docs_rulesets() -> list[dict]:
    """The docs' setup ruleset JSON blocks, with the App id 42."""
    blocks = re.findall(r"```json\n(.*?)```", DOC.read_text(encoding="utf-8"), re.DOTALL)
    return [json.loads(b.replace("APP_ID", "42")) for b in blocks if '"target"' in b]


def test_the_docs_split_the_tag_ruleset_into_app_creation_and_immutable_without_a_bypass():
    tags = [r for r in docs_rulesets() if r["target"] == "tag"]
    creation = [r for r in tags if [x["type"] for x in r["rules"]] == ["creation"]]
    immutable = [r for r in tags if {x["type"] for x in r["rules"]} == {"update", "deletion", "non_fast_forward"}]
    assert (len(tags), len(creation), len(immutable)) == (2, 1, 1)
    assert creation[0]["bypass_actors"] == [{"actor_id": 42, "actor_type": "Integration", "bypass_mode": "always"}]
    assert immutable[0]["bypass_actors"] == []


def test_the_tag_job_accepts_the_docs_immutable_ruleset_and_not_the_creation_one_alone(tmp_path):
    # As the release App reads them: no bypass_actors, and GitHub's own verdict on whether the App may bypass.
    as_read = [
        {k: v for k, v in r.items() if k != "bypass_actors"} | {"id": i, "current_user_can_bypass": "never"}
        for i, r in enumerate(docs_rulesets(), 1)
    ]
    tags = [r for r in as_read if r["target"] == "tag"]
    creation = next(r for r in tags if r["rules"] == [{"type": "creation"}]) | {"current_user_can_bypass": "always"}
    immutable = next(r for r in tags if r is not creation and r["rules"] != [{"type": "creation"}])
    assert protect(tmp_path / "a", creation, immutable)[0] == 0
    assert protect(tmp_path / "b", creation)[0] == 1


def test_the_dispatch_runs_in_its_own_push_workflow_without_a_concurrency_group():
    workflow = doc_workflow("release-dispatch.yml")
    assert workflow[True] == {"push": {"branches": ["main"]}}
    assert "concurrency" not in workflow
    assert all("concurrency" not in job for job in workflow["jobs"].values())
    assert workflow["jobs"]["dispatch"]["uses"].startswith(
        "sjors-agentic/ci-workflows/.github/workflows/cargo-dist-dispatch.yml@"
    )


def test_the_evidence_docs_name_the_default_the_opt_in_and_what_is_proved():
    for doc in (DOC, REPO / "docs" / "cargo-dist-evidence.md"):
        text = " ".join(doc.read_text(encoding="utf-8").split())
        assert "first attempt" in text, doc.name
        assert "events: merge_group workflow_dispatch" in text, doc.name
        assert "not the shipped bytes" in text, doc.name


def test_the_recipe_s_tag_job_checks_the_rulesets_against_the_committed_pins():
    tag = doc_workflow("release-publish.yml")["jobs"]["tag"]
    assert tag["with"]["ruleset-pins"] == ".github/release-tag-rulesets.json"
