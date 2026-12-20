"""select-runner.yml's trust rules, POOL_STATE and POOL_FORCE (ciwf.runner)."""

from __future__ import annotations

import json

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


NOW = 1_797_750_000.0


def state(**fields) -> str:
    """A POOL_STATE value; `ts` defaults to now and `v` to 1. A None field is left out."""
    body = {"v": 1, "ts": int(NOW), **fields}
    return json.dumps({k: v for k, v in body.items() if v is not None})


def cls_state(name: str, status: str, since: int = 1_797_749_800, flaps: int = 3) -> dict:
    return {name: {"state": status, "free": 0 if status == "full" else 2, "since": since, "flaps": flaps}}


FULL_HEAVY = state(**cls_state("heavy", "full"))
FULL = "pool full since 1797749800, flaps 3"


@pytest.mark.parametrize(
    ("raw", "cls", "expected"),
    [
        # open and full, per class
        (state(**cls_state("heavy", "open")), "heavy", ("open", "")),
        (FULL_HEAVY, "heavy", ("full", FULL)),
        (state(**cls_state("light", "full")), "light", ("full", FULL)),
        (state(**cls_state("light", "open")), "light", ("open", "")),
        # The other class does not decide this one.
        (FULL_HEAVY, "light", ("ignored", "POOL_STATE has no light entry")),
        (state(**cls_state("light", "full")), "heavy", ("ignored", "POOL_STATE has no heavy entry")),
        (state(**cls_state("heavy", "full"), **cls_state("light", "open")), "heavy", ("full", FULL)),
        (state(**cls_state("heavy", "full"), **cls_state("light", "open")), "light", ("open", "")),
    ],
)
def test_pool_state_classes(raw, cls, expected):
    assert runner.pool_state(raw, cls, NOW) == expected


@pytest.mark.parametrize(
    ("hosts", "expected"),
    [
        # Light is full only when every present host key is full.
        ({"light_desktop": "full", "light_ci": "full"}, "full"),
        ({"light_desktop": "full", "light_ci": "open"}, "open"),
        ({"light_desktop": "open", "light_ci": "full"}, "open"),
        ({"light_desktop": "open", "light_ci": "open"}, "open"),
        ({"light_desktop": "full"}, "full"),
        ({"light_ci": "open"}, "open"),
        # A plain `light` key counts as one more host.
        ({"light": "full", "light_ci": "open"}, "open"),
        ({"light": "full", "light_ci": "full"}, "full"),
    ],
)
def test_pool_state_mixed_light_hosts(hosts, expected):
    raw = state(**{k: cls_state(k, v)[k] for k, v in hosts.items()})
    assert runner.pool_state(raw, "light", NOW)[0] == expected


def test_pool_state_full_light_hosts_report_the_latest_since_and_most_flaps():
    raw = state(**cls_state("light_desktop", "full", since=100, flaps=1), **cls_state("light_ci", "full", since=200, flaps=4))
    assert runner.pool_state(raw, "light", NOW) == ("full", "pool full since 200, flaps 4")


def test_pool_state_full_without_since_or_flaps():
    raw = state(heavy={"state": "full"})
    assert runner.pool_state(raw, "heavy", NOW) == ("full", "pool full since unknown, flaps unknown")


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        ("", ""),
        ("  \n", ""),
        ("{", "POOL_STATE is not valid JSON"),
        ("not json", "POOL_STATE is not valid JSON"),
        ("[1]", "POOL_STATE is not a JSON object"),
        ("null", "POOL_STATE is not a JSON object"),
        (state(v=2, **cls_state("heavy", "full")), "POOL_STATE has an unknown version (2)"),
        (state(v="1", **cls_state("heavy", "full")), 'POOL_STATE has an unknown version ("1")'),
        (state(v=True, **cls_state("heavy", "full")), "POOL_STATE has an unknown version (true)"),
        (state(v=1.0, **cls_state("heavy", "full")), "POOL_STATE has an unknown version (1.0)"),
        ('{"ts":1797750000,"heavy":{"state":"full"}}', "POOL_STATE has an unknown version (null)"),
        (state(ts=None, **cls_state("heavy", "full")), "POOL_STATE has no numeric ts"),
        (state(ts="1797750000", **cls_state("heavy", "full")), "POOL_STATE has no numeric ts"),
        (state(ts=True, **cls_state("heavy", "full")), "POOL_STATE has no numeric ts"),
        ('{"v":1,"ts":NaN,"heavy":{"state":"full"}}', "POOL_STATE is not valid JSON"),
        # A malformed entry ignores the whole variable: a bad write must not close the pool.
        (state(heavy={"state": "closed"}), "POOL_STATE has a malformed heavy entry"),
        (state(heavy={"free": 0}), "POOL_STATE has a malformed heavy entry"),
        (state(heavy="full"), "POOL_STATE has a malformed heavy entry"),
        (state(heavy=None), "POOL_STATE has no heavy entry"),
    ],
)
def test_pool_state_ignored_heavy(raw, why):
    assert runner.pool_state(raw, "heavy", NOW) == ("ignored", why)


