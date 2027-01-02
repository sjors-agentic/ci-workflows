"""cargo-dist-dispatch.yml's steps against a fake `gh` and a throwaway git repository: a stable version change
releases only when the pushed commit is the merge commit of exactly one merged release-please PR, and the release
workflow is dispatched on `release-verify/<tag>` created at that commit, never on the moving default branch."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "cargo-dist-dispatch.yml"
SHA = "a" * 40
TAG = "v1.2.3"
PULLS = f"GET repos/o/r/commits/{SHA}/pulls?per_page=100"
CREATE = "POST repos/o/r/git/refs"
REF = f"GET repos/o/r/git/ref/heads/release-verify/{TAG}"
HEAD = "release-please--branches--main"
# Logs "METHOD path" for each call, and the `-f` fields of a call that has them; prints `replies[key]` (a string verbatim, anything else as JSON), or exits 1
# when it is null or missing.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_GH"]
args, method, path, fields = sys.argv[2:], "GET", None, []
while args:
    a = args.pop(0)
    if a == "-X":
        method = args.pop(0)
    elif a in ("-f", "-F"):
        fields.append(args.pop(0))
    elif a == "--jq":
        args.pop(0)
    elif path is None:
        path = a
key = f"{method} {path}"
seen = open(f"{d}/calls").read().splitlines().count(key) if os.path.exists(f"{d}/calls") else 0
open(f"{d}/calls", "a").write(key + "\\n")
if fields:
    open(f"{d}/fields", "a").write(json.dumps([key, fields]) + "\\n")
reply = json.load(open(f"{d}/replies")).get(key)
if isinstance(reply, dict) and "__sequence__" in reply:  # one answer per call, the last one repeated
    reply = reply["__sequence__"][min(seen, len(reply["__sequence__"]) - 1)]
if isinstance(reply, dict) and "__fail__" in reply:  # gh's error line, as gh prints it for an HTTP error
    print(reply["__fail__"], file=sys.stderr)
    sys.exit(1)
if reply is None:
    sys.exit(1)
print(reply if isinstance(reply, str) else json.dumps(reply))
"""


# Logs `sleep N` as a call and returns at once.
FAKE_SLEEP = """#!/usr/bin/env bash
echo "sleep $*" >> "$FAKE_GH/calls"
"""


def job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["dispatch"]


def step(name: str) -> dict:
    return next(s for s in job()["steps"] if s.get("name") == name)


def pull(**changes) -> dict:
    """The merged release PR that the find step accepts, with `changes` applied."""
    repo = {"full_name": "o/r"}
    base = {"number": 41, "merged_at": "2026-12-31T12:00:00Z", "merge_commit_sha": SHA}
    base |= {"base": {"ref": "main", "repo": repo}, "head": {"ref": HEAD, "repo": repo}}
    base |= {"labels": [{"name": "autorelease: pending"}]}
    return base | changes


def execute(tmp_path: Path, name: str, replies: dict, env: dict, cwd: Path | None = None) -> tuple[int, list[str], str, str]:
    """(exit code, the gh calls, the step's outputs, stdout) of step `name`."""
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bin" / "gh").write_text(FAKE_GH, encoding="utf-8")
    (tmp_path / "bin" / "gh").chmod(0o755)
    (tmp_path / "bin" / "sleep").write_text(FAKE_SLEEP, encoding="utf-8")
    (tmp_path / "bin" / "sleep").chmod(0o755)
    (tmp_path / "replies").write_text(json.dumps(replies))
    output = tmp_path / "output"
    output.write_text("")
    values = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_GH": str(tmp_path), "GITHUB_REPOSITORY": "o/r"}
    values |= {"GITHUB_OUTPUT": str(output)} | env
    done = subprocess.run(["bash", "-c", step(name)["run"]], env=values, capture_output=True, text=True, check=False, cwd=cwd)
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], output.read_text(), done.stdout


def find_pr(tmp_path: Path, reply: object, **env: str) -> tuple[int, list[str], str, str]:
    values = {"CIWF_SHA": SHA, "CIWF_BASE": "main", "CIWF_HEAD": HEAD, "CIWF_TAG": TAG} | env
    return execute(tmp_path, "Find the merged release PR of this commit", {PULLS: reply}, values)


def create_branch(tmp_path: Path, replies: dict) -> tuple[int, list[str], str, str]:
    env = {"CIWF_SHA": SHA, "CIWF_TAG": TAG}
    return execute(tmp_path, "Create the release-verify branch at the merge commit", replies, env)


