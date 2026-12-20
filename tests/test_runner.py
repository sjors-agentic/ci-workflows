"""select-runner.yml's routing: trust rules, merge-group trust, the fixed POOL_SHARE split and its precedence (ciwf.runner)."""

from __future__ import annotations

import hashlib

import pytest
from ciwf import runner
from ciwf.gha import CiwfError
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


def route(**kw):
    args = {
        "off": "",
        "untrusted_why": None,
        "force": "",
        "owner_type": "Organization",
        "private": "false",
        "cls": "heavy",
        "bucket": 10,
        "share": 50.0,
    }
    return runner.route(**{**args, **kw})


@pytest.mark.parametrize(
    ("kw", "mode", "name", "pool_class"),
    [
        # 4. a personal repository stays hosted, for every class and bucket
        ({"owner_type": "User", "private": "true"}, "fallback", "personal", "heavy"),
        ({"owner_type": "User", "bucket": 0, "share": 100.0}, "fallback", "personal", "heavy"),
        ({"owner_type": "", "cls": "light"}, "fallback", "personal", "light"),
        # 5. a private organization repository always uses the large pool, with no bucket
        ({"private": "true"}, "pool", "private-org", "heavy"),
        ({"private": "true", "cls": "light"}, "pool", "private-org", "heavy"),
        ({"private": "TRUE", "bucket": 99, "share": 0.0}, "pool", "private-org", "heavy"),
        # 6. a public organization repository: light and heavy both follow bucket < share
        ({"cls": "light", "bucket": 0, "share": 100.0}, "pool", "public-light", "light"),
        ({"cls": "light", "bucket": 99, "share": 100.0}, "pool", "public-light", "light"),
        ({"cls": "light", "bucket": 49, "share": 50.0}, "pool", "public-light", "light"),
        ({"cls": "light", "bucket": 50, "share": 50.0}, "fallback", "public-light", "light"),
        ({"cls": "light", "bucket": 0, "share": 0.0}, "fallback", "public-light", "light"),
        ({"bucket": 49}, "pool", "public-heavy", "heavy"),
        ({"bucket": 50}, "fallback", "public-heavy", "heavy"),
        ({"bucket": 0, "share": 0.0}, "fallback", "public-heavy", "heavy"),
        ({"bucket": 99, "share": 100.0}, "pool", "public-heavy", "heavy"),
        # an unknown visibility counts as public
        ({"private": "", "bucket": 99}, "fallback", "public-heavy", "heavy"),
        ({"private": "yes", "bucket": 0}, "pool", "public-heavy", "heavy"),
        # 3. POOL_FORCE sends every class to the pool, with its own labels and no bucket
        ({"force": "true", "owner_type": "User", "cls": "light"}, "pool", "force", "light"),
        ({"force": "TRUE", "bucket": 99, "share": 0.0}, "pool", "force", "heavy"),
        ({"force": " true"}, "pool", "public-heavy", "heavy"),
        ({"force": "true", "cls": "light", "private": "true"}, "pool", "force", "light"),
        # 2. untrusted beats POOL_FORCE and the private-organization rule
        ({"untrusted_why": "a Dependabot run", "force": "true", "private": "true"}, "fallback", "untrusted", "heavy"),
        ({"untrusted_why": "a pull request from another repository", "bucket": 0}, "fallback", "untrusted", "heavy"),
        ({"untrusted_why": "a Dependabot run", "cls": "light", "bucket": 0, "share": 100.0}, "fallback", "untrusted", "light"),
        # 1. POOL_OFF beats everything
        ({"off": "true", "force": "true", "private": "true"}, "fallback", "off", "heavy"),
        ({"off": "TRUE", "untrusted_why": "a Dependabot run"}, "fallback", "off", "heavy"),
        ({"off": "true", "owner_type": "User"}, "fallback", "off", "heavy"),
        ({"off": "true", "cls": "light", "bucket": 0, "share": 100.0}, "fallback", "off", "light"),
        # only 'true' without case turns POOL_OFF on
        ({"off": "yes", "private": "true"}, "pool", "private-org", "heavy"),
        ({"off": " true", "private": "true"}, "pool", "private-org", "heavy"),
        ({"off": "false", "private": "true"}, "pool", "private-org", "heavy"),
    ],
)
def test_route_precedence(kw, mode, name, pool_class):
    got = route(**kw)
    assert (got.mode, got.name, got.pool_class) == (mode, name, pool_class)