def test_pool_state_malformed_light_host_ignores_the_variable():
    raw = state(light_desktop={"state": "full"}, light_ci={"state": "weird"})
    assert runner.pool_state(raw, "light", NOW) == ("ignored", "POOL_STATE has a malformed light entry")


@pytest.mark.parametrize(
    ("age", "status"),
    [
        (0, "full"),
        (599, "full"),
        # "More than 10 minutes old" is stale: exactly 10 minutes still counts.
        (600, "full"),
        (601, "ignored"),
        (3600, "ignored"),
    ],
)
def test_pool_state_age(age, status):
    raw = state(ts=int(NOW) - age, **cls_state("heavy", "full"))
    assert runner.pool_state(raw, "heavy", NOW)[0] == status


@pytest.mark.parametrize(
    ("ahead", "status"),
    [
        # The publisher's clock may run ahead of the runner's by up to a minute.
        (1, "full"),
        (60, "full"),
        (61, "ignored"),
        (86_400, "ignored"),
    ],
)
def test_pool_state_clock_skew(ahead, status):
    raw = state(ts=int(NOW) + ahead, **cls_state("heavy", "full"))
    got = runner.pool_state(raw, "heavy", NOW)
    assert got[0] == status
    if status == "ignored":
        assert "in the future" in got[1]


def test_pool_state_stale_reason_names_the_age():
    raw = state(ts=int(NOW) - 900, **cls_state("heavy", "full"))
    assert runner.pool_state(raw, "heavy", NOW) == ("ignored", "POOL_STATE is stale (900 s old)")


FULL_STATE = ("full", FULL)
OPEN_STATE = ("open", "")
NO_STATE = ("ignored", "")
STALE_STATE = ("ignored", "POOL_STATE is stale (900 s old)")


@pytest.mark.parametrize(
    ("force", "off", "st", "mode"),
    [
        # No usable state: today's behaviour.
        ("", "", NO_STATE, "select"),
        ("", "", STALE_STATE, "select"),
        ("true", "", STALE_STATE, "force"),
        # open: the idle check, as before.
        ("", "", OPEN_STATE, "select"),
        ("true", "", OPEN_STATE, "force"),
        # full: the fallback, with no idle check.
        ("", "", FULL_STATE, "fallback"),
        ("false", "", FULL_STATE, "fallback"),
        ("yes", "", FULL_STATE, "fallback"),
        # POOL_FORCE=true ignores the state.
        ("true", "", FULL_STATE, "force"),
        ("TRUE", "", FULL_STATE, "force"),
        # overflow: the pool unless full, with no idle check.
        ("overflow", "", NO_STATE, "force"),
        ("overflow", "", STALE_STATE, "force"),
        ("overflow", "", OPEN_STATE, "force"),
        ("Overflow", "", OPEN_STATE, "force"),
        ("overflow", "", FULL_STATE, "fallback"),
        (" overflow", "", OPEN_STATE, "select"),
        # POOL_OFF beats everything.
        ("", "true", OPEN_STATE, "fallback"),
        ("true", "true", FULL_STATE, "fallback"),
        ("true", "true", OPEN_STATE, "fallback"),
        ("overflow", "true", OPEN_STATE, "fallback"),
        ("overflow", "true", NO_STATE, "fallback"),
    ],
)
def test_decide_pool_state(force, off, st, mode):
    assert runner.decide(untrusted_why=None, group=None, force=force, off=off, state=st)[0] == mode


def test_decide_full_reason_is_the_state_text():
    assert runner.decide(untrusted_why=None, group=None, force="", state=FULL_STATE) == ("fallback", FULL)
    assert runner.decide(untrusted_why=None, group=None, force="overflow", state=FULL_STATE) == ("fallback", FULL)


