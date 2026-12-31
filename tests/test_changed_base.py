"""ciwf.changed_base (actions/changed-files): the base commit of the comparison."""

import os
import subprocess
import sys

import pytest
from ciwf import changed_base
from ciwf.changed_base import EMPTY_TREE, PARENT, SHA, Choice, choose, resolve
from ciwf.gha import CiwfError

ZERO = "0" * 40
NONE = {"input_base": "", "pr_base": "", "merge_group_base": "", "push_before": ""}


@pytest.mark.parametrize(
    ("event", "fields", "expected"),
    [
        ("pull_request", {"pr_base": "aaa"}, Choice(SHA, "aaa")),
        ("merge_group", {"merge_group_base": "bbb"}, Choice(SHA, "bbb")),
        ("push", {"push_before": "ccc"}, Choice(SHA, "ccc")),
        ("push", {"push_before": "ccc", "input_base": "ddd"}, Choice(SHA, "ddd")),
        ("pull_request", {"pr_base": "aaa", "push_before": "ccc"}, Choice(SHA, "aaa")),
        ("push", {"push_before": ZERO}, Choice(EMPTY_TREE)),
        ("push", {"push_before": ZERO, "input_base": "ddd"}, Choice(SHA, "ddd")),
        ("push", {"push_before": ZERO, "input_base": ZERO}, Choice(EMPTY_TREE)),
        ("workflow_dispatch", {}, Choice(PARENT)),
        ("workflow_dispatch", {"push_before": "ccc"}, Choice(PARENT)),
        ("pull_request", {}, Choice(PARENT)),
        ("schedule", {"input_base": "ddd"}, Choice(SHA, "ddd")),
    ],
)
def test_choose(event, fields, expected):
    assert choose(event, **{**NONE, **fields}) == expected


def commits(repo, *files: str) -> list[str]:
    """One commit per file; returns the shas, oldest first."""
    shas = []
    for name in files:
        repo.write(name, name)
        repo.commit(name)
        shas.append(repo.git("rev-parse", "HEAD").strip())
    return shas


def changed(repo, base: str, head: str) -> list[str]:
    return repo.git("diff", "--name-only", f"{base}..{head}").split()


def test_parent_follows_the_selected_head_not_the_checkout_head(git_repo):
    first, second, third, _fourth = commits(git_repo, "a", "b", "c", "d")
    assert resolve(Choice(PARENT), "HEAD").sha == third
    assert resolve(Choice(PARENT), "HEAD^").sha == second
    assert resolve(Choice(PARENT), second).sha == first
    assert changed(git_repo, resolve(Choice(PARENT), "HEAD^").sha, "HEAD^") == ["c"]


def test_empty_tree_lists_every_file_of_a_two_commit_first_push(git_repo):
    git_repo.write("README.md", "r")
    git_repo.commit("readme")
    commits(git_repo, "src/a.py", "README2.md")
    base = resolve(Choice(EMPTY_TREE), "HEAD").sha
    assert changed(git_repo, base, "HEAD") == ["README.md", "README2.md", "src/a.py"]
    assert resolve(Choice(EMPTY_TREE), "HEAD").sha == base


def test_root_commit_compares_with_the_empty_tree(git_repo):
    commits(git_repo, "a")
    assert changed(git_repo, resolve(Choice(PARENT), "HEAD").sha, "HEAD") == ["a"]


def test_explicit_sha_is_returned_as_given(git_repo):
    commits(git_repo, "a")
    assert resolve(Choice(SHA, "abc123"), "HEAD").sha == "abc123"


def test_shallow_checkout_without_the_parent_fails(git_repo, tmp_path_factory):
    commits(git_repo, "a", "b")
    shallow = tmp_path_factory.mktemp("shallow")
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{git_repo.path}", str(shallow)], check=True)
    old = os.getcwd()
    os.chdir(shallow)
    try:
        with pytest.raises(CiwfError, match="shallow"):
            resolve(Choice(PARENT), "HEAD")
    finally:
        os.chdir(old)


def test_unknown_head_fails(git_repo):
    commits(git_repo, "a")
    with pytest.raises(CiwfError, match="not a commit"):
        resolve(Choice(PARENT), "nosuchref")


def main_outputs(tmp_path_factory, monkeypatch, event: str, env: dict[str, str]) -> dict[str, str]:
    for name in ("CIWF_INPUT_BASE", "CIWF_PR_BASE", "CIWF_MERGE_GROUP_BASE", "CIWF_PUSH_BEFORE", "CIWF_HEAD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CIWF_EVENT_NAME", event)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    out = tmp_path_factory.mktemp("out") / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(sys, "argv", ["changed_base"])
    assert changed_base.main() == 0
    return dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())


def test_main_writes_a_real_empty_commit_as_base_sha(git_repo, tmp_path_factory, monkeypatch):
    git_repo.git("commit", "-q", "--no-verify", "--allow-empty", "-m", "empty")
    empty = git_repo.git("rev-parse", "HEAD").strip()
    commits(git_repo, "a")
    outputs = main_outputs(tmp_path_factory, monkeypatch, "push", {"CIWF_PUSH_BEFORE": empty})
    assert outputs["base-sha"] == empty


@pytest.mark.parametrize("given", ["CIWF_PR_BASE", "CIWF_INPUT_BASE"])
def test_main_writes_the_merge_base_as_base_sha_of_a_diverged_pr_head(git_repo, tmp_path_factory, monkeypatch, given):
    """The list of a pull request is `base...head`, so a two-dot diff from `base-sha` must name the same files."""
    (fork,) = commits(git_repo, "a")
    git_repo.git("checkout", "-q", "-b", "pr")
    (head,) = commits(git_repo, "of-the-pr")
    git_repo.git("checkout", "-q", "-b", "target", fork)
    (tip,) = commits(git_repo, "of-the-target")
    env = {"CIWF_PR_BASE": tip, "CIWF_HEAD": head, given: tip}
    outputs = main_outputs(tmp_path_factory, monkeypatch, "pull_request", env)
    assert outputs["sha"] == tip
    assert outputs["base-sha"] == fork
    assert changed(git_repo, outputs["base-sha"], head) == ["of-the-pr"]


@pytest.mark.parametrize(
    ("event", "env", "base"),
    [
        ("pull_request", {"CIWF_PR_BASE": "first"}, "first"),
        ("push", {"CIWF_PUSH_BEFORE": "first"}, "first"),
        ("push", {"CIWF_PUSH_BEFORE": "second", "CIWF_INPUT_BASE": "first"}, "first"),
        ("workflow_dispatch", {}, "second"),
        ("workflow_dispatch", {"CIWF_HEAD": "first"}, None),
        ("push", {"CIWF_PUSH_BEFORE": ZERO}, None),
        ("merge_group", {}, None),
    ],
)
def test_main_writes_base_sha_only_for_a_real_base_commit(git_repo, tmp_path_factory, monkeypatch, event, env, base):
    """`base-sha` names the commit the list is computed against; it is empty when that is the empty tree."""
    shas = dict(zip(("first", "second", "third"), commits(git_repo, "a", "b", "c"), strict=True))
    values = {name: shas.get(value) or value for name, value in env.items()}
    outputs = main_outputs(tmp_path_factory, monkeypatch, event, values)
    assert outputs["base-sha"] == ("" if base is None else shas[base])
    if base is None:
        assert changed(git_repo, outputs["sha"], shas.get(env.get("CIWF_HEAD"), "HEAD"))[0] == "a"
    else:
        assert outputs["sha"] == outputs["base-sha"]


def test_main_requires_a_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(CiwfError, match="checkout"):
        changed_base.main()
