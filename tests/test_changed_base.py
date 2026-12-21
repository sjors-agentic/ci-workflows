"""ciwf.changed_base (actions/changed-files): the base commit of the comparison."""

import os
import subprocess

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
    assert resolve(Choice(PARENT), "HEAD") == third
    assert resolve(Choice(PARENT), "HEAD^") == second
    assert resolve(Choice(PARENT), second) == first
    assert changed(git_repo, resolve(Choice(PARENT), "HEAD^"), "HEAD^") == ["c"]


def test_empty_tree_lists_every_file_of_a_two_commit_first_push(git_repo):
    git_repo.write("README.md", "r")
    git_repo.commit("readme")
    commits(git_repo, "src/a.py", "README2.md")
    base = resolve(Choice(EMPTY_TREE), "HEAD")
    assert changed(git_repo, base, "HEAD") == ["README.md", "README2.md", "src/a.py"]
    assert resolve(Choice(EMPTY_TREE), "HEAD") == base


def test_root_commit_compares_with_the_empty_tree(git_repo):
    commits(git_repo, "a")
    assert changed(git_repo, resolve(Choice(PARENT), "HEAD"), "HEAD") == ["a"]


def test_explicit_sha_is_returned_as_given(git_repo):
    commits(git_repo, "a")
    assert resolve(Choice(SHA, "abc123"), "HEAD") == "abc123"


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


def test_main_requires_a_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    with pytest.raises(CiwfError, match="checkout"):
        changed_base.main()
