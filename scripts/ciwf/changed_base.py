"""actions/changed-files: the commit the tool compares the head with (actions/changed-files/README.md).

`python -m ciwf.changed_base` reads the event and the inputs from CIWF_* variables and writes `sha`, the
commit the tool gets, and `base-sha`, the action's output: the commit the list is diffed from. That is `sha`,
except on an event with a pull request, where the tool diffs `base...head` and it is the merge base. It is empty
when there is no base commit and `sha` is the empty-tree commit written here. The base is, in order:

1. the `base-sha` input;
2. the event's base: the pull request's base commit, the merge group's queue base (below), or a push's
   `before`. A merge group without a queue base compares with the empty tree: every file;
3. for a push that created its branch (`before` is all zeros): the empty tree, so every file of the
   head counts as changed. The pushed commits have no known parent, and the tip's parent would drop
   the changes of every earlier commit in the push;
4. otherwise the parent of the head commit that the action compares. The tool alone would take
   the parent of the checkout's HEAD, which is another commit when `head-sha` is set.

A head without a parent compares with the empty tree, unless the checkout is shallow: then the
parent may exist but is missing, and the action fails.

`python -m ciwf.changed_base queue` writes the queue base of a merge group, the diff base of every ciwf
block on that event: the merge base of the group's head and the tip of `merge_group.base_ref`. The payload's
`merge_group.base_sha` is the entry ahead in the queue, and under HEADGREEN grouping that entry merges on the
result of the group behind it, so `base_sha..head` can leave a merged change unchecked. The compare API gives
the merge base without any history in the checkout; it needs GH_TOKEN with contents: read. `sha` is empty when
there is no answer, and the block then runs in full. The commit must also be in the history of HEAD, unless
`--no-history` says the caller fetches it itself.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass

from ciwf import gha
from ciwf.gha import CiwfError
from ciwf.ghapi import API, Api, ApiError

SHA = "sha"  # a commit to compare with
EMPTY_TREE = "empty-tree"  # compare with nothing: every file of the head
PARENT = "parent"  # the parent of the head commit


@dataclass(frozen=True)
class Choice:
    kind: str
    sha: str = ""


@dataclass(frozen=True)
class Base:
    sha: str  # the commit the tool gets
    synthetic: bool = False  # the empty-tree commit written here: there is no base commit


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
    if event == "merge_group":
        return Choice(EMPTY_TREE)  # never the parent: that is the entry ahead in the queue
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


def queue_base(api: Api, base_ref: str, head_sha: str) -> str:
    """The merge base of a merge group's head and the tip of its base branch (module docstring)."""
    branch = base_ref.removeprefix("refs/heads/")
    if not branch or not head_sha:
        raise CiwfError("the event has no merge_group.base_ref and head_sha")
    try:
        found = api.get(f"/repos/{{repo}}/compare/{urllib.parse.quote(branch)}...{head_sha}", {"per_page": 1})
        sha = str(found["merge_base_commit"]["sha"])
    except (ApiError, KeyError, TypeError) as exc:
        raise CiwfError(f"no merge base of {branch} and {head_sha[:12]}: {exc}") from exc
    if sha == head_sha:
        raise CiwfError(f"{head_sha[:12]} is already in {branch}, so its diff would be empty")
    return sha


def write_queue_base(*, history: bool) -> int:
    """`changed_base queue`. It never fails the step: an empty `sha` sends the block to its full mode."""
    try:
        with open(gha.env("GITHUB_EVENT_PATH"), encoding="utf-8") as f:
            group = json.load(f).get("merge_group") or {}
        base_ref = str(group.get("base_ref", ""))
        api = Api(gha.env("GH_TOKEN"), gha.env("GITHUB_REPOSITORY"), base=gha.env("GITHUB_API_URL") or API)
        sha = queue_base(api, base_ref, str(group.get("head_sha", "")))
        if history and git_ok("merge-base", "--is-ancestor", sha, "HEAD") is None:
            raise CiwfError(f"{sha[:12]} is not in the history of HEAD in this checkout; use fetch-depth: 0")
    except (CiwfError, OSError, ValueError) as exc:
        sha = ""
        gha.annotate("warning", f"merge group: no diff base, so this block runs in full: {exc}")
    else:
        print(f"merge group diff base: {sha}, the merge base of {base_ref} and the group's head (every entry ahead)")
    gha.write_outputs({"sha": sha})
    return 0


def no_base() -> Base:
    return Base(empty_tree_commit(), synthetic=True)


def resolve(choice: Choice, head: str) -> Base:
    if choice.kind == SHA:
        return Base(choice.sha)
    if choice.kind == EMPTY_TREE:
        return no_base()
    commit = git_ok("rev-parse", "--verify", "--quiet", f"{head}^{{commit}}")
    if commit is None:
        raise CiwfError(f"head-sha '{head}' is not a commit in this checkout; use fetch-depth: 0")
    parent = git_ok("rev-parse", "--verify", "--quiet", f"{commit}^")
    if parent:
        return Base(parent)
    if git_ok("rev-parse", "--is-shallow-repository") == "true":
        raise CiwfError(
            f"changed-files cannot find the parent of {head}: the checkout is shallow. Use fetch-depth: 0 or pass base-sha."
        )
    return no_base()


def base_sha_output(base: Base, head: str, *, pull_request: bool) -> str:
    """The `base-sha` output. Empty without a base commit: a caller's diff from the empty tree would report no
    deleted file. With a pull request the tool diffs `base...head`, which starts at the merge base; without one
    there, the list step fails, and the output is empty."""
    if base.synthetic:
        return ""
    if pull_request:
        return git_ok("merge-base", base.sha, head) or ""
    return base.sha


def main() -> int:
    if sys.argv[1:2] == ["queue"]:
        return write_queue_base(history="--no-history" not in sys.argv[2:])
    if git_ok("rev-parse", "--git-dir") is None:
        raise CiwfError("changed-files needs a checkout; run actions/checkout first")
    choice = choose(
        gha.env("CIWF_EVENT_NAME"),
        input_base=gha.env("CIWF_INPUT_BASE"),
        pr_base=gha.env("CIWF_PR_BASE"),
        merge_group_base=gha.env("CIWF_MERGE_GROUP_BASE"),
        push_before=gha.env("CIWF_PUSH_BEFORE"),
    )
    head = gha.env("CIWF_HEAD", "HEAD")
    base = resolve(choice, head)
    # The tool picks `...` when the payload has a pull request, whatever the event is named.
    pull_request = not is_unset(gha.env("CIWF_PR_BASE"))
    gha.write_outputs({"sha": base.sha, "base-sha": base_sha_output(base, head, pull_request=pull_request)})
    return 0


if __name__ == "__main__":
    gha.run_main(main)
