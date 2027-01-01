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
GUARD = "Require ruleset pins or the opt-out"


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
    values |= {"GITHUB_OUTPUT": str(output), "GITHUB_SHA": SHA} | job().get("env", {}) | env
    done = subprocess.run(["bash", "-c", step(name)["run"]], env=values, capture_output=True, text=True, check=False)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], output.read_text(), done.stdout


def bind(tmp_path: Path, **env: str) -> tuple[int, list[str], str, str]:
    values = {"CIWF_EVENT": "workflow_dispatch", "CIWF_DISPATCH_TAG": TAG, "CIWF_PLAN": PLAN}
    values |= {"GITHUB_REF": f"refs/heads/release-verify/{TAG}"}
    return execute(tmp_path, "Bind the tag to the run", {}, values | env)


def create(tmp_path: Path, replies: dict) -> tuple[int, list[str], str, str]:
    return execute(tmp_path, "Create the tag at the release commit", replies, {"CIWF_TAG": TAG})


def test_one_app_token_checks_the_rulesets_and_then_creates_the_tag():
    assert job()["permissions"] == {}
    assert job()["environment"] == "${{ inputs.environment }}"
    tokens = [s for s in job()["steps"] if s.get("uses", "").startswith("actions/create-github-app-token@")]
    assert [s["name"] for s in tokens] == ["Mint the release App token"]
    token = tokens[0]["with"]
    # Metadata: read, which every installation token holds, reads the rulesets; Contents: write creates the tag.
    assert {k: v for k, v in token.items() if k.startswith("permission-")} == {"permission-contents": "write"}
    assert token["repositories"] == "${{ github.event.repository.name }}"
    for name in ("Require an immutable release tag", "Create the tag at the release commit"):
        assert step(name)["env"]["GH_TOKEN"] == "${{ steps.token.outputs.token }}"
    names = [s.get("name") for s in job()["steps"]]
    order = [GUARD, "Bind the tag to the run", "Mint the release App token", "Require an immutable release tag"]
    order.append("Create the tag at the release commit")
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)


def require_pins(tmp_path: Path, pins_path: str, allow_unpinned: str) -> tuple[int, list[str], str, str]:
    return execute(tmp_path, GUARD, {}, {"CIWF_PINS": pins_path, "CIWF_ALLOW_UNPINNED": allow_unpinned})


def test_the_caller_must_opt_out_of_pins_and_the_guard_reads_both_inputs():
    triggers = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]  # YAML 1.1 reads the key `on` as true
    inputs = triggers["workflow_call"]["inputs"]
    assert (inputs["allow-unpinned"]["type"], inputs["allow-unpinned"]["default"]) == ("boolean", False)
    guard = step(GUARD)
    assert guard["env"]["CIWF_PINS"] == "${{ inputs.ruleset-pins }}"
    assert guard["env"]["CIWF_ALLOW_UNPINNED"] == "${{ inputs.allow-unpinned }}"
    assert "if" not in guard and "continue-on-error" not in guard


@pytest.mark.parametrize("allow_unpinned", ["false", "False", ""])  # only the exact "true" opts out
def test_no_pins_without_the_opt_out_fails_before_any_token_and_names_both_fixes(tmp_path, allow_unpinned):
    code, calls, _, stdout = require_pins(tmp_path, "", allow_unpinned)
    assert (code, calls) == (1, []) and "::error::" in stdout
    assert "setup step 7 of docs/cargo-dist.md and pass ruleset-pins" in stdout
    assert "set allow-unpinned: true" in stdout


def test_pins_with_the_opt_out_is_a_caller_error(tmp_path):
    code, calls, _, stdout = require_pins(tmp_path, ".github/release-tag-rulesets.json", "true")
    assert (code, calls) == (1, []) and "::error::" in stdout


def test_pins_alone_or_the_opt_out_alone_pass_the_guard(tmp_path):
    assert require_pins(tmp_path / "pinned", ".github/release-tag-rulesets.json", "false")[:2] == (0, [])
    assert require_pins(tmp_path / "unpinned", "", "true")[:2] == (0, [])


LIST = "GET repos/o/r/rulesets?targets=tag&per_page=100"
PINS_PATH = ".github/release-tag-rulesets.json"
PINS = f"GET repos/o/r/contents/{PINS_PATH}?ref={SHA}"
UPDATED = "2026-11-19T16:02:31.669Z"


