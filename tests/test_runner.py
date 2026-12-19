"""select-runner.yml's trust rules: untrusted runs, merge-group trust and POOL_FORCE (ciwf.runner)."""

from __future__ import annotations

import pytest
from ciwf import runner
from ciwf.ghapi import ApiError

REPO = "acme/widget"
SHA = "a" * 40
REF = f"refs/heads/gh-readonly-queue/main/pr-12-{'b' * 40}"


def entry(number: int, position, *, fork: bool | None = False, oid: str = "c" * 40) -> dict:
    return {"position": position, "headCommit": {"oid": oid}, "pullRequest": {"number": number, "isCrossRepository": fork}}


def queue(*nodes: dict, more: bool = False) -> dict:
    return {"pageInfo": {"hasNextPage": more}, "nodes": list(nodes)}


def answer(entries: dict):
    def graphql(query, variables):
        assert variables == {"owner": "acme", "name": "widget", "branch": "main"}
        return {"repository": {"mergeQueue": {"entries": entries}}}

    return graphql


@pytest.mark.parametrize(
    ("event", "actor", "head_repo", "expected"),
    [
        ("push", "octocat", "", None),
        ("merge_group", "octocat", "", None),
        ("schedule", "octocat", "", None),
        ("pull_request", "octocat", REPO, None),
        ("pull_request", "octocat", "fork/widget", "a pull request from another repository"),
        ("pull_request", "octocat", "", "a pull request from another repository"),
        ("pull_request_review", "octocat", "fork/widget", "a pull request from another repository"),
        ("pull_request_target", "octocat", REPO, "a pull_request_target run"),
        ("pull_request", "dependabot[bot]", REPO, "a Dependabot run"),
        ("push", "dependabot[bot]", "", "a Dependabot run"),
    ],
)
def test_untrusted(event, actor, head_repo, expected):
    assert runner.untrusted(event=event, actor=actor, head_repo=head_repo, repository=REPO, ref="refs/heads/main") == expected


@pytest.mark.parametrize(
    ("ref", "default_branch", "expected"),
    [
        ("refs/heads/main", "main", None),
        # A dispatch on another branch can carry changes staged from a fork.
        ("refs/heads/staging", "main", "a workflow_dispatch run on a branch other than the default branch"),
        ("refs/tags/v1.0.0", "main", "a workflow_dispatch run on a branch other than the default branch"),
        ("refs/heads/main", "", "a workflow_dispatch run on a branch other than the default branch"),
    ],
)
def test_a_dispatch_may_use_the_pool_only_on_the_default_branch(ref, default_branch, expected):
    got = runner.untrusted(
        event="workflow_dispatch", actor="octocat", head_repo="", repository=REPO, ref=ref, default_branch=default_branch
    )
    assert got == expected


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        # A queue branch holds fork code; only merge_group gets the queue check there.
        ("push", "a push run on a merge queue branch"),
        ("workflow_dispatch", "a workflow_dispatch run on a merge queue branch"),
        ("merge_group", None),
    ],
)
def test_merge_queue_branch_outside_merge_group_is_untrusted(event, expected):
    assert runner.untrusted(event=event, actor="octocat", head_repo="", repository=REPO, ref=REF) == expected


def test_group_of_same_repository_prs_is_trusted():
    entries = queue(entry(12, 2, oid=SHA), entry(10, 1), entry(14, 3, fork=True))
    trusted, why = runner.merge_group_trust(
        answer(entries), repository=REPO, base_ref="refs/heads/main", head_ref=REF, head_sha=SHA
    )
    # The fork queued behind this PR is not in its group.
    assert (trusted, why) == (True, "every PR in the merge group is from this repository: #10, #12")