def test_route_reasons():
    assert route(off="true").why == "pool off (POOL_OFF)"
    assert route(untrusted_why="a Dependabot run").why == "a Dependabot run never uses the pool"
    assert route(owner_type="User").why == "the owner is a user account"
    assert route(bucket=7, share=33.0).why == "bucket 7 is below share 33"
    assert route(bucket=40, share=33.0).why == "bucket 40 is not below share 33"
    assert route(cls="light", bucket=7, share=33.0).why == "bucket 7 is below share 33"
    assert route(cls="light", bucket=40, share=33.0).why == "bucket 40 is not below share 33"


def test_route_rejects_an_unknown_class():
    with pytest.raises(CiwfError):
        route(cls="gpu")


def test_bucket_is_the_documented_hash():
    digest = hashlib.sha256(b"123:1:test").hexdigest()
    assert runner.bucket("123", "1", "test") == int(digest[:8], 16) % 100


def test_bucket_is_deterministic_and_changes_with_each_part():
    base = runner.bucket("123", "1", "test")
    assert runner.bucket("123", "1", "test") == base
    assert 0 <= base < 100
    others = {runner.bucket("124", "1", "test"), runner.bucket("123", "2", "test"), runner.bucket("123", "1", "lint")}
    assert others != {base}


def test_bucket_depends_on_the_run_attempt():
    # Known values: the attempt is part of the hash input, so a re-run draws again.
    assert [runner.bucket("123", a, "test") for a in ("1", "2", "3")] == [9, 8, 24]


@pytest.mark.parametrize("share", [50.00001, 50.000000001])
def test_a_share_just_above_the_bucket_keeps_its_value_in_the_reason(share):
    assert route(bucket=50, share=share).why == f"bucket 50 is below share {share!r}"


@pytest.mark.parametrize("label", ["self-hosted", "Self-Hosted", "linux", "X64", "pool-x86", "pool-x86-large"])
def test_pool_labels_are_never_a_protected_fallback(label):
    assert runner.is_pool_label(label)
    got, why = runner.fallback_label(
        cls="light", override=label, blacksmith=False, owner_type="Organization", run_number=1, pool_off=True
    )
    assert got == "ubuntu-latest"
    assert "names a pool runner" in why


@pytest.mark.parametrize("label", ["ubuntu-latest", "ubuntu-24.04", "blacksmith-4vcpu-ubuntu-2404", "macos-14"])
def test_hosted_labels_are_a_valid_fallback(label):
    assert not runner.is_pool_label(label)


@pytest.mark.parametrize("share", [10, 25, 50, 75, 90])
def test_bucket_spreads_within_five_points_of_the_share(share):
    keys = range(1000)
    pooled = sum(runner.bucket(str(run_id), "1", "test") < share for run_id in keys)
    assert abs(pooled / 1000 * 100 - share) <= 5


def test_bucket_spreads_jobs_of_one_run():
    jobs = [f"test-{n}" for n in range(1000)]
    pooled = sum(runner.bucket("9001", "1", job) < 50 for job in jobs)
    assert 450 <= pooled <= 550


