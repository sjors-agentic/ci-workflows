"""actions/changed-files: the commit the tool compares the head with (actions/changed-files/README.md).

`python -m ciwf.changed_base` reads the event and the inputs from CIWF_* variables and writes `sha`.
The base is, in order:

1. the `base-sha` input;
2. the event's base: the pull request's base commit, the merge group's `base_sha`, or a push's `before`;
3. for a push that created its branch (`before` is all zeros): the empty tree, so every file of the
   head counts as changed. The pushed commits have no known parent, and the tip's parent would drop
   the changes of every earlier commit in the push;
4. otherwise the parent of the head commit that the action compares. The tool alone would take
   the parent of the checkout's HEAD, which is another commit when `head-sha` is set.

A head without a parent compares with the empty tree, unless the checkout is shallow: then the
parent may exist but is missing, and the action fails.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass

from ciwf import gha
from ciwf.gha import CiwfError

SHA = "sha"  # a commit to compare with
EMPTY_TREE = "empty-tree"  # compare with nothing: every file of the head
PARENT = "parent"  # the parent of the head commit


@dataclass(frozen=True)
class Choice:
    kind: str
    sha: str = ""


def is_unset(sha: str) -> bool:
    """Empty, or all zeros: the `before` of a push that created its branch."""
    return not sha.strip("0")


def choose(event: str, *, input_base: str, pr_base: str, merge_group_base: str, push_before: str) -> Choice:
    """The pure part: what the inputs and the event say, before any git command."""
    if not is_unset(input_base):
        return Choice(SHA, input_base)
    event_base = {"pull_request": pr_base, "merge_group": merge_group_base, "push": push_before}.get(event, "")
    if not is_unset(event_base):
        return Choice(SHA, event_base)
    if event == "push" and push_before and is_unset(push_before):
        return Choice(EMPTY_TREE)
    return Choice(PARENT)


def git_ok(*args: str) -> str | None:
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else None


def empty_tree_commit() -> str:
    """A commit with the empty tree: the tool wants a commit as its base, and `..` then lists every file.

    It is unreachable, with a fixed author and date, so the same object is written again each run.
    """
    tree = subprocess.run(
        ["git", "hash-object", "-t", "tree", "--stdin"], input="", capture_output=True, text=True, check=True
    ).stdout.strip()
    fixed = {"GIT_AUTHOR_NAME": "ciwf", "GIT_AUTHOR_EMAIL": "ciwf@invalid", "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z"}
    fixed |= {k.replace("AUTHOR", "COMMITTER"): v for k, v in fixed.items()}
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit-tree", tree, "-m", "empty tree"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **fixed},
    )
    if done.returncode != 0:
        raise CiwfError(f"cannot write the empty-tree commit the comparison starts from: {done.stderr.strip()}")
    return done.stdout.strip()


def resolve(choice: Choice, head: str) -> str:
    if choice.kind == SHA:
        return choice.sha
    if choice.kind == EMPTY_TREE:
        return empty_tree_commit()
    commit = git_ok("rev-parse", "--verify", "--quiet", f"{head}^{{commit}}")
    if commit is None:
        raise CiwfError(f"head-sha '{head}' is not a commit in this checkout; use fetch-depth: 0")
    parent = git_ok("rev-parse", "--verify", "--quiet", f"{commit}^")
    if parent:
        return parent
    if git_ok("rev-parse", "--is-shallow-repository") == "true":
        raise CiwfError(
            f"changed-files cannot find the parent of {head}: the checkout is shallow. Use fetch-depth: 0 or pass base-sha."
        )
    return empty_tree_commit()


def main() -> int:
    if git_ok("rev-parse", "--git-dir") is None:
        raise CiwfError("changed-files needs a checkout; run actions/checkout first")
    choice = choose(
        gha.env("CIWF_EVENT_NAME"),
        input_base=gha.env("CIWF_INPUT_BASE"),
        pr_base=gha.env("CIWF_PR_BASE"),
        merge_group_base=gha.env("CIWF_MERGE_GROUP_BASE"),
        push_before=gha.env("CIWF_PUSH_BEFORE"),
    )
    gha.write_outputs({"sha": resolve(choice, gha.env("CIWF_HEAD", "HEAD"))})
    return 0


if __name__ == "__main__":
    gha.run_main(main)