def test_decide_off_reason_beats_a_full_pool():
    assert runner.decide(untrusted_why=None, group=None, force="", off="true", state=FULL_STATE) == (
        "fallback",
        "pool off (POOL_OFF)",
    )


@pytest.mark.parametrize("force", ["", "true", "overflow"])
@pytest.mark.parametrize("st", [NO_STATE, OPEN_STATE, FULL_STATE])
def test_decide_trust_beats_pool_state_and_force(force, st):
    # An untrusted run never reaches the pool: not by POOL_FORCE, overflow or an open pool.
    assert runner.decide(untrusted_why="a Dependabot run", group=None, force=force, state=st)[0] == "fallback"
    assert runner.decide(untrusted_why=None, group=(False, "no"), force=force, state=st)[0] == "fallback"


def test_decide_select_reason_notes_the_state():
    reason = runner.decide(untrusted_why=None, group=None, force="", state=OPEN_STATE)[1]
    assert reason == "trusted run; pool open (POOL_STATE)"
    reason = runner.decide(untrusted_why=None, group=None, force="", state=STALE_STATE)[1]
    assert reason == "trusted run; POOL_STATE is stale (900 s old), so the idle check decides"
    assert runner.decide(untrusted_why=None, group=None, force="", state=NO_STATE)[1] == "trusted run"


def test_decide_overflow_reason():
    assert runner.decide(untrusted_why=None, group=None, force="overflow", state=OPEN_STATE) == (
        "force",
        "POOL_FORCE is 'overflow': the pool labels, with no idle check; pool open (POOL_STATE)",
    )


BIG = "9" * 400
DEEP = "[" * 100_000


@pytest.mark.parametrize(
    "raw",
    [
        # NaN and Infinity are not JSON, in any field: the value is ignored, not trusted as full.
        f'{{"v":1,"ts":{int(NOW)},"heavy":{{"state":"full","free":NaN,"since":1,"flaps":2}}}}',
        f'{{"v":1,"ts":{int(NOW)},"heavy":{{"state":"full","free":-Infinity}}}}',
        '{"v":1,"ts":Infinity,"heavy":{"state":"full"}}',
        # A huge number and deep nesting must not raise.
        f'{{"v":1,"ts":{BIG},"heavy":{{"state":"full"}}}}',
        f'{{"v":1,"ts":{int(NOW)},"heavy":{{"state":"full","since":{BIG}}}}}',
        f'{{"v":1,"ts":{int(NOW)},"heavy":{{"state":"full","flaps":1e999}}}}',
        DEEP,
        f'{{"v":1,"ts":{int(NOW)},"x":{DEEP},"heavy":{{"state":"full"}}}}',
    ],
)
def test_pool_state_hostile_values_are_ignored(raw):
    assert runner.pool_state(raw, "heavy", NOW)[0] == "ignored"


def test_pool_state_none_ignores_the_variable_silently():
    assert runner.pool_state("none", "heavy", NOW) == ("ignored", "")


def test_decide_overflow_with_a_stale_state_does_not_claim_an_idle_check():
    got = runner.decide(untrusted_why=None, group=None, force="overflow", state=STALE_STATE)
    assert got == ("force", "POOL_FORCE is 'overflow': the pool labels, with no idle check; POOL_STATE is stale (900 s old)")


@pytest.mark.parametrize("label", ["self-hosted", "Self-Hosted", "linux", "X64", "pool-x86", "pool-x86-large", " Pool-x86 "])
def test_pool_labels(label):
    assert runner.is_pool_label(label)


@pytest.mark.parametrize("label", ["ubuntu-latest", "ubuntu-24.04", "blacksmith-4vcpu-ubuntu-2404", "macos-latest", ""])
def test_hosted_labels(label):
    assert not runner.is_pool_label(label)


@pytest.mark.parametrize("override", ["linux", "x64", "self-hosted", "pool-x86"])
def test_a_fallback_run_never_keeps_a_pool_label(override):
    kept = runner.fallback_label(cls="heavy", override=override, blacksmith=False, owner_type="", run_number=2)
    assert kept[0] == override
    got = runner.fallback_label(cls="heavy", override=override, blacksmith=False, owner_type="", run_number=2, pool_off=True)
    assert got[0] == "ubuntu-latest"