def test_the_release_runs_on_its_release_verify_branch_not_the_default_branch():
    dispatch = step("Dispatch the release workflow on the branch")
    assert dispatch["env"]["BRANCH"] == "${{ steps.branch.outputs.branch }}"
    assert '--ref "$BRANCH"' in dispatch["run"] and "GITHUB_REF_NAME" not in dispatch["run"]
    assert job()["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "write"}
    assert job()["environment"] == "${{ inputs.environment }}"
    token = next(s for s in job()["steps"] if s.get("id") == "token")
    assert {k for k in token["with"] if k.startswith("permission-")} == {"permission-contents"}
    assert token["if"] == "${{ steps.pr.outputs.number != '' }}"


def test_one_merged_release_pr_with_the_pushed_commit_authorizes_the_release(tmp_path):
    other = pull(number=40, merge_commit_sha="b" * 40)  # an earlier PR the commit also belongs to
    assert find_pr(tmp_path, [other, pull()])[:3] == (0, [PULLS], "number=41\n")


def test_a_custom_release_branch(tmp_path):
    head = f"{HEAD}--components--cli"
    reply = [pull(head={"ref": head, "repo": {"full_name": "o/r"}})]
    assert find_pr(tmp_path, reply, CIWF_HEAD=head)[:3] == (0, [PULLS], "number=41\n")


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param([pull(merged_at=None)], id="open-pr"),
        pytest.param([pull(merge_commit_sha="b" * 40)], id="merge-commit-is-another"),
        pytest.param([pull(head={"ref": "feature", "repo": {"full_name": "o/r"}})], id="not-the-release-branch"),
        pytest.param([pull(head={"ref": HEAD, "repo": {"full_name": "fork/r"}})], id="fork-head"),
        pytest.param([pull(head={"ref": HEAD, "repo": None})], id="deleted-head-repo"),
        pytest.param([pull(base={"ref": "next", "repo": {"full_name": "o/r"}})], id="other-base"),
        pytest.param([pull(base={"ref": "main", "repo": {"full_name": "other/r"}})], id="other-base-repo"),
        pytest.param([pull(labels=[{"name": "autorelease: tagged"}])], id="already-tagged"),
        pytest.param([pull(labels=[])], id="no-label"),
        pytest.param([pull(), pull(number=42)], id="two-release-prs"),
        pytest.param(None, id="api-error"),
        pytest.param("", id="empty-answer"),
        pytest.param("not json", id="not-json"),
        pytest.param({}, id="an-object"),
        pytest.param("[]\n[]", id="two-answers"),
    ],
)
def test_anything_but_one_merged_release_pr_dispatches_nothing(tmp_path, reply):
    code, calls, output, stdout = find_pr(tmp_path, reply)
    assert (code, calls, output) == (1, [PULLS], "")
    assert f"{TAG} is not released" in stdout


def test_a_commit_without_a_pull_request_yet_is_asked_again_and_then_released(tmp_path):
    code, calls, output, _ = find_pr(tmp_path, {"__sequence__": [[], [], [pull()]]})
    assert (code, output) == (0, "number=41\n")
    assert calls == [PULLS, "sleep 5", PULLS, "sleep 5", PULLS]


def test_a_commit_that_never_gets_a_pull_request_dispatches_nothing_after_five_asks(tmp_path):
    # A manual version edit on the default branch has no release PR at all.
    code, calls, output, stdout = find_pr(tmp_path, [])
    assert (code, output) == (1, "")
    assert calls == [PULLS, "sleep 5"] * 4 + [PULLS]
    assert f"{TAG} is not released" in stdout


def test_only_an_empty_answer_is_asked_again(tmp_path):
    code, calls, _, _ = find_pr(tmp_path, {"__sequence__": [[pull(labels=[])], [pull()]]})
    assert (code, calls) == (1, [PULLS])
    code, calls, _, _ = find_pr(tmp_path / "b", {"__sequence__": [None, [pull()]]})
    assert (code, calls) == (1, [PULLS])


def test_a_short_sha_fails_before_any_lookup(tmp_path):
    assert find_pr(tmp_path, [pull()], CIWF_SHA="main")[:2] == (1, [])


def test_the_branch_is_created_at_the_merge_commit(tmp_path):
    code, calls, output, _ = create_branch(tmp_path, {CREATE: {"ref": f"refs/heads/release-verify/{TAG}"}})
    assert (code, calls, output) == (0, [CREATE], f"branch=release-verify/{TAG}\n")


def test_a_branch_left_at_the_same_commit_is_reused(tmp_path):
    ref = {"ref": f"refs/heads/release-verify/{TAG}", "object": {"type": "commit", "sha": SHA}}
    assert create_branch(tmp_path, {REF: ref})[:3] == (0, [CREATE, REF], f"branch=release-verify/{TAG}\n")