@pytest.mark.parametrize(
    ("from_input", "from_var", "share", "source", "warns"),
    [
        ("", "", 50.0, "default", False),
        ("30", "70", 30.0, "pool-share input", False),
        ("", "70", 70.0, "POOL_SHARE", False),
        (" 70 ", "", 70.0, "pool-share input", False),
        ("0", "70", 0.0, "pool-share input", False),
        ("100", "", 100.0, "pool-share input", False),
        ("33.5", "", 33.5, "pool-share input", False),
        # clamped to 0..100, with a warning
        ("150", "", 100.0, "pool-share input", True),
        ("-5", "", 0.0, "pool-share input", True),
        ("", "1000", 100.0, "POOL_SHARE", True),
        # not a number: 50 and a warning, and it does not fall through to the variable
        ("abc", "70", 50.0, "pool-share input (invalid)", True),
        ("", "50%", 50.0, "POOL_SHARE (invalid)", True),
        ("", "nan", 50.0, "POOL_SHARE (invalid)", True),
        ("", "inf", 50.0, "POOL_SHARE (invalid)", True),
        ("1e2", "", 100.0, "pool-share input", False),
        # Only ASCII digits count: a Unicode digit is not a number here, whatever Decimal would accept.
        ("\uff10e10000000000000000000", "", 50.0, "pool-share input (invalid)", True),
        ("\u0665\u0660", "", 50.0, "pool-share input (invalid)", True),
        ("1e999", "", 100.0, "pool-share input", True),
        ("1e10000000000000000000", "", 100.0, "pool-share input", True),
        ("-1e10000000000000000000", "", 0.0, "pool-share input", True),
        ("5e-10000000000000000000", "", 0.0, "pool-share input", False),
        ("0e10000000000000000000", "", 0.0, "pool-share input", False),
        ("-1e999", "", 0.0, "pool-share input", True),
        ("1" + "0" * 3000 + "!", "", 50.0, "pool-share input (invalid)", True),
        (".5", "", 0.5, "pool-share input", False),
        ("50.", "", 50.0, "pool-share input", False),
        ("1_0", "", 50.0, "pool-share input (invalid)", True),
    ],
)
def test_parse_share(from_input, from_var, share, source, warns):
    got_share, got_source, warning = runner.parse_share(from_input, from_var)
    assert (got_share, got_source, warning is not None) == (share, source, warns)


@pytest.mark.parametrize(
    ("from_input", "from_var", "share", "source", "warns"),
    [
        # the light share defaults to 100, so a public light job uses the pool until the owner lowers it
        ("", "", 100.0, "default", False),
        ("30", "70", 30.0, "pool-share-light input", False),
        ("", "70", 70.0, "POOL_SHARE_LIGHT", False),
        ("0", "70", 0.0, "pool-share-light input", False),
        ("150", "", 100.0, "pool-share-light input", True),
        ("", "-5", 0.0, "POOL_SHARE_LIGHT", True),
        # not a number: the light default 100 and a warning, and it does not fall through to the variable
        ("abc", "70", 100.0, "pool-share-light input (invalid)", True),
        ("", "50%", 100.0, "POOL_SHARE_LIGHT (invalid)", True),
        ("1e999", "", 100.0, "pool-share-light input", True),
    ],
)
def test_parse_share_light(from_input, from_var, share, source, warns):
    got_share, got_source, warning = runner.parse_share(
        from_input,
        from_var,
        input_name="pool-share-light input",
        var_name="POOL_SHARE_LIGHT",
        default=runner.DEFAULT_SHARE_LIGHT,
    )
    assert (got_share, got_source, warning is not None) == (share, source, warns)
    if "invalid" in source:
        assert warning is not None
        assert "using 100" in warning


@pytest.mark.parametrize("share", [10, 25, 50, 75, 90])
def test_light_bucket_spreads_within_five_points_of_the_share(share):
    pooled = sum(
        route(cls="light", bucket=runner.bucket(str(run_id), "1", "light"), share=float(share)).mode == "pool"
        for run_id in range(1000)
    )
    assert abs(pooled / 1000 * 100 - share) <= 5


@pytest.mark.parametrize(("cls", "labels"), [("light", "pool-x86"), ("heavy", "pool-x86-large")])
def test_pool_list_is_the_forced_runs_on(cls, labels):
    assert runner.pool_list(cls) == ["self-hosted", "linux", "x64", labels]


@pytest.mark.parametrize("label", ["gpu", "Ubuntu-Private", "macos-big"])
def test_a_self_hosted_label_is_never_a_protected_fallback(label):
    assert not runner.is_pool_label(label)
    assert not runner.is_hosted_label(label)
    got, why = runner.fallback_label(
        cls="light", override=label, blacksmith=False, owner_type="Organization", run_number=1, pool_off=True
    )
    assert got == "ubuntu-latest"
    assert why.endswith(f"the fallback input '{label}' is not a hosted runner label")