def ruleset(rid: int = 7, **changes) -> dict:
    """The immutable ruleset the docs set up, as the release App's token reads it: GitHub shows bypass_actors only
    to a caller that can edit the ruleset, so it is absent. `changes` are applied."""
    base = {
        "id": rid,
        "target": "tag",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
        "rules": [{"type": "update"}, {"type": "deletion"}, {"type": "non_fast_forward"}],
        "current_user_can_bypass": "never",
        "updated_at": UPDATED,
    }
    return base | changes


CREATION = ruleset(8, rules=[{"type": "creation"}], current_user_can_bypass="always")


def pins(*rulesets: dict, repo: str = "o/r") -> dict:
    return {"repo": repo, "rulesets": {str(r["id"]): {"name": "x", "updated_at": r["updated_at"]} for r in rulesets}}


def protect(
    tmp_path: Path, *rulesets: dict, listed: object = None, pinned: object = None, pins_path: str = ""
) -> tuple[int, list[str], str, str]:
    replies = {LIST: listed if listed is not None else [{"id": r["id"]} for r in rulesets]}
    replies |= {f"GET repos/o/r/rulesets/{r['id']}": r for r in rulesets}
    if pinned is not None:
        replies[f"GET repos/o/r/contents/{pins_path}?ref={SHA}"] = pinned
    return execute(tmp_path, "Require an immutable release tag", replies, {"CIWF_TAG": TAG, "CIWF_PINS": pins_path})


def test_an_active_immutable_ruleset_the_app_cannot_bypass_lets_the_tag_be_created(tmp_path):
    code, calls, _, stdout = protect(tmp_path, CREATION, ruleset())
    assert (code, calls) == (0, [LIST, "GET repos/o/r/rulesets/8", "GET repos/o/r/rulesets/7"])
    assert "::warning::" in stdout and "no pin file" in stdout  # without pins it says what the check does not prove


def test_update_and_deletion_may_come_from_two_rulesets(tmp_path):
    first = ruleset(7, rules=[{"type": "update"}])
    second = ruleset(9, rules=[{"type": "deletion"}], conditions={"ref_name": {"include": ["~ALL"], "exclude": []}})
    assert protect(tmp_path, first, second)[0] == 0


@pytest.mark.parametrize(
    "rulesets",
    [
        pytest.param([], id="no-ruleset"),
        pytest.param([CREATION], id="creation-only"),
        pytest.param([ruleset(current_user_can_bypass="always")], id="the-app-may-bypass"),
        pytest.param([ruleset(current_user_can_bypass="exempt")], id="the-app-is-exempt"),
        pytest.param([ruleset(current_user_can_bypass="pull_requests_only")], id="the-app-may-bypass-by-pr"),
        pytest.param([{k: v for k, v in ruleset().items() if k != "current_user_can_bypass"}], id="bypass-unknown"),
        pytest.param(
            [ruleset(bypass_actors=[{"actor_id": 42, "actor_type": "Integration", "bypass_mode": "always"}])],
            id="a-visible-bypass-actor",
        ),
        pytest.param([ruleset(rules=[{"type": "deletion"}, {"type": "non_fast_forward"}])], id="update-not-forbidden"),
        pytest.param([ruleset(rules=[{"type": "update"}])], id="deletion-not-forbidden"),
        pytest.param([ruleset(enforcement="evaluate")], id="evaluate-only"),
        pytest.param([ruleset(enforcement="disabled")], id="disabled"),
        pytest.param([ruleset(target="branch")], id="a-branch-ruleset"),
        pytest.param([ruleset(conditions={"ref_name": {"include": ["refs/tags/rc/*"], "exclude": []}})], id="other-tags"),
        pytest.param(
            [ruleset(conditions={"ref_name": {"include": ["refs/tags/v*"], "exclude": ["refs/tags/v1*"]}})],
            id="an-exclude",
        ),
        pytest.param(
            [ruleset(conditions={"ref_name": {"include": ["refs/tags/v[0-9]*"], "exclude": []}})],
            id="a-pattern-not-surely-covering",
        ),
    ],
)
def test_a_tag_that_could_move_or_vanish_is_not_created(tmp_path, rulesets):
    code, calls, _, stdout = protect(tmp_path, *rulesets)
    assert code == 1 and "::error::" in stdout
    assert not any(c.startswith("POST") for c in calls)