@pytest.mark.parametrize(
    "ref",
    [
        pytest.param(
            {"ref": f"refs/heads/release-verify/{TAG}", "object": {"type": "commit", "sha": "b" * 40}}, id="other-commit"
        ),
        pytest.param({"ref": f"refs/heads/release-verify/{TAG}-x", "object": {"type": "commit", "sha": SHA}}, id="other-ref"),
        pytest.param({"ref": f"refs/heads/release-verify/{TAG}", "object": {"type": "tag", "sha": SHA}}, id="not-a-commit"),
        pytest.param("not json", id="malformed"),
        pytest.param(None, id="absent-and-not-creatable"),
    ],
)
def test_a_branch_that_cannot_be_created_at_the_merge_commit_stops_the_release(tmp_path, ref):
    code, calls, output, stdout = create_branch(tmp_path, {REF: ref})
    assert (code, calls, output) == (1, [CREATE, REF], "")
    assert "::error::" in stdout


def compare_versions(tmp_path: Path, git_repo, before: str) -> tuple[int, dict[str, str], str]:
    """(exit code, the step's outputs, stdout) of the version step for a push from `before` to the repository's HEAD."""
    name = next(s for s in job()["steps"] if s.get("id") == "version")["name"]
    env = {"MANIFEST": ".release-please-manifest.json", "PACKAGE": ".", "PREFIX": "v", "BEFORE": before}
    code, _, output, stdout = execute(tmp_path / "gh", name, {}, env, cwd=git_repo.path)
    return code, dict(line.split("=", 1) for line in output.splitlines()), stdout


def commit_version(git_repo, version: str | None) -> str:
    """Commit the manifest at `version` (None leaves it absent or as it is) and return the commit's SHA."""
    if version is not None:
        git_repo.write(".release-please-manifest.json", json.dumps({".": version}))
    git_repo.write("README.md", git_repo.git("rev-list", "--all", "--count"))
    git_repo.commit()
    return git_repo.git("rev-parse", "HEAD").strip()


def push(git_repo, before: str | None, *versions: str) -> tuple[str, list[str]]:
    """A commit with the manifest at `before`, then one commit per pushed version: (the SHA before the push, the pushed SHAs)."""
    return commit_version(git_repo, before), [commit_version(git_repo, v) for v in versions]


@pytest.mark.parametrize(
    ("old", "new", "tag"),
    [("1.2.2", "1.2.3", TAG), ("1.2.3", "1.2.3", ""), ("1.2.2", "1.2.3-rc.1", ""), (None, "0.1.0", "v0.1.0")],
)
def test_only_a_move_to_a_stable_version_names_a_tag(tmp_path, git_repo, old, new, tag):
    before, [sha] = push(git_repo, old, new)
    code, output, _ = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (0, {"tag": tag, "sha": sha} if tag else {})


@pytest.mark.parametrize(
    ("versions", "bump"),
    [
        pytest.param(["1.2.2", "1.2.2", "1.2.3"], 2, id="at-the-tip"),
        pytest.param(["1.2.2", "1.2.3", "1.2.3"], 1, id="in-the-middle"),
        pytest.param(["1.2.3", "1.2.3", "1.2.3"], 0, id="first-of-the-push"),
    ],
)
def test_the_commit_of_the_push_that_moves_the_version_is_released(tmp_path, git_repo, versions, bump):
    before, shas = push(git_repo, "1.2.2", *versions)
    code, output, _ = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (0, {"tag": TAG, "sha": shas[bump]})


@pytest.mark.parametrize("versions", [["1.2.2", "1.2.2", "1.2.2"], ["1.2.2", "1.2.3-rc.1", "1.2.3-rc.1"]])
def test_a_push_without_a_move_to_a_stable_version_releases_nothing(tmp_path, git_repo, versions):
    before, _ = push(git_repo, "1.2.2", *versions)
    code, output, stdout = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (0, {})
    assert "nothing to release" in stdout


@pytest.mark.parametrize(
    "versions",
    [pytest.param(["1.2.3", "1.2.3", "1.2.4"], id="two-releases"), pytest.param(["1.2.3", "1.2.2"], id="bump-and-revert")],
)
def test_two_version_changes_in_one_push_fail_and_name_both(tmp_path, git_repo, versions):
    before, shas = push(git_repo, "1.2.2", *versions)
    code, output, stdout = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (1, {})
    assert "::error::" in stdout
    assert shas[0] in stdout and shas[-1] in stdout


def test_a_push_that_ends_without_the_package_key_fails(tmp_path, git_repo):
    before = commit_version(git_repo, "1.2.2")
    git_repo.write(".release-please-manifest.json", "{}")
    git_repo.commit()
    code, output, stdout = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (1, {})
    assert "has no key ." in stdout