@pytest.mark.parametrize(
    ("entries", "why"),
    [
        (queue(entry(10, 1, fork=True), entry(12, 2, oid=SHA)), "PR #10 in the group is not from this repository"),
        (queue(entry(12, 1, fork=True, oid=SHA)), "PR #12 in the group is not from this repository"),
        (queue(entry(12, 1, fork=None, oid=SHA)), "PR #12 in the group is not from this repository"),
        (queue(entry(10, 1)), f"found 0 queue entries for PR #12 at {SHA}"),
        (queue(entry(12, 1)), f"found 0 queue entries for PR #12 at {SHA}"),
        (queue(entry(12, 1, oid=SHA), entry(12, 2, oid=SHA)), f"found 2 queue entries for PR #12 at {SHA}"),
        (queue(entry(10, None), entry(12, 2, oid=SHA)), "a queue entry has no position"),
        (queue(entry(12, 1, oid=SHA), more=True), "the merge queue has more entries than one page"),
        # An entry ahead that the answer leaves out could be a fork.
        (queue(entry(12, 2, oid=SHA)), "the queue entries ahead of PR #12 are not positions 1 to 2"),
        (queue(entry(10, 1), entry(12, 3, oid=SHA)), "the queue entries ahead of PR #12 are not positions 1 to 3"),
        (queue(entry(10, 1), entry(11, 1), entry(12, 2, oid=SHA)), "the queue entries ahead of PR #12 are not positions 1 to 2"),
        (queue(entry(12, 0, oid=SHA)), "the queue entries ahead of PR #12 are not positions 1 to 0"),
    ],
)
def test_group_falls_back(entries, why):
    assert runner.merge_group_trust(answer(entries), repository=REPO, base_ref="main", head_ref=REF, head_sha=SHA) == (False, why)


@pytest.mark.parametrize(
    ("graphql", "why"),
    [
        (
            lambda q, v: (_ for _ in ()).throw(ApiError("POST", "/graphql", 403, "Resource not accessible")),
            "the merge queue check failed (ApiError)",
        ),
        (lambda q, v: {"repository": {"mergeQueue": None}}, "the merge queue check failed (TypeError)"),
        (lambda q, v: {"repository": None}, "the merge queue check failed (TypeError)"),
    ],
)
def test_group_api_failure_falls_back(graphql, why):
    assert runner.merge_group_trust(graphql, repository=REPO, base_ref="main", head_ref=REF, head_sha=SHA) == (False, why)


@pytest.mark.parametrize(
    ("base_ref", "head_ref", "head_sha"),
    [
        ("main", "refs/heads/feature", SHA),
        ("release", REF, SHA),
        ("main", REF, "not-a-sha"),
    ],
)
def test_group_with_unexpected_ref_falls_back_without_a_query(base_ref, head_ref, head_sha):
    def graphql(query, variables):
        raise AssertionError("no query for an unexpected ref")

    trusted, why = runner.merge_group_trust(graphql, repository=REPO, base_ref=base_ref, head_ref=head_ref, head_sha=head_sha)
    assert not trusted
    assert why.startswith("unexpected merge queue ref")


@pytest.mark.parametrize(
    ("untrusted_why", "group", "force", "mode"),
    [
        (None, None, "", "select"),
        (None, None, "false", "select"),
        (None, None, "yes", "select"),
        (None, None, "true", "force"),
        # Actions compares strings without case but with whitespace, as the caller-side shortcut does.
        (None, None, "TRUE", "force"),
        (None, None, " True ", "select"),
        (None, (True, "ok"), "true", "force"),
        (None, (True, "ok"), "", "select"),
        # A fork, Dependabot or an untrusted group never reaches the pool, POOL_FORCE or not.
        ("a Dependabot run", None, "true", "fallback"),
        ("a pull request from another repository", None, "", "fallback"),
        (None, (False, "PR #10 in the group is not from this repository"), "true", "fallback"),
        (None, (False, "the merge queue check failed (ApiError)"), "", "fallback"),
    ],
)
def test_decide(untrusted_why, group, force, mode):
    assert runner.decide(untrusted_why=untrusted_why, group=group, force=force)[0] == mode


@pytest.mark.parametrize(
    ("untrusted_why", "group", "force", "off", "mode"),
    [
        (None, None, "", "true", "fallback"),
        (None, None, "", "TRUE", "fallback"),
        # POOL_OFF wins over POOL_FORCE.
        (None, None, "true", "true", "fallback"),
        (None, (True, "ok"), "true", "true", "fallback"),
        # Only 'true' without case turns it off, as Actions compares strings.
        (None, None, "true", "yes", "force"),
        (None, None, "true", " true", "force"),
        (None, None, "", "false", "select"),
        (None, None, "", "", "select"),
        ("a Dependabot run", None, "", "true", "fallback"),
    ],
)
def test_decide_pool_off(untrusted_why, group, force, off, mode):
    assert runner.decide(untrusted_why=untrusted_why, group=group, force=force, off=off)[0] == mode


def test_pool_off_reason():
    assert runner.decide(untrusted_why=None, group=None, force="true", off="true") == ("fallback", "pool off (POOL_OFF)")


@pytest.mark.parametrize(("cls", "labels"), [("light", "pool-x86"), ("heavy", "pool-x86-large")])
def test_pool_list_is_the_forced_runs_on(cls, labels):
    assert runner.pool_list(cls) == ["self-hosted", "linux", "x64", labels]