def test_pinned_rulesets_let_the_tag_be_created(tmp_path):
    code, calls, _, stdout = protect(tmp_path, ruleset(), pinned=pins(ruleset()), pins_path=PINS_PATH)
    assert (code, calls) == (0, [PINS, LIST, "GET repos/o/r/rulesets/7"])
    assert "no pin file" not in stdout


def test_a_pin_matches_the_same_instant_in_another_offset(tmp_path):
    pinned = pins(ruleset(updated_at="2026-11-19T20:02:31.669+04:00"))
    assert protect(tmp_path, ruleset(), pinned=pinned, pins_path=PINS_PATH)[0] == 0


@pytest.mark.parametrize(
    ("rulesets", "pinned"),
    [
        pytest.param([ruleset()], pins(ruleset(9)), id="not-pinned"),
        pytest.param([ruleset()], pins(ruleset(updated_at="2026-11-19T16:02:32.669Z")), id="changed-since-pinned"),
        pytest.param([ruleset()], pins(ruleset(updated_at="2026-11-19T16:02:31.670Z")), id="changed-within-a-second"),
        pytest.param([ruleset(updated_at=None)], pins(ruleset()), id="no-updated-at"),
        pytest.param([ruleset()], pins(ruleset(), repo="other/r"), id="pins-of-another-repo"),
        pytest.param([ruleset()], "not json", id="pins-not-json"),
        pytest.param([ruleset()], None, id="pins-unreadable"),
    ],
)
def test_a_ruleset_that_differs_from_its_pin_is_not_trusted(tmp_path, rulesets, pinned):
    replies_pinned = pinned if pinned is not None else {"__fail__": "gh: Not Found (HTTP 404)"}
    code, _, _, stdout = protect(tmp_path, *rulesets, pinned=replies_pinned, pins_path=PINS_PATH)
    assert code == 1 and "::error::" in stdout


@pytest.mark.parametrize("path", ["/etc/passwd.json", "../x.json", ".github/pins.yml", "a b.json"])
def test_a_pin_path_outside_the_repository_fails_before_any_lookup(tmp_path, path):
    code, calls, _, _ = protect(tmp_path, ruleset(), pinned=pins(ruleset()), pins_path=path)
    assert (code, calls) == (1, [])


@pytest.mark.parametrize(
    "listed",
    [
        pytest.param("not json", id="not-json"),
        pytest.param({"id": 7}, id="an-object"),
        pytest.param([{"id": "7"}], id="id-a-string"),
        pytest.param([{"id": 7}] * 100, id="a-full-page"),
    ],
)
def test_an_unreadable_ruleset_list_fails(tmp_path, listed):
    code, _, _, stdout = protect(tmp_path, ruleset(), listed=listed)
    assert code == 1 and "::error::" in stdout


def test_an_unreadable_ruleset_fails(tmp_path):
    env = {"CIWF_TAG": TAG, "CIWF_PINS": ""}
    replies = {LIST: [{"id": 7}], "GET repos/o/r/rulesets/7": "not json"}
    code, _, _, stdout = execute(tmp_path, "Require an immutable release tag", replies, env)
    assert code == 1 and "::error::" in stdout
    code, _, _, stdout = execute(tmp_path / "b", "Require an immutable release tag", {LIST: [{"id": 7}]}, env)
    assert code == 1 and "::error::" in stdout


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


@pytest.mark.parametrize(
    "pinned",
    [
        pytest.param({"repo": "o/r", "rulesets": {}}, id="no-pin"),
        pytest.param({"repo": "o/r", "rulesets": {"7": {"updated_at": "yesterday"}}}, id="pin-not-a-time"),
    ],
)
def test_a_pin_file_that_pins_nothing_usable_fails_before_the_rulesets_are_read(tmp_path, pinned):
    code, calls, _, stdout = protect(tmp_path, ruleset(), pinned=pinned, pins_path=PINS_PATH)
    assert (code, calls) == (1, [PINS])
    assert f"::error::{PINS_PATH} pins no ruleset of o/r" in stdout