def test_a_merged_branch_counts_as_the_one_change_of_its_merge_commit(tmp_path, git_repo):
    before = commit_version(git_repo, "1.2.2")
    git_repo.git("checkout", "-q", "-b", "side")
    commit_version(git_repo, "1.2.3")
    git_repo.git("checkout", "-q", "main")
    git_repo.git("merge", "-q", "--no-ff", "--no-verify", "-m", "merge", "side")
    merge = git_repo.git("rev-parse", "HEAD").strip()
    commit_version(git_repo, None)
    code, output, _ = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (0, {"tag": TAG, "sha": merge})


@pytest.mark.parametrize("before", [pytest.param("0" * 40, id="new-branch"), pytest.param("b" * 40, id="unavailable")])
def test_without_the_commit_before_the_push_the_tip_is_compared_with_its_parent(tmp_path, git_repo, before):
    _, shas = push(git_repo, "1.2.2", "1.2.2", "1.2.3")
    code, output, stdout = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (0, {"tag": TAG, "sha": shas[-1]})
    assert "with its parent only" in stdout


def test_a_commit_before_a_forced_push_is_not_walked_from(tmp_path, git_repo):
    commit_version(git_repo, "1.2.2")
    git_repo.git("checkout", "-q", "-b", "replaced")
    replaced = commit_version(git_repo, None)
    git_repo.git("checkout", "-q", "main")
    commit_version(git_repo, "1.2.3")
    commit_version(git_repo, None)
    code, output, stdout = compare_versions(tmp_path, git_repo, replaced)
    assert (code, output) == (0, {})
    assert "with its parent only" in stdout


def test_the_release_pr_and_the_branch_are_those_of_the_bump_commit_not_of_the_tip(tmp_path, git_repo):
    before, [bump, tip] = push(git_repo, "1.2.2", "1.2.3", "1.2.3")
    _, output, _ = compare_versions(tmp_path, git_repo, before)
    context = {"${{ github.sha }}": tip, "${{ steps.version.outputs.sha }}": output.get("sha", "")}

    def sha_of(name: str) -> str:
        return context[step(name)["env"]["CIWF_SHA"]]

    find = "Find the merged release PR of this commit"
    env = {"CIWF_SHA": sha_of(find), "CIWF_BASE": "main", "CIWF_HEAD": HEAD, "CIWF_TAG": TAG}
    pulls = f"GET repos/o/r/commits/{bump}/pulls?per_page=100"
    code, calls, found, _ = execute(tmp_path / "pr", find, {pulls: [pull(merge_commit_sha=bump)]}, env)
    assert (code, calls, found) == (0, [pulls], "number=41\n")

    create = "Create the release-verify branch at the merge commit"
    ref = {"ref": f"refs/heads/release-verify/{TAG}", "object": {"type": "commit", "sha": bump}}
    code, _, made, _ = execute(tmp_path / "branch", create, {REF: ref}, {"CIWF_SHA": sha_of(create), "CIWF_TAG": TAG})
    assert (code, made) == (0, f"branch=release-verify/{TAG}\n")


def test_the_create_request_names_the_release_verify_branch_and_the_bump_commit(tmp_path, git_repo):
    before, [bump, tip] = push(git_repo, "1.2.2", "1.2.3", "1.2.3")
    _, output, _ = compare_versions(tmp_path, git_repo, before)
    assert output["sha"] == bump
    env = {"CIWF_SHA": output["sha"], "CIWF_TAG": output["tag"], "GITHUB_SHA": tip}  # the runner's GITHUB_SHA is the tip
    create = "Create the release-verify branch at the merge commit"
    reply = {CREATE: {"ref": f"refs/heads/release-verify/{TAG}"}}
    code, calls, made, _ = execute(tmp_path / "branch", create, reply, env)
    assert (code, calls, made) == (0, [CREATE], f"branch=release-verify/{TAG}\n")
    sent = [json.loads(line) for line in (tmp_path / "branch" / "fields").read_text().splitlines()]
    assert sent == [[CREATE, [f"ref=refs/heads/release-verify/{TAG}", f"sha={bump}"]]]


def test_a_first_release_that_is_reverted_in_the_same_push_names_both_commits(tmp_path, git_repo):
    before, [added] = push(git_repo, None, "1.2.3")
    git_repo.write(".release-please-manifest.json", "{}")
    git_repo.commit()
    removed = git_repo.git("rev-parse", "HEAD").strip()
    code, output, stdout = compare_versions(tmp_path, git_repo, before)
    assert (code, output) == (1, {})
    assert f"{added} (nothing to 1.2.3)" in stdout and f"{removed} (1.2.3 to nothing)" in stdout
